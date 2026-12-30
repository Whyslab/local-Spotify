"""The music library on disk: listing it, resolving paths into it, removing from it.

Everything here reads ``config.LIBRARY`` at call time rather than importing the
value, so redirecting the library in a test redirects it for this module too.
"""

import logging
import re
import shutil
import threading
import time
import unicodedata
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Any

import mutagen
from fastapi import HTTPException
from mutagen.easyid3 import EasyID3
from mutagen.mp4 import MP4

from . import config, loudness, runtime

# Lets read_tags see ingest.write_source's TXXX frame in an MP3 as "source_url".
EasyID3.RegisterTXXXKey("source_url", "SOURCE_URL")
# EasyID3's own replaygain_* keys map to RVA2 frames; players write TXXX.
EasyID3.RegisterTXXXKey("rg_track_gain", "REPLAYGAIN_TRACK_GAIN")

logger = logging.getLogger(__name__)

# Anything arriving through yt-dlp is normalised to .m4a. Files imported from
# disk are kept in the format they came in: re-encoding lossy audio into
# another lossy format to make the folder tidy costs quality and buys nothing,
# since every player in use plays all of these as they are.
AUDIO_SUFFIXES = (".m4a", ".mp3", ".flac", ".opus", ".ogg")


def audio_files(root: Path) -> list[Path]:
    """Все аудиофайлы под ``root``, по алфавиту; расширение — любого регистра.

    Раньше искали ``rglob("*.mp3")``: на Linux это различает регистр, и «.MP3»
    из чужой папки фонотека не видела. is_file() — не украшение: исполнитель
    может зваться «nyan.mp3», и это папка. Скрытые временные файлы вроде
    ``.имя.<хвост>.part`` расширения аудио не имеют и сюда не попадают.
    """
    return sorted(p for p in root.rglob("*") if p.suffix.lower() in AUDIO_SUFFIXES and p.is_file())


def _has_picture(path: Path) -> bool:
    """Whether a non-MP4 file carries a cover. The easy tag view hides pictures."""
    try:
        raw = mutagen.File(path)
    except Exception:
        return False
    if raw is None:
        return False
    if getattr(raw, "pictures", None):  # FLAC
        return True
    tags = raw.tags
    if tags is None:
        return False
    if hasattr(tags, "getall"):  # ID3
        return bool(tags.getall("APIC"))
    return "metadata_block_picture" in tags  # Ogg / Opus


def read_tags(path: Path) -> dict:
    """Artist, title, album, track number and duration, whatever the container.

    MP4 keys are atoms (\xa9nam and friends); everything else answers to the
    common names mutagen exposes with easy=True. One function so callers do not
    have to care which one they are holding.
    """
    suffix = path.suffix.lower()
    if suffix == ".m4a":
        parsed = MP4(path)
        tags: Any = parsed.tags or {}
        track = tags.get("trkn") or []
        source = tags.get("----:com.apple.iTunes:SOURCE_URL") or []
        gain = tags.get("----:com.apple.iTunes:replaygain_track_gain") or tags.get(
            "----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"
        )
        return {
            "has_cover": bool(tags.get("covr")),
            "gain": loudness.parse_gain(bytes(gain[0])) if gain else None,
            "source": bytes(source[0]).decode("utf-8", "replace") if source else "",
            "artist": " \u2022 ".join(tags.get("\xa9ART") or []),
            "title": (tags.get("\xa9nam") or [path.stem])[0],
            "album": (tags.get("\xa9alb") or [""])[0],
            "albumartist": (tags.get("aART") or [""])[0],
            "track": track[0][0] if track else None,
            "duration": getattr(getattr(parsed, "info", None), "length", None),
        }

    parsed = mutagen.File(path, easy=True)
    if parsed is None:
        raise ValueError(f"unreadable audio file: {path}")
    tags = parsed.tags or {}

    def first(key: str) -> str:
        value = tags.get(key) or []
        return value[0] if value else ""

    number = first("tracknumber")
    try:
        # "7" and "7/12" both mean track seven.
        track_number = int(str(number).split("/")[0]) if number else None
    except ValueError:
        track_number = None

    return {
        "has_cover": _has_picture(path),
        "gain": loudness.parse_gain(first("replaygain_track_gain") or first("rg_track_gain")),
        "source": first("source_url"),
        "artist": " \u2022 ".join(tags.get("artist") or []),
        "title": first("title") or path.stem,
        "album": first("album"),
        "albumartist": first("albumartist"),
        "track": track_number,
        "duration": getattr(getattr(parsed, "info", None), "length", None),
    }


def find_by_source(url: str) -> str | None:
    """Library path of the track downloaded from ``url``, if there is one."""
    for row in library_index():
        if row.get("source") == url:
            return row["path"]
    return None


def library_track(rel_path: str) -> Path:
    """Resolve a library-relative path, refusing anything that escapes the library.

    The API listens on the LAN, so a caller must never be able to reach a file
    outside the music folder by sending ``../`` or an absolute path.
    """
    try:
        candidate = (config.LIBRARY / rel_path).resolve()
    except ValueError as exc:  # нулевой байт в пути
        raise HTTPException(status_code=400, detail="Bad path") from exc
    root = config.LIBRARY.resolve()
    if not candidate.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Path is outside the library")
    if not candidate.is_file() or candidate.suffix.lower() not in AUDIO_SUFFIXES:
        raise HTTPException(status_code=404, detail="Track not found")
    return candidate


def replaced_by(rel_path: str) -> str | None:
    """Where a track replaced by a link went: the file that took its place.

    A replacement files the new track under its own name («… (1)» when the old
    one was still there), so a path kept elsewhere — a phone's saved queue, an
    old page — points at the trash. Follows a chain of replacements to a file
    that exists; None when there is none. Never raises.
    """
    from . import db

    seen = {rel_path}
    current = rel_path
    try:
        for _ in range(10):
            rows = db.db_query(
                "SELECT new_path AS result_path FROM swaps WHERE old_path = ?", (current,)
            ) or db.db_query(
                "SELECT result_path FROM tasks WHERE replace_of = ? AND status = 'done'"
                " AND result_path IS NOT NULL ORDER BY id DESC LIMIT 1",
                (current,),
            )
            if not rows or rows[0]["result_path"] in seen:
                return None
            current = rows[0]["result_path"]
            seen.add(current)
            with suppress(HTTPException):
                library_track(current)
                return current
    except Exception as exc:  # noqa: BLE001
        logger.warning("Replacement of %s not looked up: %s", rel_path, exc)
    return None


def replaced_by_many(rel_paths: list[str]) -> dict[str, str | None]:
    """``replaced_by`` для списка путей — двумя запросами, а не двумя на каждый.

    /api/tasks зовёт его для «исчезнувших» треков из 50 строк. Первый шаг цепочки
    берётся пачкой; если он указывает на существующий файл — это ответ, а
    длинная цепочка (замена заменённого) разбирается тем же ``replaced_by``.
    """
    from . import db

    wanted = list(dict.fromkeys(rel_paths))
    if not wanted:
        return {}
    marks = ",".join("?" * len(wanted))
    first: dict[str, str] = {}
    try:
        # Порядок и приоритет те же, что у replaced_by: сначала swaps, потом задачи.
        for row in db.db_query(
            f"SELECT old_path, new_path FROM swaps WHERE old_path IN ({marks}) ORDER BY rowid",
            tuple(wanted),
        ):
            first.setdefault(row["old_path"], row["new_path"])
        for row in db.db_query(
            f"SELECT replace_of, result_path FROM tasks WHERE replace_of IN ({marks})"
            " AND status = 'done' AND result_path IS NOT NULL ORDER BY id DESC",
            tuple(wanted),
        ):
            first.setdefault(row["replace_of"], row["result_path"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Replacements not looked up: %s", exc)
        return dict.fromkeys(wanted)
    out: dict[str, str | None] = {}
    for path in wanted:
        step = first.get(path)
        if step is None:
            out[path] = None
            continue
        try:
            library_track(step)
            out[path] = step
        except HTTPException:
            out[path] = replaced_by(path)
    return out


def library_relative(rel_path: str) -> str:
    """The canonical library-relative form of ``rel_path``, as the index keys it.

    «./A/x.m4a» and «A//x.m4a» name the same file as «A/x.m4a», but only the
    last one matches a playlist line or an index row.
    """
    return str(library_track(rel_path).relative_to(config.LIBRARY.resolve()))


LIBRARY_INDEX_TTL = 60
# Files the last index pass could not read, relative to the library.
UNREADABLE: list[str] = []
# Parsed row per file, keyed by path and valid while (mtime_ns, size, ctime_ns) match.
_FILE_ROWS: dict[str, tuple[tuple[int, int, int], dict]] = {}
_LIBRARY_INDEX: dict[str, Any] = {"at": 0.0, "rows": [], "generation": 0}
_LIBRARY_INDEX_LOCK = threading.Lock()
# Словарь путь → строка для row_for: (список строк, по которому построен, словарь).
# Меняется одним присваиванием кортежа — читатель не увидит пол-обновления.
_BY_PATH: tuple[list[dict] | None, dict[str, dict]] = (None, {})


def library_index() -> list[dict]:
    """Every track in the library with the tags the panel displays.

    Reading a thousand files takes the better part of a second, and the panel
    searches on every keystroke, so the parsed result is cached. The TTL covers
    changes made outside this process; anything this process does to the
    library calls invalidate_library_index() and takes effect at once.
    """
    if time.time() - float(_LIBRARY_INDEX["at"]) < LIBRARY_INDEX_TTL:
        return list(_LIBRARY_INDEX["rows"])
    # Список просто устарел по времени (не изменён службой: тогда at = 0) —
    # пока один поток его перестраивает, остальные получают прежний, а не
    # ждут обхода всей фонотеки (ревью 02.12.2026: ждала и ссылка на трек).
    if float(_LIBRARY_INDEX["at"]) > 0 and _LIBRARY_INDEX["rows"]:
        if not _LIBRARY_INDEX_LOCK.acquire(blocking=False):
            return list(_LIBRARY_INDEX["rows"])
    else:
        _LIBRARY_INDEX_LOCK.acquire()
    try:
        return _rebuild_index()
    finally:
        _LIBRARY_INDEX_LOCK.release()


def row_for(path: str) -> dict | None:
    """Строка индекса по пути — словарём, а не перебором всей фонотеки."""
    global _BY_PATH
    rows = library_index()
    cached = _LIBRARY_INDEX["rows"]
    # Индекс подменён (тесты) — перебором, как раньше.
    if not (rows and cached and len(rows) == len(cached) and rows[0] is cached[0]):
        return next((r for r in rows if r.get("path") == path), None)
    built_from, by_path = _BY_PATH
    if built_from is not cached:
        by_path = {r["path"]: r for r in cached}
        _BY_PATH = (cached, by_path)
    return by_path.get(path)


def _rebuild_index() -> list[dict]:
    """Тело library_index: зовётся под _LIBRARY_INDEX_LOCK."""
    if time.time() - float(_LIBRARY_INDEX["at"]) < LIBRARY_INDEX_TTL:
        return list(_LIBRARY_INDEX["rows"])
    generation = _LIBRARY_INDEX["generation"]

    root = config.LIBRARY.resolve()
    rows = []
    # is_file() matters here: an artist folder can be named after a file.
    # This library has one called "nyan.mp3", and a glob for *.mp3 finds it.
    files = audio_files(root)
    seen = set()
    unreadable: list[str] = []
    for f in files:
        try:
            stat = f.stat()
        except OSError:
            continue
        key = str(f)
        seen.add(key)
        # ctime as well as mtime: tag edits and ReplayGain keep mtime on
        # purpose (it is the "added" date), but no write can keep ctime.
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
        cached = _FILE_ROWS.get(key)
        if cached and cached[0] == stamp:
            # Unchanged since the last pass: reading its tags again is what
            # made every rebuild (each add, each delete, /health once a
            # minute) cost a full pass over the library.
            rows.append(cached[1])
            continue
        try:
            # Duration comes from here too. Three things need it -- the
            # #EXTINF line of a playlist, the search results that let you
            # choose between two uploads of the same song, and the duration
            # window that matches a playlist entry to a YouTube result --
            # and reading it now costs one already-open file rather than a
            # second pass over the library.
            meta = read_tags(f)
            # stat — тоже здесь: файл, удалённый посреди перестройки,
            # иначе ронял весь список ошибкой 500.
            added = int(stat.st_mtime)
        except Exception:
            # Left out of the index, but remembered: the health report
            # lists files that cannot be read instead of hiding them.
            unreadable.append(str(f.relative_to(root)))
            continue
        artist, title, album = meta["artist"], meta["title"], meta["album"]
        rows.append(
            {
                "path": str(f.relative_to(root)),
                "artist": artist,
                "title": title,
                "album": album,
                "track": meta["track"],
                "albumartist": meta["albumartist"],
                "duration": round(meta["duration"], 3) if meta["duration"] else None,
                # Когда трек появился здесь. Своей даты добавления у файла
                # нет, а тегам верить нельзя: год издания к «когда я это
                # скачал» отношения не имеет. mtime ставится в момент, когда
                # ингест дописывает теги, — это и есть «появился в фонотеке».
                # Сдвигается при перетегировании, и это честнее, чем ничего:
                # иначе свежие треки не отличить от собранных в августе.
                "added": added,
                "source": meta.get("source") or "",
                "gain": meta.get("gain"),
                "has_cover": meta.get("has_cover", False),
                # Для телефона: сколько места займёт и изменился ли файл с
                # тех пор, как его скачали (тот же отпечаток, что у кэша).
                "size": stat.st_size,
                "stamp": "-".join(f"{n:x}" for n in stamp),
                "haystack": fold(f"{artist} {title} {album}"),
            }
        )
        _FILE_ROWS[key] = (stamp, rows[-1])

    for gone in set(_FILE_ROWS) - seen:
        del _FILE_ROWS[gone]
    UNREADABLE[:] = unreadable

    # An invalidation that arrived while this pass was reading the disk
    # means some of what it read is already stale: keep the rows, but do
    # not mark them fresh, or the change would stay invisible for a TTL.
    fresh = _LIBRARY_INDEX["generation"] == generation
    _LIBRARY_INDEX.update({"at": time.time() if fresh else 0.0, "rows": rows})
    return list(rows)


def index_generation() -> int:
    """Растёт при каждой перемене фонотеки через службу — ключ для кэшей поверх индекса."""
    return int(_LIBRARY_INDEX["generation"])


def invalidate_library_index() -> None:
    # Not under the lock on purpose: a writer must not wait for a rebuild. The
    # generation tells a rebuild in progress that it started too early.
    _LIBRARY_INDEX["generation"] = int(_LIBRARY_INDEX["generation"]) + 1
    _LIBRARY_INDEX["at"] = 0.0


def fold(text: str) -> str:
    """Text as search compares it: case aside, and «ё» is «е».

    Russian is mostly typed without «ё»: «темный» found nothing while the
    artist is «тёмный принц». NFC first: a tag written on a Mac can hold «ё»
    as «е» plus a combining mark, and «й» the same way.
    """
    return unicodedata.normalize("NFC", text).lower().replace("ё", "е")


# Без пробелов сравнивается только длинное: у короткого нашёлся бы стык чужих
# слов («nl» — в «Moon Light»).
SEARCH_TIGHT_MIN = 5


@lru_cache(maxsize=32768)
def _word_forms(folded: str) -> tuple[str, str]:
    """Слова через пробел (с пробелом впереди) и они же слитно."""
    words = "".join(f" {word}" for word in re.findall(r"\w+", folded.replace("_", " ")))
    return words, words.replace(" ", "")


def matches(haystack: str, needle: str) -> bool:
    """Найдено ли набранное. Обе строки — уже через ``fold``.

    Подряд, как набрано; или все слова в любом порядке («Гной темный принц» —
    это «тёмный принц — гной»), каждое — началом слова; или слитно («Бла бла
    бла» — это «БлаБлаБла»). Плеер сравнивает так же (app.js, matchesText).
    """
    if needle in haystack:
        return True
    want, want_tight = _word_forms(needle)
    if not want:
        return False
    has, has_tight = _word_forms(haystack)
    if all(f" {word}" in has for word in want.split()):
        return True
    return len(want_tight) >= SEARCH_TIGHT_MIN and want_tight in has_tight


# Что из строки индекса видит страница.
PUBLIC_KEYS = (
    "path", "artist", "albumartist", "title", "album", "track", "duration",
    "added", "source", "size", "stamp",
)  # fmt: skip


def public_row(row: dict) -> dict:
    # albumartist нужен для группировки по альбомам: у трека с фитом
    # artist — это "A • B", а альбом всё равно принадлежит одному.
    return {key: row[key] for key in PUBLIC_KEYS}


def library_counts() -> tuple[int, int]:
    """Track and album totals for the panel header, off the shared index."""
    try:
        rows = library_index()
    except Exception:
        return 0, 0
    albums = {(r["album"], r["albumartist"]) for r in rows if r["album"]}
    return len(rows), len(albums)


def move_to_trash(file: Path, relative: Path) -> Path:
    """Move ``file`` into the trash as ``relative`` and return where it went.

    The caller holds runtime.FILE_LOCK. A name already in the trash gets a
    time stamp rather than overwriting the earlier copy.
    """
    destination = runtime.TRASH_DIR / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        stamped = f"{destination.stem}-{time.time_ns()}{destination.suffix}"
        destination = destination.with_name(stamped)
    shutil.move(str(file), str(destination))
    return destination


TRASH_KEEP_DAYS = 30


def prune_trash(days: int = TRASH_KEEP_DAYS, now: float | None = None) -> int:
    """Remove what has lain in the trash longer than ``days``; return how many files.

    Age is the inode change time: moving into the trash keeps a file's mtime
    (the library reads it as "when it arrived", and a file brought back must
    keep it), but the rename itself stamps ctime. Empty folders go too.
    """
    root = runtime.TRASH_DIR
    if not root.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - days * 86400
    removed = 0
    with runtime.FILE_LOCK:
        for file in sorted(root.rglob("*")):
            try:
                if (file.is_file() or file.is_symlink()) and file.lstat().st_ctime < cutoff:
                    file.unlink()
                    removed += 1
                    # Удаление необратимо: в журнале — что именно.
                    logger.info(
                        "Trash: removed %s", file.relative_to(root), extra={"task_id": "system"}
                    )
            except OSError:
                continue
        for folder in sorted(
            (p for p in root.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)
        ):
            with suppress(OSError):  # не пустая — остаётся
                folder.rmdir()
    return removed


def delete_track(rel_path: str) -> dict:
    """Remove a track from the library.

    The file is moved to a trash folder rather than unlinked, so a mistaken tap
    on a phone stays recoverable. The library index notices the file is gone on
    its own.
    """
    runtime.guard_real_library(config.LIBRARY, "delete a track")
    target = library_track(rel_path)
    # От проверенного пути, а не от присланной строки: «A/../../x» или
    # абсолютный путь внутри фонотеки уводили файл мимо корзины.
    relative = target.relative_to(config.LIBRARY.resolve())
    with runtime.FILE_LOCK:
        destination = move_to_trash(target, relative)
        # Старая версия, которую корзина не приняла при замене (.имя.replaced):
        # без трека рядом уборка при запуске вернула бы её как живой трек.
        hold = target.with_name(f".{target.name}.replaced")
        if hold.exists():
            try:
                move_to_trash(hold, relative)
            except OSError as exc:
                logger.warning("Старая версия %s не ушла в корзину: %s", hold.name, exc)

        # Leave no empty artist/album folders behind. Under the same lock as
        # the move into the library, so a track being added for this artist
        # does not find its folder gone.
        for parent in target.parents:
            if parent == config.LIBRARY.resolve():
                break
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
            else:
                break

    invalidate_library_index()
    logger.info("Deleted %s -> %s", rel_path, destination)
    return {"deleted": rel_path, "trash": str(destination)}


def remember_swap(old: str, new: str) -> None:
    """Вместо ``old`` теперь ``new``: сохранённая на телефоне очередь спросит
    старый путь и получит новый (replaced_by). Never raises."""
    from . import db

    with suppress(Exception):
        db.db_exec("INSERT OR REPLACE INTO swaps(old_path, new_path) VALUES (?, ?)", (old, new))


def carry_history(old: str, new: str) -> None:
    """Hand a replaced track's plays, lyrics and analysis to the file that took its place.

    Playlists move with the replacement; without this the play journal ("not
    heard for a while", the stats) and a lyrics choice made by hand stayed with
    the file in the trash. The analysis goes only when it describes these very
    bytes: it is keyed by the file's hash. Never raises: the files have moved
    already, and this is bookkeeping.
    """
    from . import db, lyrics

    try:
        # OR IGNORE: the same play recorded for both copies stays as it is.
        db.db_exec("UPDATE OR IGNORE plays SET path = ? WHERE path = ?", (new, old))
        lyrics.carry_over(old, new)
        from . import deck

        deck.rename_path(old, new)
        rows = db.db_query("SELECT sha256 FROM audio_features WHERE path = ?", (old,))
        if rows and rows[0]["sha256"] == loudness.file_hash(library_track(new)):
            db.db_exec("UPDATE OR IGNORE audio_features SET path = ? WHERE path = ?", (new, old))
        # Звучание (scripts/embed_audio.py) — так же: то же содержимое, новый путь.
        rows = db.db_query("SELECT sha256 FROM sonic WHERE path = ?", (old,))
        if rows and rows[0]["sha256"] == loudness.file_hash(library_track(new)):
            db.db_exec("UPDATE OR IGNORE sonic SET path = ? WHERE path = ?", (new, old))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "History of %s not moved to %s: %s", old, new, exc, extra={"task_id": "system"}
        )


# The media type of a picture comes from the file's own tags, which whoever
# made the file wrote; only real image types go out as such.
IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def _image_mime(declared: str | None) -> str:
    mime = (declared or "").strip().lower()
    return mime if mime in IMAGE_MIMES else "image/jpeg"


def embedded_cover(path: Path) -> tuple[bytes, str] | None:
    """The picture inside an audio file, if it has one.

    Each format hides it somewhere different, exactly as adder.ingest.write_tags
    puts it there: an MP4 ``covr`` atom, an ID3 APIC frame, a FLAC picture
    block, a base64 block in an Ogg comment. Returns the bytes and their media
    type, or None -- a track with no artwork is ordinary, not an error.
    """
    suffix = path.suffix.lower()
    try:
        if suffix == ".m4a":
            from mutagen.mp4 import MP4, MP4Cover

            covers = MP4(path).get("covr") or []
            if covers:
                art = covers[0]
                fmt = getattr(art, "imageformat", MP4Cover.FORMAT_JPEG)
                return bytes(art), "image/png" if fmt == MP4Cover.FORMAT_PNG else "image/jpeg"
            return None

        if suffix == ".mp3":
            from mutagen.id3 import ID3, ID3NoHeaderError

            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                return None
            frames = tags.getall("APIC")
            if frames:
                return frames[0].data, _image_mime(frames[0].mime)
            return None

        if suffix == ".flac":
            from mutagen.flac import FLAC

            pictures = FLAC(path).pictures
            if pictures:
                return pictures[0].data, _image_mime(pictures[0].mime)
            return None

        if suffix in (".opus", ".ogg"):
            import base64

            from mutagen.flac import Picture
            from mutagen.oggopus import OggOpus
            from mutagen.oggvorbis import OggVorbis

            audio = OggOpus(path) if suffix == ".opus" else OggVorbis(path)
            blocks = audio.get("metadata_block_picture") or []
            if blocks:
                picture = Picture(base64.b64decode(blocks[0]))
                return picture.data, _image_mime(picture.mime)
            return None
    except Exception as exc:  # noqa: BLE001 -- a broken tag is not a broken library
        logger.debug("No cover read from %s: %s", path, exc)
    return None
