"""Экран «Без цензуры» — одно место на всё (25.12.2026).

До этого одна забота жила в пяти: «Послушай», «Без цензуры», «Слова не сверены»
и «Заменено» в Настройках, «Починка» над «Клипами». Здесь они сходятся в один
список, где у каждого трека одно состояние:

* ``ready``  — чистая запись найдена и сверена: осталось нажать «Исправить»;
* ``choose`` — версия есть, но машина не уверена: послушать и решить;
* ``none``   — не нашлось: ссылка, «оставить» или подождать нового поиска;
* ``search`` — ищется или ждёт очереди.

Искать, качать и сверять умеют repair.py (свой поиск), uncensored.py (копии из
сверки с базой F_ckCensor) и ear.py (ночью на слух). Здесь нет своей работы со
звуком — только порядок, слова для человека и «Исправить всё».

Файл меняется по кнопке (решение владельца 20.12.2026). Выключатель «Исправлять
самому» по умолчанию выключен; с ним сами меняются только ``ready``.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import db, ear, library, repair, runtime, splice, uncensored

logger = logging.getLogger(__name__)

AUTO_KEY = "clean_by_itself"
ORDER = ("ready", "choose", "none", "search")

_lock = threading.Lock()
_all: dict = {"running": False, "done": 0, "total": 0, "failed": [], "finished": None}


# ---------------------------------------------------------------------------
# Список
# ---------------------------------------------------------------------------


def _offer(found: dict, result: dict) -> str:
    """Что предлагается, одной фразой."""
    if found["kind"] == repair.WORD:
        count = len(found.get("places") or [])
        what = "Верну заглушённое слово" if count == 1 else f"Верну заглушённое, мест: {count}"
        text = f"{what} — остальной звук не изменится."
        if found.get("grade", 0) > splice.SOMEWHERE:
            return text
        return f"{text} Где именно слово, не знаю — послушай."
    kind = repair.KIND_NAMES.get(found["kind"], found["kind"])
    text = f"Другая запись: {kind} «{found.get('title') or ''}»."
    if result.get("worse"):
        return f"{text} Звук хуже: {', '.join(result['worse'])}."
    return text if result.get("better") else f"{text} Не очевидно, что она лучше, — послушай."


def _from_search(item: dict) -> dict:
    """Строка «Клипов» (repair.listing) — строкой экрана."""
    path, status = item["path"], item["status"]
    word = ear.muted_word(path)
    texts = [p["text"] for p in item.get("problems") or []]
    if word and not any(p["kind"] in ("ear", "words") for p in item.get("problems") or []):
        texts.insert(0, f"На слух заглушено «{word['word']}» ({repair._clock(word['at'])})")
    out = {
        "path": path,
        "from": "search",
        "text": ". ".join(texts) or _asked(item["reason"]),
        "offer": "",
        "id": "",
        "listen": [],
        "at": word["at"] if word else None,
        "heard": word is not None,
        "retry": False,
        "old": False,
    }
    if status == "failed":
        over = item["attempts"] >= repair.MAX_ATTEMPTS
        out["offer"] = "Поиск не удался." + (
            " Попробую ещё раз сам через " + ("месяц." if over else "час.")
        )
        return {**out, "state": "none", "retry": True}
    if status != "ready":
        out["offer"] = "Ищу и сравниваю…" if status == "working" else "В очереди на поиск."
        if item["error"] and status == "queued":
            out["offer"] = f"Жду: {item['error']}."
        return {**out, "state": "search"}
    found = repair.usable(item)
    if found is None:
        out["offer"] = "Чистой записи не нашлось. Поищу снова через месяц."
        return {**out, "state": "none", "retry": True}
    listen = item.get("listen") or {}
    return {
        **out,
        "state": "ready" if item.get("better") else "choose",
        "offer": _offer(found, item),
        "id": found["video_id"],
        "listen": ["current", "candidate"]
        if listen.get("current") and listen.get("candidate")
        else [],
    }


def _asked(reason: str) -> str:
    """Почему трек здесь, когда сравнение ничего не назвало."""
    if reason == repair.HEARD:
        return "Ты отметил: здесь запикано"
    if reason == repair.FLAGGED_REASON:
        return "Ночью на слух не нашлось слово из текста"
    return reason[:1].upper() + reason[1:] if reason else "Лежит в «Клипах»"


_COPY_OFFER = {
    "ready": "Чистая копия скачана и сверена.",
    "edit": "Чистая копия смонтирована иначе — послушай.",
    "listen": "Сверка не уверена — послушай.",
}


def _from_copy(item: dict) -> dict:
    """Строка uncensored.listing — строкой экрана."""
    why = item["why"]
    old = item["old_clip"]
    return {
        "path": item["path"],
        "from": "copy",
        "state": "ready" if item["kind"] == "ready" else "choose",
        "text": why[:1].upper() + why[1:],
        "offer": "Вернуть твой прежний клип — послушай." if old else _COPY_OFFER[item["kind"]],
        "id": "",
        "listen": [str(n) for n in range(item["clips"])],
        "at": None,
        "heard": False,
        "retry": False,
        "old": old,
    }


def items() -> list[dict]:
    """Все треки экрана, каждый один раз — с тем, что ближе к делу."""
    best: dict[str, dict] = {}
    for item in (
        *(_from_copy(i) for i in uncensored.listing()["items"]),
        *(_from_search(i) for i in repair.listing()),
    ):
        known = best.get(item["path"])
        if known is None or ORDER.index(item["state"]) < ORDER.index(known["state"]):
            best[item["path"]] = item
    out = []
    for path, item in best.items():
        row = library.row_for(path) or {}
        item["title"] = row.get("title") or Path(path).stem
        item["artist"] = row.get("artist") or ""
        out.append(item)
    return sorted(
        out, key=lambda i: (ORDER.index(i["state"]), i["artist"].lower(), i["title"].lower())
    )


def listing() -> dict:
    return {
        "items": items(),
        "unchecked": repair.unchecked(),
        "replaced": repair.replaced(),
        "all": all_status(),
        "auto": by_itself(),
        "last_check": ear.last_run(),
    }


def counts() -> dict:
    """Для главной: сколько готово, ждёт решения и ищется."""
    states = [i["state"] for i in items()]
    return {**{state: states.count(state) for state in ORDER}, "all": all_status()}


# ---------------------------------------------------------------------------
# Решения
# ---------------------------------------------------------------------------


def _item(path: str) -> dict:
    found = next((i for i in items() if i["path"] == path), None)
    if found is None:
        raise repair.Refused("Этого трека в списке уже нет — обнови страницу")
    return found


def _replace(item: dict, ready_only: bool = False) -> dict:
    if item["from"] == "copy":
        return uncensored.replace(item["path"], ready_only=ready_only)
    return repair.replace(item["path"], item["id"])


def replace(path: str) -> dict:
    item = _item(path)
    if item["state"] not in ("ready", "choose"):
        raise repair.Refused("Менять пока не на что")
    return _replace(item)


def keep(path: str) -> dict:
    """«Оставить как есть» — и в поиске, и в копиях: одно решение про трек."""
    kept = False
    if path in uncensored._waiting():
        uncensored.keep(path)
        kept = True
    if (repair._row(path) or {}).get("status") in (*repair.ACTIVE, "probe"):
        repair.keep(path)
        kept = True
    if not kept:
        raise repair.Refused("Этого трека в списке уже нет — обнови страницу")
    return {"path": path, "kept": True}


def again(path: str) -> dict:
    """Передумал после «Оставить»: копия — снова в списке, поиск — заново."""
    if uncensored.again(path)["waiting"]:
        return {"path": path, "waiting": True}
    return repair.ask_clean(path)


def listen(path: str, which: str) -> Path:
    """Отрывок: «current»/«candidate» — из поиска, число — из копий."""
    return uncensored.clip(path, int(which)) if which.isdigit() else repair.excerpt(path, which)


# ---------------------------------------------------------------------------
# «Исправить всё»
# ---------------------------------------------------------------------------


def all_status() -> dict:
    with _lock:
        return {**_all, "failed": list(_all["failed"])}


def replace_all() -> dict:
    """Каждый ``ready`` — как своей кнопкой, по одному в фоне."""
    ready = [i for i in items() if i["state"] == "ready"]
    if not ready:
        raise repair.Refused("Готовых к замене треков нет")
    with _lock:
        if _all["running"]:
            raise repair.Refused("Замена уже идёт")
        _all.update(running=True, done=0, total=len(ready), failed=[], finished=None)
    try:
        threading.Thread(target=_replace_each, args=(ready,), name="clean-all", daemon=True).start()
    except RuntimeError:
        with _lock:
            _all.update(running=False, finished=time.time())
        raise
    return all_status()


def _replace_each(ready: list[dict]) -> None:
    try:
        for item in ready:
            if runtime.shutdown_event.is_set():
                break
            why = ""
            try:
                _replace(item, ready_only=True)
            except repair.Refused as exc:
                # Решили с другого устройства, пока шёл список, — не сбой.
                why = "" if "уже нет" in str(exc) or "не готов" in str(exc) else str(exc)
            except Exception:
                logger.exception("Без цензуры: %s не заменён", item["path"])
                why = "Сбой — трек не тронут"
            with _lock:
                _all["done"] += 1
                if why:
                    _all["failed"].append({"path": item["path"], "why": why})
    finally:
        with _lock:
            _all.update(running=False, finished=time.time())
        logger.info("Без цензуры: исправить всё — %s", all_status())


def by_itself() -> bool:
    rows = db.db_query("SELECT value FROM settings WHERE key = ?", (AUTO_KEY,))
    return bool(rows) and rows[0]["value"] == "on"


def set_by_itself(on: bool) -> None:
    db.db_exec(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
        (AUTO_KEY, "on" if on else "off"),
    )


def replace_by_itself() -> None:
    """Из фонового круга repair: выключатель включён — исправить готовое.

    Не вышедшее в прошлый раз само не повторяется: вечный сбой по кругу."""
    if not by_itself():
        return
    status = all_status()
    failed = {f["path"] for f in status["failed"]}
    if status["running"] or all(i["path"] in failed for i in items() if i["state"] == "ready"):
        return
    with suppress(repair.Refused):  # опередила кнопка
        replace_all()
