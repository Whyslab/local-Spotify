"""Счёт трека: штрафы и поощрения для обоих перемешиваний.

Решение владельца 02.12.2026: «переключил или убрал из очереди — балл
снимается, трек показывается реже; дослушал — чаще». Считается в любой
очереди, и при игре по порядку тоже. Артисту штраф не переносится.

Что сколько весит (одно событие, свежее):

* дослушал (≥ 90 % длины) — **+1**;
* пропустил в первые 30 с — **−1** (сильный штраф);
* пропустил позже, но до половины — −0,4;
* пропустил во второй половине — −0,1 (слабый);
* убрал из очереди, не слушая, — −0,7.

Всё забывается: вес события падает вдвое каждые ``HALF_LIFE_DAYS`` дней,
через два месяца от него остаётся восьмая часть (решение «прощается за ~2
месяца»). Старше ``WINDOW_DAYS`` — не считается совсем.

Из суммы — множитель веса трека в перемешивании (``multiplier``): штраф
бьёт сильно и почти без предела снизу, поощрение растёт плавно и не выше
``BONUS_MAX`` — иначе любимые вытеснили бы всё остальное, а повторы одних и
тех же — главная жалоба на перемешивание с осени.
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable
from datetime import datetime

from . import db

HALF_LIFE_DAYS = 20.0
WINDOW_DAYS = 120

EARLY_SKIP_SECONDS = 30
HEARD_SHARE = 0.9

FINISHED = 1.0
EARLY_SKIP = -1.0
MID_SKIP = -0.4
LATE_SKIP = -0.1
REMOVED = -0.7

# Множитель: exp(PENALTY_STEEPNESS × штраф), но не ниже FLOOR; поощрение —
# 1 + (BONUS_MAX − 1) × th(сумма / BONUS_SCALE).
PENALTY_STEEPNESS = 0.7
FLOOR = 0.08
BONUS_MAX = 1.8
BONUS_SCALE = 3.0


def play_weight(played: float | None, duration: float | None, skipped: bool = False) -> float:
    """Вес одного прослушивания (см. описание модуля)."""
    played = float(played or 0.0)
    length = float(duration or 0.0)
    share = played / length if length > 0 else None
    if share is not None and share >= HEARD_SHARE:
        return FINISHED
    if played < EARLY_SKIP_SECONDS:
        # Короче 30 с — пропуск, даже если плеер не поставил флаг: так бывает
        # с треком, выбранным вместо играющего в списке.
        return EARLY_SKIP
    if share is None:
        # Длина неизвестна, а слушали дольше 30 с: не дослушал — слабый штраф.
        return LATE_SKIP if not skipped else MID_SKIP
    if share < 0.5:
        return MID_SKIP
    return LATE_SKIP


def decay(age_seconds: float) -> float:
    if age_seconds <= 0:
        return 1.0
    return 0.5 ** (age_seconds / (HALF_LIFE_DAYS * 86400))


def _when(row: dict) -> float | None:
    """Время события из строки журнала: ``at`` (секунды Unix) или ``played_at``."""
    at = row.get("at")
    if at is not None:
        try:
            return float(at)
        except (TypeError, ValueError):
            return None
    text = row.get("played_at")
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("T", " ")).timestamp()
    except ValueError:
        return None


def scores(
    plays: Iterable[dict], removals: Iterable[dict] = (), now: float | None = None
) -> dict[str, float]:
    """Сумма весов по треку. ``plays`` — строки с path, played_seconds,
    duration, skipped и временем (``at`` или ``played_at``); ``removals`` —
    path и ``at``. События позже ``now`` и старше ``WINDOW_DAYS`` не в счёт."""
    now = time.time() if now is None else now
    oldest = now - WINDOW_DAYS * 86400
    out: dict[str, float] = {}
    for row in plays:
        when = _when(row)
        if when is None or when < oldest or when > now:
            continue
        weight = play_weight(
            row.get("played_seconds"), row.get("duration"), bool(row.get("skipped"))
        )
        out[row["path"]] = out.get(row["path"], 0.0) + weight * decay(now - when)
    for row in removals:
        when = _when(row)
        if when is None or when < oldest or when > now:
            continue
        out[row["path"]] = out.get(row["path"], 0.0) + REMOVED * decay(now - when)
    return out


def multiplier(score: float) -> float:
    """Множитель веса трека: < 1 — реже, > 1 — чаще, 1 — ничего не знаем."""
    if score < 0:
        return max(FLOOR, math.exp(PENALTY_STEEPNESS * score))
    return 1.0 + (BONUS_MAX - 1.0) * math.tanh(score / BONUS_SCALE)


# ---------------------------------------------------------------------------
# Хранение и чтение
# ---------------------------------------------------------------------------


def record_removed(path: str, mode: str = "", at: float | None = None) -> None:
    """Трек убрали из очереди, не слушая."""
    db.db_exec(
        "INSERT INTO queue_removals(path, at, mode) VALUES (?, ?, ?)",
        (path, time.time() if at is None else at, mode[:20] or None),
    )


def recent_plays(now: float | None = None) -> list[dict]:
    """Прослушивания фонотеки за ``WINDOW_DAYS`` — вход для ``scores``."""
    now = time.time() if now is None else now
    since = datetime.fromtimestamp(now - WINDOW_DAYS * 86400).strftime("%Y-%m-%d %H:%M:%S")
    return db.db_query(
        "SELECT path, played_at, heard_at AS at, played_seconds, duration, skipped "
        "FROM plays WHERE played_at >= ?",
        (since,),
    )


def recent_removals(now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    return db.db_query(
        "SELECT path, at FROM queue_removals WHERE at >= ?", (now - WINDOW_DAYS * 86400,)
    )


def current_scores(now: float | None = None) -> dict[str, float]:
    now = time.time() if now is None else now
    return scores(recent_plays(now), recent_removals(now), now)


def current_multipliers(now: float | None = None) -> dict[str, float]:
    """Множитель по пути — только у треков, о которых что-то известно."""
    return {path: multiplier(score) for path, score in current_scores(now).items()}


# ---------------------------------------------------------------------------
# Новое и давно не звучавшее — раньше в круге (12.12.2026, «потестить»)
#
# Множитель к вкусу: новое (добавлено за NEW_DAYS дней и дослушано не больше
# NEW_MAX_PLAYS раз) не ждёт своей очереди в круге на тысячу треков, а
# давно не звучавшее (LONG_DAYS) вспоминается. Нелюбимое (вкус < 1) не
# поднимается: давно не звучит оно как раз потому, что его пропускают.

NEW_DAYS = 14
NEW_MAX_PLAYS = 2
NEW_BOOST = 1.6
LONG_DAYS = 60
LONG_BOOST = 1.3
FRESH_KEY = "fresh_boost"


def fresh_enabled() -> bool:
    """Настройка «Новое и давнее — раньше» (по умолчанию вкл.)."""
    try:
        rows = db.db_query("SELECT value FROM settings WHERE key = ?", (FRESH_KEY,))
    except Exception:  # noqa: BLE001 — старая база без таблицы — как по умолчанию
        return True
    return not rows or rows[0]["value"] != "off"


def set_fresh_enabled(on: bool) -> None:
    db.db_exec(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
        (FRESH_KEY, "on" if on else "off"),
    )


HISTORY_TTL = 60.0  # с: в хвосте круга вес спрашивают на каждом треке
_HISTORY: dict = {"at": 0.0, "value": None}


def play_history() -> tuple[dict[str, float], dict[str, int]]:
    """Когда трек звучал последний раз (секунды Unix) и сколько раз дослушан.
    Без окна WINDOW_DAYS: «давно не звучал» смотрит дальше вкуса. Минуту
    помнится: пороги — дни, а take в хвосте круга зовут на каждый трек."""
    cached = _HISTORY["value"]
    if cached is not None and time.time() - _HISTORY["at"] < HISTORY_TTL:
        return cached
    last: dict[str, float] = {}
    full: dict[str, int] = {}
    for row in db.db_query(
        "SELECT path, MAX(COALESCE(heard_at, CAST(strftime('%s', played_at) AS REAL))) AS last,"
        " SUM(CASE WHEN skipped = 0 THEN 1 ELSE 0 END) AS full FROM plays GROUP BY path"
    ):
        if row["last"] is not None:
            last[row["path"]] = float(row["last"])
        full[row["path"]] = int(row["full"] or 0)
    value = (last, full)
    _HISTORY.update(at=time.time(), value=value)
    return value


def fresh_multipliers(
    rows: Iterable[dict],
    taste: dict[str, float],
    last: dict[str, float],
    full: dict[str, int],
    now: float | None = None,
) -> dict[str, float]:
    """Пути, которым положен подъём, и его множитель."""
    now = time.time() if now is None else now
    out: dict[str, float] = {}
    for row in rows:
        path, added = row.get("path"), row.get("added")
        if not path or not added:
            continue
        age = now - float(added)
        if taste.get(path, 1.0) < 1.0:
            # Пропускаемое не поднимается ни как новое, ни как давнее: иначе
            # 0,45 × 1,6 перевалило бы за DREG_WEIGHT, и трек перестал бы
            # считаться «отстоем» круга (ревью 12.12.2026).
            continue
        if age < NEW_DAYS * 86400:
            if full.get(path, 0) <= NEW_MAX_PLAYS:
                out[path] = NEW_BOOST
        elif age > LONG_DAYS * 86400 and now - last.get(path, 0.0) > LONG_DAYS * 86400:
            out[path] = LONG_BOOST
    return out
