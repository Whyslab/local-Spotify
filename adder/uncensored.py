"""Чистые копии заглушённых треков: послушать и решить по каждому.

``scripts/fcensor_audit.py`` сверил фонотеку с базой F_ckCensor и сложил рядом
с собой отрывки «ваш файл, пауза, чистая копия» и сами копии. Здесь это видно в
плеере («Настройки» → «Фонотека»): по одному треку, с кнопками «Заменить» и
«Оставить». Файл меняется только этой кнопкой и только у этого трека (решение
владельца 14.12.2026); замена — как у «Починки»: тот же путь, теги и обложка
прежние, старый звук — в ``repair.BACKUP_DIR``, её можно откатить.

Второй источник — твои же старые клипы (ревью 20.12, п. 10): 6 ноября их звук
заменили студийным, а студийные бывают запиканными. ``scripts/old_clips.py``
сравнил нынешний файл со старым; спорные идут в этот же список, «послушать».

Итоги сверок (``state.json``) только читаются: решения лежат в своей таблице.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import config, db, repair, runtime

logger = logging.getLogger(__name__)

DATA = Path.home() / ".local" / "share" / "local-Spotify" / "fcensor-audit"
# Сверка со старыми клипами: итог и отрывки свои, а сами клипы лежат там, куда
# их сложила замена 6 ноября (их не удалять — это и есть «вернуть»).
CLIPS_DATA = Path.home() / ".local" / "share" / "local-Spotify" / "clip-backups"
OLD_CLIPS = Path.home() / ".local" / "share" / "local-Spotify" / "studio-audit" / "backup"
BITRATE = "256k"  # как scripts/fcensor_audit.py: копии — MP3, путь трека — .m4a
_cache: dict[Path, tuple[tuple[int, int], dict]] = {}

# Группы сверки, которые показываются в списке (ревью 20.12, п. 9): «готово» —
# слово заглушено, а копия сверена; «перемонтирован» — то же, но запись сдвинута;
# «послушать» — сверка не уверена, решает ухо. Порядок — как здесь.
KINDS = {"censored": "ready", "censored-edit": "edit", "edited": "edit", "listen": "listen"}
_ORDER = {kind: n for n, kind in enumerate(KINDS.values())}

# «Заменить все» (ревью 20.12, п. 1): только «готово», по одному, в фоне.
# Решение владельца 20.12: файлы меняются только по кнопке, но можно все разом.
_all_lock = threading.Lock()
_all: dict = {"running": False, "done": 0, "total": 0, "failed": [], "finished": None}


def _state(base: Path) -> dict:
    """Итог сверки из папки ``base``; нет файла или не читается — пусто."""
    file = base / "state.json"
    try:
        st = file.stat()
        key = (st.st_mtime_ns, st.st_size)
        if file not in _cache or _cache[file][0] != key:
            state = json.loads(file.read_text(encoding="utf-8"))
            _cache[file] = (key, state if isinstance(state, dict) else {})
        return _cache[file][1]
    except (OSError, ValueError):
        return {}


def _mark(stat) -> str:
    """Звук тот же, что при сверке: замена на месте сохраняет дату, но не размер."""
    return f"{stat.st_mtime_ns}-{stat.st_size}"


def _waiting() -> dict[str, dict]:
    """Треки без решения, чей файл с тех пор не менялся, а копия на месте."""
    decided = {
        (r["path"], r["mark"]) for r in db.db_query("SELECT path, mark FROM uncensored_decisions")
    }
    found: dict[str, dict] = {}
    # Чистая копия точнее старого клипа: про один трек остаётся она.
    for base in (CLIPS_DATA, DATA):
        for path, entry in _state(base).items():
            if not isinstance(entry, dict) or entry.get("group") not in KINDS:
                continue
            stamp, clips = entry.get("stamp"), entry.get("clips")
            if not (isinstance(stamp, list) and isinstance(clips, list) and clips):
                continue  # послушать нечего — и решать не на чем
            if base == DATA and not str(entry.get("id") or "").isdigit():
                continue
            try:
                mark = _mark((config.LIBRARY / path).stat())
            except OSError:
                continue  # файла нет: его уже заменили или убрали
            if mark != "-".join(str(n) for n in stamp[:2]):
                continue
            copy = OLD_CLIPS / path if base == CLIPS_DATA else DATA / "keep" / f"{entry['id']}.mp3"
            if (path, mark) in decided or not copy.is_file():
                continue
            found[path] = {
                **entry,
                "mark": mark,
                "kind": KINDS[entry["group"]],
                "base": base,
                "copy": copy,
            }
    found = dict(sorted(found.items(), key=lambda kv: kv[0].lower()))
    return dict(sorted(found.items(), key=lambda kv: _ORDER[kv[1]["kind"]]))


def _entry(path: str) -> dict:
    entry = _waiting().get(path)
    if entry is None:
        raise repair.Refused("Этого трека в списке уже нет — обнови страницу")
    return entry


def listing() -> dict:
    return {
        "items": [
            {
                "path": path,
                "title": entry.get("title") or Path(path).stem,
                "artist": entry.get("artist") or "",
                "theirs": entry.get("their_title") or "",
                "why": entry.get("why") or "",
                "clips": len(entry["clips"]),
                "kind": entry["kind"],
                "old_clip": entry["base"] == CLIPS_DATA,
            }
            for path, entry in _waiting().items()
        ],
        "all": all_status(),
    }


def counts() -> dict:
    """Для главной: сколько готово к замене и сколько ждёт уха."""
    waiting = _waiting().values()
    ready = sum(1 for e in waiting if e["kind"] == "ready")
    return {"ready": ready, "other": len(waiting) - ready, "all": all_status()}


def all_status() -> dict:
    with _all_lock:
        return {**_all, "failed": list(_all["failed"])}


def replace_all() -> dict:
    """«Заменить все»: каждый «готовый» трек — как своей кнопкой «Заменить»."""
    ready = [path for path, entry in _waiting().items() if entry["kind"] == "ready"]
    if not ready:
        raise repair.Refused("Готовых к замене треков нет")
    with _all_lock:
        if _all["running"]:
            raise repair.Refused("Замена уже идёт")
        _all.update(running=True, done=0, total=len(ready), failed=[], finished=None)
    try:
        threading.Thread(
            target=_replace_all, args=(ready,), name="uncensored-all", daemon=True
        ).start()
    except RuntimeError:
        with _all_lock:
            _all.update(running=False, finished=time.time())
        raise
    return all_status()


def _replace_all(paths: list[str]) -> None:
    try:
        for path in paths:
            if runtime.shutdown_event.is_set():
                break
            try:
                replace(path, ready_only=True)
            except repair.Refused as exc:
                # Решили с другого устройства, пока шёл список, — не сбой.
                why = "" if "уже нет" in str(exc) else str(exc)
            except Exception:
                logger.exception("Без цензуры: %s не заменён", path)
                why = "Сбой — трек не тронут"
            else:
                why = ""
            with _all_lock:
                _all["done"] += 1
                if why:
                    _all["failed"].append({"path": path, "why": why})
    finally:
        with _all_lock:
            _all.update(running=False, finished=time.time())
        logger.info("Без цензуры: заменить все — %s", all_status())


def clip(path: str, number: int) -> Path:
    entry = _entry(path)
    clips = entry["clips"]
    if not 0 <= number < len(clips):
        raise repair.Refused("Нет такого отрывка")
    file = entry["base"] / "clips" / Path(str(clips[number])).name
    if not file.is_file():
        raise repair.Refused("Отрывка уже нет")
    return file


def _decide(path: str, mark: str, decision: str) -> None:
    db.db_exec(
        "INSERT OR REPLACE INTO uncensored_decisions(path, mark, decision, at) VALUES (?, ?, ?, ?)",
        (path, mark, decision, time.time()),
    )


def keep(path: str) -> dict:
    """«Оставить»: файл не трогаем, из списка убираем."""
    _decide(path, _entry(path)["mark"], "kept")
    return {"path": path, "kept": True}


def again(path: str) -> dict:
    """Передумал после «Оставить» — трек снова в списке."""
    db.db_exec("DELETE FROM uncensored_decisions WHERE path = ? AND decision = 'kept'", (path,))
    return {"path": path, "waiting": path in _waiting()}


def _encode(path: str, copy: Path, fresh: Path) -> None:
    done = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(copy), "-map", "0:a:0",
         "-c:a", "aac", "-b:a", BITRATE, "-movflags", "+faststart", str(fresh)],
        capture_output=True, timeout=600, stdin=subprocess.DEVNULL, env=runtime.child_env(),
    )  # fmt: skip
    if done.returncode != 0 or not fresh.is_file():
        logger.warning("Чистая копия %s не перекодировалась: %s", path, done.stderr[-300:])
        raise repair.Refused("Чистая копия не читается — трек не тронут")


def replace(path: str, ready_only: bool = False) -> dict:
    """«Заменить»: чистая копия — на место этого файла.

    ``ready_only`` — для «Заменить все»: пока шёл список, чистую копию могли
    решить с другого устройства, и под тем же путём остался бы старый клип, —
    а он возвращается только своей кнопкой."""
    from . import library

    entry = _entry(path)
    if ready_only and entry["kind"] != "ready":
        raise repair.Refused("Решения уже нет")
    stamp = repair._stamp(library.library_track(path))
    repair.DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="clean-", dir=repair.DIR))
    try:
        fresh = work / "new.m4a"
        old_clip = entry["base"] == CLIPS_DATA
        if old_clip:
            # Свой же прежний файл: как был, без перекодирования.
            shutil.copy2(entry["copy"], fresh)
            url = repair._source_of(fresh)
        else:
            _encode(path, entry["copy"], fresh)
            url = f"https://music.yandex.ru/track/{entry['id']}"
        with repair._LOCK:
            _entry(path)  # пока кодировали, могли решить с другого устройства
            repair.swap_for(path, fresh, url, stamp)
            _decide(path, entry["mark"], "replaced")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    logger.info("Без цензуры: %s — заменён", path)
    note = "Вернул твой прежний клип" if old_clip else "Заменён: версия без цензуры"
    return {"path": path, "replaced": True, "note": note}
