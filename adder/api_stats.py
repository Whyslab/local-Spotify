"""Маршруты журналов: события плеера и страницы, прослушивания, статистика."""

import datetime
import logging
import math
import threading
import time
from typing import Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel, Field

from . import (
    config,
    db,
    deck,
    journal,
    library,
    listenbrainz,
    outside,
    stats,
)
from .api_common import _one_line, verify_token

logger = logging.getLogger("adder.app")

router = APIRouter()


class PlayerEvent(BaseModel):
    """What the page's audio element did, for the service journal.

    30.09.2026 playback stopped on the page at 00:31 while the server stayed
    healthy, and nothing anywhere said why: the page never told the server.
    """

    # mix / mix-fail — переход «как диджей» (web/mix.js): вышел и как встал стык; не вышел — почему.
    # startup — замер открытия фонотеки (web/app.js, startBootProbe): когда что встало.
    event: Literal[
        "pause",
        "error",
        "stall",
        "stall-reload",
        "stall-giveup",
        "device",
        "mix",
        "mix-fail",
        "startup",
        # load-stuck — трек выбран, а элемент за 8 с не получил ни кадра (player.js, watchLoad).
        "load-stuck",
        # mix-bad — переход прозвучал плохо по замеру плеера (mix.js, mixHeard);
        # sound-bad — человек отметил «звучит плохо» (меню «⋯» плеера, клавиша B).
        "mix-bad",
        "sound-bad",
    ]
    path: str = Field(default="", max_length=4096)
    at: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    # 300: строке замера запуска (startup) двухсот не хватает — обрезалась.
    detail: str = Field(default="", max_length=300)


class DeckTag(BaseModel):
    key: str = Field(min_length=1, max_length=1100)
    round: int = Field(ge=1, le=10**9)


class PlayRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    # Не отрицательное и не NaN: по журналу считается доля пропусков, и одна
    # кривая строка сдвигала её.
    played_seconds: float = Field(ge=0, le=86400, allow_inf_nan=False)
    duration: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    skipped: bool = False
    source: Literal["player"] = "player"
    # Which kind of queue this track came out of. Criterion 26 is a comparison
    # of skip rates between the two, and that comparison needs the label at the
    # moment the track is played -- it cannot be reconstructed afterwards.
    # blind — очередь слепого сравнения: какая она, клиент не знает.
    mode: Literal["manual", "smart", "plain", "radio", "blind"] = "manual"
    # When listening started, by the client's clock (epoch seconds) -- the
    # same moment ListenBrainz calls listened_at. The phone sends plays heard
    # without network later, and the time of the request would be hours or
    # days off. Plays queued before the field existed come without it.
    heard_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # The order was shuffled -- by the player's shuffle button, a «Перемешать»
    # button or the server. «manual» alone mixed a shuffled playlist with one
    # played top to bottom. Plays queued before the field existed come without it.
    shuffled: bool = False
    # Каким движком собрана умная очередь или радио: «sonic» — по звучанию,
    # «classic» — по темпу. Нужен, чтобы пропуски нового и старого не
    # смешались в журнале (stats.smart_skips, backtest_sonic).
    engine: Literal["sonic", "classic"] | None = None
    # Из какой колоды обычного перемешивания и какого её круга взят трек
    # (adder/deck.py). Без неё прослушивание всё равно отмечается во всех
    # колодах — по времени.
    deck: DeckTag | None = None


# A client clock this far ahead is still believed (and pulled back to now).
HEARD_AT_SKEW_SECONDS = 300


# ---------------------------------------------------------------------------
# Play journal
# ---------------------------------------------------------------------------

_PLAYS_WINDOW: dict[str, list[float]] = {}
_PLAYS_LOCK = threading.Lock()
PLAYS_PER_MINUTE = 60


_EVENTS_WINDOW: list[float] = []
EVENTS_PER_MINUTE = 60


@router.post("/api/player-event")
def player_event(req: PlayerEvent, authenticated: bool = Depends(verify_token)):
    """One line in the journal per player event; nothing is stored."""
    now = time.monotonic()
    with _PLAYS_LOCK:
        _EVENTS_WINDOW[:] = [t for t in _EVENTS_WINDOW if now - t < 60]
        if len(_EVENTS_WINDOW) >= EVENTS_PER_MINUTE:
            raise HTTPException(status_code=429, detail="Too many player events")
        _EVENTS_WINDOW.append(now)
    at = f" at {req.at:.1f}s" if req.at is not None else ""
    detail = f" ({_one_line(req.detail)})" if req.detail else ""
    level = logging.INFO if req.event in ("pause", "mix", "startup") else logging.WARNING
    logger.log(
        level,
        "Player: %s%s %s%s",
        req.event,
        at,
        _one_line(req.path),
        detail,
        extra={"task_id": "player"},
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# Журнал действий страницы (adder/journal.py)
# ---------------------------------------------------------------------------

_UI_EVENTS_WINDOW: list[float] = []
UI_EVENTS_PER_MINUTE = 3000


class UiEvent(BaseModel):
    """Одно действие на странице: нажатие, переход, событие звука."""

    t: float = Field(allow_inf_nan=False)  # время на часах страницы, мс Unix
    a: str = Field(max_length=200)  # что: «click», «next», «audio:waiting»…
    p: str = Field(default="", max_length=4096)  # трек, если о треке
    d: Any = None  # подробности (объект или текст)
    i: str = Field(default="", max_length=80)  # номер события на устройстве: повтор не пишется


class UiEvents(BaseModel):
    events: list[UiEvent] = Field(max_length=500)


@router.post("/api/events")
def ui_events(req: UiEvents, request: Request, authenticated: bool = Depends(verify_token)):
    """Пачка действий со страницы — в журнал. Ничего не возвращает, кроме числа."""
    now = time.monotonic()
    with _PLAYS_LOCK:
        _UI_EVENTS_WINDOW[:] = [t for t in _UI_EVENTS_WINDOW if now - t < 60]
        if len(_UI_EVENTS_WINDOW) + len(req.events) > UI_EVENTS_PER_MINUTE:
            raise HTTPException(status_code=429, detail="Too many events")
        _UI_EVENTS_WINDOW.extend([now] * len(req.events))
    device = request.headers.get("x-device", "")[:64] or None
    wall = time.time()
    for event in req.events:
        ts = event.t / 1000
        # Часы устройства, сбитые больше чем на сутки, — время получения.
        if abs(ts - wall) > 86400:
            ts = wall
        journal.record(
            "ui",
            _one_line(event.a),
            ts=ts,
            device=device,
            track=event.p or None,
            detail=event.d,
            uid=f"{device or '-'}:{event.i}" if event.i else None,
        )
    return {"ok": True, "n": len(req.events)}


@router.get("/api/events")
def read_events(
    since: float | None = None,
    until: float | None = None,
    src: str = "",
    q: str = Query(default="", max_length=200),
    track: str = Query(default="", max_length=1000),
    device: str = Query(default="", max_length=64),
    limit: int = 1000,
    authenticated: bool = Depends(verify_token),
):
    """Журнал действий за промежуток (секунды Unix). ``src`` — через запятую."""
    sources = [s for s in src.split(",") if s] or None
    return {
        "events": journal.query(since, until, sources, q, track, device, limit),
        "journal": journal.stats(),
    }


@router.post("/api/plays")
def record_play(req: PlayRequest, authenticated: bool = Depends(verify_token)):
    """Record one finished or abandoned track.

    A play count and a last-played date are not a log, so "what was playing at
    this hour" cannot be answered from them. This is where that question gets
    its data.
    """
    wall = time.time()
    started = wall - req.played_seconds
    if req.heard_at is not None:
        if req.heard_at < wall - config.PLAY_HISTORY_DAYS * 86400:
            raise HTTPException(status_code=422, detail="heard_at is older than the journal keeps")
        if req.heard_at > wall + HEARD_AT_SKEW_SECONDS:
            # A device clock set wrong: the time it sent means nothing, but the
            # play is real -- it counts as of its arrival, as before heard_at.
            logger.warning(
                "Play of %s: heard_at %.0f s ahead of this clock, counted as of now",
                _one_line(req.path),
                req.heard_at - wall,
                extra={"task_id": "player"},
            )
        else:
            # A clock slightly ahead would put the end of the play in the future.
            started = min(req.heard_at, started)

    now = time.monotonic()
    with _PLAYS_LOCK:
        window = [t for t in _PLAYS_WINDOW.get("all", []) if now - t < 60]
        if len(window) >= PLAYS_PER_MINUTE:
            # The oldest event leaves the window first; the phone's queue waits for that.
            free_in = max(1, math.ceil(60 - (now - min(window))))
            raise HTTPException(
                status_code=429,
                detail="Too many play events; a played track cannot arrive that often",
                headers={"Retry-After": str(free_in)},
            )
        window.append(now)
        _PLAYS_WINDOW["all"] = window

    if outside.is_outside(req.path):
        return _record_outside_play(req, started)

    # heard_at, exactly as the device sent it, is what makes a resend (a lost
    # answer, two windows flushing one queue) recognisable: a unique index over
    # it ignores the second copy. Without heard_at two plays cannot be told apart.
    cur = db.db_exec(
        "INSERT OR IGNORE INTO plays"
        "(path, played_at, played_seconds, duration, skipped, source, mode, heard_at, shuffled,"
        " engine, deck)"
        " VALUES(?, datetime(?, 'unixepoch', 'localtime'), ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            req.path,
            # played_at has always been when the play ended: kept so.
            int(started + req.played_seconds),
            req.played_seconds,
            req.duration,
            1 if req.skipped else 0,
            req.source,
            req.mode,
            req.heard_at,
            1 if req.shuffled else 0,
            _engine_of(req),
            req.deck.key if req.deck else None,
        ),
    )
    if not cur.rowcount:
        return {"recorded": req.path, "duplicate": True}
    # Колоды обычного перемешивания: прослушивание двигает курсор. Сбой здесь
    # журнал не роняет — колода просто не узнает об этом треке.
    try:
        deck.heard(
            req.path,
            started=started,
            played_seconds=req.played_seconds,
            skipped=req.skipped,
            source_key=req.deck.key if req.deck else None,
            source_round=req.deck.round if req.deck else None,
        )
    except Exception:
        logger.exception(
            "Deck: play of %s not counted", _one_line(req.path), extra={"task_id": "deck"}
        )
    # A listen by ListenBrainz's rule is queued for sending; never fails the journal,
    # but a lost listen is said in the log rather than dropped silently.
    try:
        listenbrainz.queue_listen(req.path, req.played_seconds, req.duration, started)
    except Exception:
        logger.warning(
            "Listen of %s not queued for ListenBrainz",
            req.path,
            exc_info=True,
            extra={"task_id": "player"},
        )
    return {"recorded": req.path}


def _engine_of(req: PlayRequest) -> str | None:
    """Метка движка — только у умного и радио: у остального её нет по смыслу."""
    return req.engine if req.mode in ("smart", "radio") else None


def _record_outside_play(req: PlayRequest, started: float) -> dict:
    """Трек со стороны — в свой журнал (outside_plays), не в plays.

    В ListenBrainz не уходит (решение 19.11.2026), во «Вкус», «Статистику» и
    «Недавно слушали» не попадает: там про фонотеку. Нужен он для честной доли
    пропусков умного перемешивания — с чужими вместе.
    """
    key = outside.track_key(req.path)
    if key is None:
        raise HTTPException(status_code=422, detail="Bad outside track key")
    meta = outside.read_meta(key) or {}
    cur = db.db_exec(
        "INSERT OR IGNORE INTO outside_plays"
        "(key, artist, title, played_at, played_seconds, duration, skipped, mode, heard_at,"
        " shuffled, engine) VALUES(?, ?, ?, datetime(?, 'unixepoch', 'localtime'),"
        " ?, ?, ?, ?, ?, ?, ?)",
        (
            key,
            meta.get("artist") or "",
            meta.get("title") or "",
            int(started + req.played_seconds),
            req.played_seconds,
            req.duration,
            1 if req.skipped else 0,
            req.mode,
            req.heard_at,
            1 if req.shuffled else 0,
            _engine_of(req),
        ),
    )
    if not cur.rowcount:
        return {"recorded": req.path, "outside": True, "duplicate": True}
    return {"recorded": req.path, "outside": True}


@router.get("/api/stats")
def listening_stats(period: stats.Period = "month", authenticated: bool = Depends(verify_token)):
    """Экран «Статистика»: сколько слушали, кого и что чаще, по дням или месяцам.

    Даты — по часам этой машины, как и played_at в журнале.
    """
    return stats.summary(period, library.library_index(), datetime.date.today())


@router.get("/api/stats/wrapped")
def wrapped_stats(
    year: int | None = Query(default=None, ge=2000, le=2100),
    authenticated: bool = Depends(verify_token),
):
    """«Итоги года» (stats.wrapped). Без ``year`` — те, что сейчас уместны:
    до 15 января — прошлого года."""
    today = datetime.date.today()
    return stats.wrapped(year or stats.wrapped_year(today), library.library_index(), today)


@router.get("/api/plays/stats")
def play_stats(authenticated: bool = Depends(verify_token)):
    """Skip rate overall and per queue kind -- the numbers criterion 26 is stated in.

    ``ready`` says whether there is enough of a journal to read anything into
    the difference: 200 plays on each side, or a fortnight. Below that the two
    numbers are noise, and reporting them as a result would be worse than
    reporting nothing.
    """
    overall = db.db_query(
        "SELECT COUNT(*) AS total, SUM(skipped) AS skipped, "
        "COUNT(DISTINCT path) AS distinct_tracks FROM plays"
    )[0]
    total = overall["total"] or 0
    skipped = overall["skipped"] or 0

    by_mode: dict[str, dict[str, Any]] = {}
    for row in db.db_query(
        "SELECT mode, COUNT(*) AS total, SUM(skipped) AS skipped FROM plays GROUP BY mode"
    ):
        mode_total = row["total"] or 0
        mode_skipped = row["skipped"] or 0
        by_mode[row["mode"] or "manual"] = {
            "plays": mode_total,
            "skipped": mode_skipped,
            "skip_rate": round(mode_skipped / mode_total, 4) if mode_total else None,
        }

    smart, plain = by_mode.get("smart", {}), by_mode.get("plain", {})
    ready = min(smart.get("plays", 0), plain.get("plays", 0)) >= 200
    difference = None
    if smart.get("skip_rate") is not None and plain.get("skip_rate") is not None:
        difference = round(plain["skip_rate"] - smart["skip_rate"], 4)

    # Треки со стороны — отдельно и вместе со своими в умном: доля пропусков
    # умного без них была лучше настоящей (разбор 19.11.2026).
    out = db.db_query("SELECT COUNT(*) AS total, SUM(skipped) AS skipped FROM outside_plays")[0]
    out_total, out_skipped = out["total"] or 0, out["skipped"] or 0
    out_smart = db.db_query(
        "SELECT COUNT(*) AS total, SUM(skipped) AS skipped FROM outside_plays WHERE mode = 'smart'"
    )[0]
    smart_all = smart.get("plays", 0) + (out_smart["total"] or 0)
    smart_all_skipped = smart.get("skipped", 0) + (out_smart["skipped"] or 0)

    return {
        "plays": total,
        "skipped": skipped,
        "skip_rate": round(skipped / total, 4) if total else None,
        "distinct_tracks": overall["distinct_tracks"] or 0,
        "by_mode": by_mode,
        "outside": {
            "plays": out_total,
            "skipped": out_skipped,
            "skip_rate": round(out_skipped / out_total, 4) if out_total else None,
            "banned": len(outside.banned()),
            # Умное вместе с его чужими (радио не в счёт).
            "smart_with_outside_skip_rate": (
                round(smart_all_skipped / smart_all, 4) if smart_all else None
            ),
        },
        "comparison": {
            "ready": ready,
            "difference": difference,
            # Criterion 26: five percentage points, on one listener, so
            # indicative rather than significant.
            "passes": bool(ready and difference is not None and difference >= 0.05),
        },
    }
