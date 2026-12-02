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
