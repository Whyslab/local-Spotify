"""Playlists as .m3u files in the library root.

The file is the source of truth; the database is only a view of it.

Two consequences shape this module.

A line is identified by its index, never by its path. Monday.m3u holds 1075
entries and only 1056 distinct paths: nineteen tracks appear twice. Ordering by
path would be ambiguous for those, and a drag would land the wrong one.

Every write is atomic and versioned. A crash between opening and writing would
leave an empty file, and every player would faithfully read that -- a playlist of
1075 tracks gone, with no copy anywhere.
"""

import hashlib
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from . import config, library, runtime

logger = logging.getLogger(__name__)

SUFFIX = ".m3u"
HISTORY_DIR = runtime.PROJECT / "playlist-history"
HISTORY_KEEP = 20

# Playlist names arrive in a URL path and become file names. Tracks have
# library_track() to keep them inside the library; playlists need the same,
# because the service listens on the LAN.
_NAME_FORBIDDEN = re.compile(r"[/\\\x00-\x1f]")

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(name: str) -> threading.Lock:
    # По имени файла, а не по присланной строке: «x» и « x» — один файл, и
    # замки у них должны быть одним.
    key = safe_name(name)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _clean_paths(paths: list[str]) -> list[str]:
    """Пути, которые можно записать в .m3u строкой каждый.

    Перевод строки внутри пути превращал его в две строки подборки, пустой
    пропадал. Такое не принимается вовсе, а не пишется молча.
    """
    for path in paths:
        text = str(path)
        # Только \n и \r: по ним строку режут внешние плееры (так читал и
        # Navidrome) и parse(). Файл, в чьём имени остался U+2028 (до 22.10
        # sanitize_filename его пропускал), — одна строка для обоих, и
        # добавить его можно.
        if not text.strip() or "\n" in text or "\r" in text:
            raise HTTPException(status_code=400, detail=f"Недопустимый путь в подборке: {text!r}")
        # Только пути внутри фонотеки: «/etc/shadow» или «../..» в .m3u сейчас
        # ни к чему не ведут, но внешние клиенты читают эти файлы сами.
        parts = text.replace("\\", "/").split("/")
        if text.startswith(("/", "\\")) or ".." in parts:
            raise HTTPException(status_code=400, detail=f"Путь вне фонотеки: {text!r}")
    return [str(path) for path in paths]


def _without_deleted(paths: list[str], already: list[str]) -> list[str]:
    """Новые строки на трек, который удалили (файл в корзине), не записываются.

    Удаление убирает трек из всех подборок, но правка, собранная раньше, —
    отложенная телефоном без сети, страница со старым списком — вернула бы
    строку. А с ней и подборка с путём, которого фонотека не
    знает. Строки, уже стоящие в файле, не трогаются.
    """
    known = set(already)

    def deleted(path: str) -> bool:
        return not (config.LIBRARY / path).exists() and (runtime.TRASH_DIR / path).exists()

    kept = [path for path in paths if path in known or not deleted(path)]
    if len(kept) != len(paths):
        logger.info("Playlist: %d line(s) for deleted tracks not written", len(paths) - len(kept))
    return kept


def safe_name(name: str) -> str:
    """Validate a playlist name that is about to become a file name."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Playlist name is empty")
    if len(cleaned) > 120:
        raise HTTPException(status_code=400, detail="Playlist name is too long")
    if _NAME_FORBIDDEN.search(cleaned) or cleaned in {".", ".."} or cleaned.startswith("."):
        raise HTTPException(status_code=400, detail="Playlist name contains illegal characters")
    return cleaned


def playlist_path(name: str) -> Path:
    """Resolve a playlist name to its file, refusing anything outside the library."""
    candidate = (config.LIBRARY / f"{safe_name(name)}{SUFFIX}").resolve()
    root = config.LIBRARY.resolve()
    if not candidate.is_relative_to(root) or candidate.parent != root:
        raise HTTPException(status_code=400, detail="Playlist path is outside the library")
    return candidate


@dataclass(frozen=True)
class Entry:
    """One line of a playlist. ``index`` is its identity for the whole API."""

    index: int
    path: str
    title: str
    duration: int
    # Separate, as the library has them: the player shows the title large and
    # the artist under it. The .m3u keeps "Artist - Title" for other players.
    artist: str = ""
    album: str = ""


@dataclass(frozen=True)
class Playlist:
    name: str
    entries: list[Entry]
    revision: str


def revision_of(path: Path) -> str:
    """A short hash of the file as it is on disk right now.

    Handed out with every read and demanded back on every write, so an edit
    made against a stale view is refused instead of silently overwriting an
    edit made from the other device.
    """
    if not path.exists():
        return "absent"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def parse(text: str) -> list[str]:
    """The track paths of an .m3u, in order, keeping duplicates.

    #EXTINF lines are metadata for players; the paths are what matters, and a
    repeated path is a repeated entry rather than a mistake to collapse.
    """
    paths = []
    # Только по \n, как внешние плееры: splitlines() резал и по U+2028 и \x85 из
    # названия, и путь с таким символом становился двумя несуществующими.
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Артист на «#» записан как «./#2Маши/…»: без «./» его строка — комментарий.
        paths.append(line[2:] if line.startswith("./#") else line)
    return paths


def render(paths: list[str]) -> str:
    """Build an .m3u, with #EXTINF taken from the library index."""
    by_path = {row["path"]: row for row in library.library_index()}
    out = ["#EXTM3U"]
    for rel in paths:
        row = by_path.get(rel)
        if row:
            seconds = int(row["duration"]) if row.get("duration") else -1
            artist = row.get("artist") or ""
            title = row.get("title") or Path(rel).stem
            label = f"{artist} - {title}" if artist else title
        else:
            # A path the index does not know: still write it out rather than
            # dropping the line, so a track that is temporarily missing does
            # not quietly disappear from the playlist.
            seconds, label = -1, Path(rel).stem
        # Tags are untrusted: a line break in a title would start a new .m3u
        # line, which other players read as one more track.
        label = "".join(" " if runtime.breaks_lines(ch) else ch for ch in label)
        out.append(f"#EXTINF:{seconds},{label}")
        out.append(f"./{rel}" if rel.startswith("#") else rel)
    return "\n".join(out) + "\n"


def read(name: str) -> Playlist:
    path = playlist_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Playlist not found")
    text = path.read_text(encoding="utf-8")
    by_path = {row["path"]: row for row in library.library_index()}
    entries = []
    for index, rel in enumerate(parse(text)):
        row = by_path.get(rel, {})
        entries.append(
            Entry(
                index=index,
                path=rel,
                title=row.get("title") or Path(rel).stem,
                duration=int(row["duration"]) if row.get("duration") else -1,
                artist=row.get("artist") or "",
                album=row.get("album") or "",
            )
        )
    return Playlist(name=name, entries=entries, revision=revision_of(path))


def _archive(path: Path) -> None:
    """Keep the previous contents before overwriting them."""
    if not path.exists():
        return
    folder = HISTORY_DIR / path.stem
    folder.mkdir(parents=True, exist_ok=True)
    # Nanoseconds, and still checked for collision: two edits inside the same
    # millisecond used to land on the same name and the older one was lost --
    # exactly the version you would want back after a bad double-click.
    stamp = time.time_ns()
    destination = folder / f"{stamp}{SUFFIX}"
    while destination.exists():
        stamp += 1
        destination = folder / f"{stamp}{SUFFIX}"
    shutil.copy2(path, destination)
    versions = sorted(folder.glob(f"*{SUFFIX}"), reverse=True)
    for stale in versions[HISTORY_KEEP:]:
        stale.unlink(missing_ok=True)


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temporary file in the same directory, then rename over.

    fsync on both the file and the directory: without the first the rename can
    land ahead of the data, without the second the rename itself can be lost.
    A player that re-reads this file would pick up whatever it finds.
    """
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        tmp.unlink(missing_ok=True)


def write(name: str, paths: list[str], expected_revision: str | None) -> Playlist:
    """Replace the contents of a playlist with ``paths``, in that order."""
    path = playlist_path(name)
    with _lock_for(name):
        current = revision_of(path)
        if expected_revision is not None and expected_revision != current:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Playlist changed since it was read. Re-read it and reapply the edit; "
                    f"expected revision {expected_revision}, on disk {current}."
                ),
            )
        try:
            on_disk = parse(path.read_text(encoding="utf-8")) if path.exists() else []
        except (OSError, UnicodeDecodeError):
            on_disk = []  # файл и так перезаписывается целиком
        paths = _without_deleted(_clean_paths(paths), on_disk)
        _archive(path)
        _atomic_write(path, render(paths))
        logger.info("Playlist %r written: %d entries", name, len(paths))
    return read(name)


def _path_key(path: str) -> str:
    """A path as .m3u lines are compared with files: case and Unicode form aside."""
    return unicodedata.normalize("NFC", path).casefold()


def _same_track(line: str, old_path: str) -> bool:
    """Does this .m3u line name ``old_path``?

    Lines match files ignoring case and Unicode form (``_path_key``), so
    "OLD.m4a" in a playlist is old.m4a — a playlist written on a Mac or by hand
    spells it so. Unless a file of exactly that name exists apart from it: then
    the line is that other track.
    """
    if line == old_path:
        return True
    if _path_key(line) != _path_key(old_path):
        return False
    candidate = config.LIBRARY / line
    try:
        return not candidate.exists() or candidate.samefile(config.LIBRARY / old_path)
    except OSError:
        return False


def swap_everywhere(old_path: str, new_path: str) -> int:
    """Поставить `new_path` на все места, где стоит `old_path`.

    Возвращает число изменённых подборок. Место в списке сохраняется — в этом
    вся суть замены: «загрузилась не та версия» не должно означать «трек уехал
    в конец».

    Ревизия не проверяется намеренно: замену запускает не человек за экраном, а
    завершившаяся загрузка, и отказывать ей из-за того, что подборку тронули
    минуту назад, значило бы оставить в ней битую строку.
    """
    return _rewrite_everywhere(old_path, new_path)


def refresh_lengths(rel_path: str) -> int:
    """Файл заменили на том же пути (другая версия — другая длина): переписать
    #EXTINF во всех подборках, где он есть. Возвращает число подборок.

    Плееру строка не нужна — длину он берёт из индекса, — но внешние плееры
    читают её из файла: у Cristoforo Colombo после замены 18.11 в
    «Клипах» осталось 31:28 вместо 1:35. Пути не меняются, поэтому прежний вид
    в историю не уходит: правка не та, которую стоит откатывать.
    """
    changed = 0
    for entry in listing():
        name = entry["name"]
        try:
            with _lock_for(name):
                path = playlist_path(name)
                if not path.exists():
                    continue
                text = path.read_text(encoding="utf-8")
                paths = parse(text)
                if not any(_same_track(p, rel_path) for p in paths):
                    continue
                fresh = render(paths)
                if fresh == text:
                    continue
                _atomic_write(path, fresh)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Playlist %r: длина %s не переписана: %s", name, rel_path, exc)
            continue
        changed += 1
    return changed


def drop_everywhere(old_path: str) -> int:
    """Убрать `old_path` из всех подборок; остальные треки остаются на своих местах.

    Для удалённого трека. Строка на файл в корзине не играет, а внешний
    плеер может отказаться от подборки, в которой есть путь, неизвестный
    фонотеке. Прежний вид каждой подборки остаётся в её истории.
    """
    return _rewrite_everywhere(old_path, None)


def _rewrite_everywhere(old_path: str, new_path: str | None) -> int:
    """Поставить `new_path` вместо `old_path` во всех подборках, None — убрать строку."""
    changed = 0
    for entry in listing():
        name = entry["name"]
        # Одна подборка, которую не вышло прочитать или записать, не должна
        # останавливать остальные: файл к этому времени уже переехал.
        try:
            with _lock_for(name):
                path = playlist_path(name)
                paths = parse(path.read_text(encoding="utf-8")) if path.exists() else []
                if new_path is None:
                    rewritten = [p for p in paths if not _same_track(p, old_path)]
                elif any(_same_track(p, new_path) for p in paths):
                    # Новый трек в подборке уже есть: второй его строкой
                    # старая не становится, она просто уходит.
                    rewritten = [p for p in paths if not _same_track(p, old_path)]
                else:
                    rewritten = [new_path if _same_track(p, old_path) else p for p in paths]
                if rewritten == paths:
                    continue
                _archive(path)
                _atomic_write(path, render(rewritten))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Playlist %r: правка строки %s не записана: %s", name, old_path, exc)
            continue
        changed += 1
        if new_path is None:
            logger.info("Playlist %r: удалённый %s убран", name, old_path)
        else:
            logger.info("Playlist %r: %s заменён на %s", name, old_path, new_path)
    return changed


def still_pointing_at(old_path: str) -> list[str]:
    """Playlist files in the library root that still list ``old_path``.

    Every *.m3u, including those listing() leaves out (hidden, odd names): a
    replacement that could not rewrite one of them must not trash the file
    it still points at. Unreadable files count as pointing -- unknown is not
    "safe to delete".
    """
    root = config.LIBRARY
    if not root.exists():
        return []
    left = []
    for path in sorted(root.glob(f"*{SUFFIX}")):
        try:
            if any(_same_track(p, old_path) for p in parse(path.read_text(encoding="utf-8"))):
                left.append(path.name)
        except (OSError, UnicodeDecodeError):
            left.append(path.name)
    return left


def create(name: str, paths: list[str] | None = None) -> Playlist:
    path = playlist_path(name)
    with _lock_for(name):
        # Проверка — под замком: иначе два одновременных «создать» оба писали.
        if path.exists():
            raise HTTPException(status_code=409, detail="Playlist already exists")
        _atomic_write(path, render(_without_deleted(_clean_paths(paths or []), [])))
    logger.info("Playlist %r created", name)
    return read(name)


def rename(name: str, new_name: str) -> Playlist:
    """Rename the file. The caller moves the cover and the deck."""
    source, target = playlist_path(name), playlist_path(new_name)
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Playlist not found")
    if safe_name(name) == safe_name(new_name):
        # Тот же файл (имя не поменялось или отличается пробелами по краям):
        # переименовывать нечего. Раньше это падало с 500 на распаковке пары.
        return read(name)
    first, second = sorted((safe_name(name), safe_name(new_name)))
    with _lock_for(first), _lock_for(second):
        # Под замком и без затирания: os.replace молча заменил бы подборку,
        # появившуюся под новым именем после проверки.
        if target.exists():
            raise HTTPException(status_code=409, detail="A playlist with that name already exists")
        os.link(source, target)
        source.unlink()
    logger.info("Playlist %r renamed to %r", name, new_name)
    return read(new_name)


def delete(name: str) -> dict:
    """Move the playlist file to trash rather than unlinking it."""
    path = playlist_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Playlist not found")
    runtime.TRASH_DIR.mkdir(parents=True, exist_ok=True)
    destination = runtime.TRASH_DIR / path.name
    if destination.exists():
        destination = destination.with_name(f"{destination.stem}-{time.time_ns()}{SUFFIX}")
    with _lock_for(name):
        shutil.move(str(path), str(destination))
    logger.info("Playlist %r deleted -> %s", name, destination)
    return {"deleted": name, "trash": str(destination)}


# Строка списка по файлу: (отпечаток файла, строка). /health опрашивается раз в
# три секунды, и без этого каждый опрос читал и хешировал каждую .m3u заново.
_LISTING_CACHE: dict[str, tuple[tuple, dict]] = {}
# Отпечаток, снятый раньше чем за это время до «сейчас», доверия не заслуживает:
# правка в ту же долю секунды при том же размере оставила бы тот же mtime
# (грубые часы файловой системы). Такую строку читаем заново, пока файл не «остынет».
_RACY_NS = 2_000_000_000


def _stamp(st: os.stat_result) -> tuple:
    # inode меняется при замене файла (так пишет сама служба), ctime — при любой
    # правке, даже с возвращённым mtime.
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)


def listing() -> list[dict]:
    """Every playlist in the library root, with its size and revision.

    Файл, не менявшийся с прошлого вызова (тот же mtime, размер, inode и ctime),
    не читается: строка берётся из памяти. Любая правка — службой или руками —
    меняет отпечаток, и файл читается заново.
    """
    root = config.LIBRARY
    if not root.exists():
        return []
    out = []
    seen = set()
    for path in sorted(root.glob(f"*{SUFFIX}")):
        # Только то, что можно открыть по имени: скрытый «.sync-conflict.m3u»
        # или имя длиннее 120 знаков иначе попадали в список, а любое действие
        # над ними — и замена трека во всех подборках — падало с 400.
        try:
            if safe_name(path.stem) != path.stem:
                continue
        except HTTPException:
            continue
        key = str(path)
        try:
            stamp = _stamp(path.stat())
        except OSError:
            continue
        seen.add(key)
        cached = _LISTING_CACHE.get(key)
        if cached and cached[0] == stamp:
            out.append(dict(cached[1]))
            continue
        try:
            # Одно чтение: и дорожки, и ревизия — из одних и тех же байтов
            # (раньше файл читался дважды, и между чтениями его могли поменять).
            raw = path.read_bytes()
            paths = parse(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            # Одна .m3u не в UTF-8 (скопированная откуда-то в cp1251) не должна
            # ронять список подборок и /health вместе с ним.
            logger.warning("Playlist file %s skipped: %s", path.name, exc)
            continue
        entry = {
            "name": path.stem,
            "tracks": len(paths),
            # Первый трек — для обложки подборки без своей картинки.
            "first": paths[0] if paths else None,
            "revision": hashlib.sha256(raw).hexdigest()[:16],
            "updated_at": int(stamp[0] // 1_000_000_000),
        }
        if time.time_ns() - stamp[0] > _RACY_NS:
            _LISTING_CACHE[key] = (stamp, entry)
        else:
            _LISTING_CACHE.pop(key, None)
        out.append(dict(entry))
    for gone in set(_LISTING_CACHE) - seen:
        _LISTING_CACHE.pop(gone, None)
    return out
