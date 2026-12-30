"""Маршруты перемешивания: умное, колода, радио, треки со стороны, сравнение вслепую."""

import logging
import secrets
import time
from contextvars import ContextVar
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import (
    api_import,
    artist_graph,
    db,
    deck,
    ingest,
    library,
    outside,
    playlist_similar,
    playlists,
    radio,
    shuffle,
    sonic,
    taste,
)
from .api_common import _one_line, verify_token

logger = logging.getLogger("adder.app")

router = APIRouter()


class DeckRequest(BaseModel):
    # Пусто — вся фонотека.
    playlist: str = Field(default="", max_length=1000)
    # Устройство (случайный номер в браузере): два устройства сразу не берут
    # одни и те же ближайшие треки.
    device: str = Field(default="", max_length=64)
    # Только эти пути — перемешать очередь, а не весь набор.
    paths: list[Annotated[str, Field(max_length=4096)]] | None = Field(
        default=None, max_length=20000
    )


# ---------------------------------------------------------------------------
# Shuffling
# ---------------------------------------------------------------------------


def _shuffle_tracks() -> list[shuffle.Track]:
    """Everything the queue builder needs, out of the three tables that hold it."""
    features = db.db_query("SELECT path, tempo, energy, brightness, music_key FROM audio_features")
    plays = db.db_query(
        "SELECT path, CAST(strftime('%H', played_at) AS INTEGER) AS hour, "
        "skipped, played_seconds, duration "
        "FROM plays ORDER BY played_at DESC, id DESC LIMIT 2000"
    )
    now = time.time()
    return shuffle.tracks_from_rows(
        library.library_index(),
        features,
        plays,
        int(time.strftime("%H")),
        taste_rows=taste.recent_plays(now),
        removals=taste.recent_removals(now),
        now=now,
    )


_LESSONS: dict[str, Any] = {"space": None, "at": 0.0, "lessons": None}
_LESSONS_TTL = 600


def _sonic_space(pool: list[shuffle.Track], force: bool = False) -> sonic.Space | None:
    """Пространство звучания, если новое умное может строить очередь из ``pool``.

    None — старое умное: выбрано в настройках, ночной расчёт ещё не прошёл
    набор (меньше sonic.MIN_COVERAGE) или пространство не собралось.
    ``force`` — не смотреть на настройку (слепое сравнение).
    """
    if not force and sonic.engine_level() != "sonic":
        return None
    try:
        space = sonic.load_space(library.library_index())
    except Exception:  # noqa: BLE001 — сломанное звучание не ломает перемешивание
        logger.exception("Звучание не загрузилось — умное по темпу")
        return None
    if sonic.coverage(pool, space) < sonic.MIN_COVERAGE:
        return None
    return space


def _sonic_lessons(space: sonic.Space) -> sonic.Lessons:
    """Уроки пропусков по облакам; пересчёт раз в 10 минут или с новым
    пространством (облака другие — и уроки другие)."""
    if _LESSONS["space"] is space and time.monotonic() - _LESSONS["at"] < _LESSONS_TTL:
        return _LESSONS["lessons"]
    rows = db.db_query(
        "SELECT path, CAST(strftime('%s', played_at) AS REAL) AS at, skipped, played_seconds, "
        "(mode = 'manual' AND shuffled = 0) AS ordered "
        "FROM plays ORDER BY played_at, id"
    )
    lessons = sonic.learn(rows, space)
    _LESSONS.update(space=space, at=time.monotonic(), lessons=lessons)
    return lessons


# Каким движком на самом деле собрана последняя своя часть очереди в этом
# запросе: «sonic» или «classic». Метка едет с каждым треком очереди и с
# прослушиванием в журнал (plays.engine) — иначе пропуски нового и старого
# умного смешались бы под одним mode='smart' (разбор этапа 5).
# Кортеж: очередь может собираться в несколько проходов (радио: станция и
# добор), и метка «sonic» честна, только если все проходы были по звуку.
_ENGINE_USED: ContextVar[tuple[str, ...]] = ContextVar("engine_used", default=())


def _engine_used() -> str | None:
    """Движок всей очереди запроса: sonic — только если все её части по звуку."""
    parts = _ENGINE_USED.get()
    if not parts:
        return None
    return "sonic" if all(p == "sonic" for p in parts) else "classic"


def _last_engine() -> str | None:
    parts = _ENGINE_USED.get()
    return parts[-1] if parts else None


def _mark(engine: str) -> None:
    _ENGINE_USED.set((*_ENGINE_USED.get(), engine))


def _engine_queue(
    tracks: list[shuffle.Track],
    size: int,
    core: set[str] | None = None,
    previous: shuffle.Track | None = None,
    seed: int | None = None,
    focus_artist: str = "",
    engine: str = "",
) -> list[shuffle.Track]:
    """Своя часть умной очереди — новым движком или старым.

    ``core`` — подборка: новое умное перемешивает только её; старое, как и
    раньше, доигрывает из ``tracks``, когда подборка кончилась.
    ``engine`` — «sonic» или «classic» насильно (слепое сравнение).
    """
    pool = [t for t in tracks if t.path in core] if core is not None else tracks
    space = None
    if engine != "classic":
        space = _sonic_space(pool, force=engine == "sonic")
    if space is not None:
        try:
            meta = {row["path"]: row for row in library.library_index()}
            queue = sonic.build_session(
                pool,
                space,
                meta,
                size=size,
                seed=seed,
                previous=previous,
                lessons=_sonic_lessons(space),
                artist_sim=artist_graph.similarity_function(),
                focus_artist=focus_artist,
            )
            _mark("sonic")
            return queue
        except Exception:  # noqa: BLE001 — сбой нового движка не ломает перемешивание
            logger.exception("Умное по звуку упало — очередь по темпу")
    _mark("classic")
    return shuffle.build_queue(
        tracks, size=size, core=core, outside_share=0.0, previous=previous, seed=seed
    )


def _stamp(payload: list[dict]) -> list[dict]:
    """Каждому треку очереди — движок, которым она собрана (см. _ENGINE_USED)."""
    engine = _engine_used()
    if engine is None:  # движок не вызывался (порция — один стартовый трек)
        return payload
    for entry in payload:
        entry["engine"] = engine
    return payload


def _block_slots(queue: list[shuffle.Track]) -> tuple[set[int] | None, Any]:
    """Стыки блоков новой умной очереди и язык трека — для outside.weave.

    Очередь старого движка — (None, None): чужое встаёт где угодно, как раньше.
    """
    if _last_engine() != "sonic":
        return None, None
    space = sonic.load_space(library.library_index())
    if space is None:
        return None, None
    clouds = [space.cloud_of(t.path) for t in queue]
    slots = {i for i in range(len(queue) - 1) if clouds[i] != clouds[i + 1]}
    slots.add(len(queue) - 1)
    tongue = {t.path: space.language[space.index[t.path]] for t in queue if t.path in space}

    def language(item: dict) -> str | None:
        if item.get("path") in tongue:
            return tongue[item["path"]]
        if "seed" in item:  # чужой кандидат: по названию и имени
            text = f"{item.get('artist') or ''} {item.get('title') or ''}"
            return sonic.RU if sonic.is_cyrillic_text(text) >= 0.3 else sonic.OTHER
        return None

    return slots, language


def _queue_payload(queue: list[shuffle.Track], core: set[str] | None = None) -> list[dict]:
    by_path = {row["path"]: row for row in library.library_index()}
    out = []
    for track in queue:
        row = by_path.get(track.path, {})
        entry = {
            "path": track.path,
            "artist": row.get("artist") or track.artist,
            "title": row.get("title") or track.path,
            "duration": row.get("duration"),
            "tempo": track.tempo,
        }
        if core is not None:
            # Чтобы в очереди было видно, что пришло со стороны, а не гадать.
            entry["outside"] = track.path not in core
        out.append(entry)
    return out


@router.get("/api/shuffle")
def smart_shuffle(
    size: int = 50,
    mode: str = "smart",
    playlist: str = "",
    authenticated: bool = Depends(verify_token),
):
    """Build a queue: neighbours that follow each other, and the shelf covered.

    ``mode=plain`` is uniform random, kept as the thing the smart one is
    measured against rather than as a feature.

    ``playlist`` — перемешать подборку, не забывая про остальную фонотеку:
    подборка остаётся костяком очереди, и примерно треть мест достаётся
    подходящим трекам со стороны. Без него перемешивается вся фонотека, как
    раньше.
    """
    # Как у /api/shuffle/smart: size=-1 отдавал всю фонотеку без одного трека.
    size = min(max(size, 1), 200)
    tracks = _shuffle_tracks()
    if not tracks:
        return {"mode": mode, "queue": [], "report": {}, "analysed": 0}

    core: set[str] | None = None
    if playlist:
        # read() сам отвечает 404, если подборки нет.
        core = {entry.path for entry in playlists.read(playlist).entries}
        known = {track.path for track in tracks}
        core &= known

    if mode == "plain":
        # Ровно то, с чем сравнивают: равномерно и только из подборки, если её
        # назвали. Подмешивать сюда сторону нельзя — иначе сравнение сломано.
        pool = [t for t in tracks if t.path in core] if core else tracks
        queue = shuffle.plain_shuffle(pool, size=size)
        body = _shuffle_body(mode, tracks, queue, _queue_payload(queue))
    else:
        queue, payload = _smart_queue(tracks, size, core)
        body = _shuffle_body(mode, tracks, queue, _stamp(payload))
        # Какое умное собрало очередь на самом деле: новое (по звучанию) или
        # старое — выбранное, или пока звучание набора не посчитано.
        body["engine"] = _engine_used()
    if core is not None:
        body["playlist"] = playlist
        body["core"] = len(core)
    return body


def _shuffle_body(mode: str, tracks: list, queue: list, payload: list[dict]) -> dict:
    return {
        "mode": mode,
        "queue": payload,
        "report": shuffle.queue_report(queue),
        "analysed": sum(1 for track in tracks if track.tempo),
        "total": len(tracks),
        # Не из подборки (своё со стороны и новое) и отдельно — новое, чего
        # нет в фонотеке. Подпись под кнопкой называет оба числа.
        "outside": sum(1 for entry in payload if entry.get("outside")),
        "external": sum(1 for entry in payload if entry.get("external")),
    }


def _smart_queue(
    tracks: list[shuffle.Track], size: int, core: set[str] | None
) -> tuple[list[shuffle.Track], list[dict]]:
    """Умная очередь: своё по темпу и примерно каждый третий трек — новый.

    Сначала строится очередь своих — на треть короче, — и уже к её артистам
    Deezer подбирает похожее, чего в фонотеке нет. Так новое подбирается к
    тому, что на самом деле заиграет, а не к фонотеке вообще.

    Если Deezer молчит (нет сети), очередь собирается как раньше, целиком
    из фонотеки: перемешивание не должно ломаться от чужого сервиса.
    """
    outside.cleanup_now_and_then()
    share = outside.mix_share()
    if not share:
        # «Подмешивать новое» выключено: ни нового, ни своего со стороны —
        # умное перемешивание подборки (альбома, выдачи) остаётся внутри неё.
        if core is not None:
            tracks = [track for track in tracks if track.path in core]
        queue = _engine_queue(tracks, size, core)
        return queue, _queue_payload(queue, core)
    want = round(size * share)
    local = _engine_queue(tracks, size - want, core)
    found = outside.candidates(
        [track.artist for track in local],
        outside.library_keys(library.library_index()),
        want,
        fresh=True,
    )
    found = outside.one_per_artist(found)
    if not found:
        if _last_engine() == "sonic":
            # Новое умное своё со стороны (треки фонотеки вне подборки) не
            # подмешивает: блоки строятся из облаков самой подборки.
            queue = _engine_queue(tracks, size, core)
        else:
            queue = shuffle.build_queue(tracks, size=size, core=core, outside_share=share)
        return queue, _queue_payload(queue, core)
    if len(found) < want:
        # Нашлось меньше, чем мест под новое: своих берём больше, чтобы очередь
        # не укорачивалась. Артисты чуть другие — новое всё равно встанет рядом
        # с похожим, а если нет, то просто между своими.
        local = _engine_queue(tracks, size - len(found), core)
    slots, language = _block_slots(local)
    payload = outside.weave(
        _queue_payload(local, core), found, len(found), slots=slots, language=language
    )
    woven = _woven(found, payload)
    outside.remember(woven)
    outside.mark_shown([item["key"] for item in woven])
    payload, more = _top_up(payload, local, tracks, size, core)
    return local + more, payload


def _woven(found: list[dict], payload: list[dict]) -> list[dict]:
    """Только вплетённые кандидаты: невставленных «предложенными» не считать."""
    paths = {entry["path"] for entry in payload if entry.get("external")}
    return [item for item in found if outside.PREFIX + item["key"] in paths]


def _top_up(
    payload: list[dict],
    local: list[shuffle.Track],
    tracks: list[shuffle.Track],
    size: int,
    core: set[str] | None,
    skip: set[str] | frozenset[str] = frozenset(),
    focus_artist: str = "",
) -> tuple[list[dict], list[shuffle.Track]]:
    """Добрать своих в конец, если чужим не нашлось места на стыках блоков —
    иначе очередь выходила короче заказанной (рецензия этапа 5).

    Подборка (``core``) не покидается: кончилась — очередь короче, как и без
    подмешивания. Пустой добор движок не отмечает — метка очереди та же.
    """
    short = size - len(payload)
    if short <= 0:
        return payload, []
    used = {entry["path"] for entry in payload} | set(skip)
    rest = [t for t in tracks if t.path not in used and (core is None or t.path in core)]
    if not rest:
        return payload, []
    marks = _ENGINE_USED.get()
    more = _engine_queue(
        rest, short, previous=local[-1] if local else None, focus_artist=focus_artist
    )
    if not more:
        _ENGINE_USED.set(marks)
    return payload + _queue_payload(more, core), more


class SmartShuffleRequest(BaseModel):
    """Перемешать что угодно: альбом, выдачу поиска, текущую очередь."""

    paths: list[str] = []
    size: int = 50


def _deck_set(playlist: str) -> tuple[str, list[str], dict[str, dict]]:
    """Ключ колоды, её набор (без повторов строк, только то, что есть в
    фонотеке) и теги для баланса."""
    rows = library.library_index()
    if not rows:
        # Диск не смонтирован или папка пуста: по такому набору колода
        # подборки потеряла бы весь круг. Плеер в ответ тасует сам.
        raise HTTPException(status_code=503, detail="Library is not readable right now")
    meta = {row["path"]: row for row in rows}
    if not playlist:
        return deck.LIBRARY_KEY, list(dict.fromkeys(meta)), meta
    # read() сам отвечает 404, если подборки нет.
    entries = playlists.read(playlist).entries
    members = list(dict.fromkeys(e.path for e in entries if e.path in meta))
    return deck.playlist_key(playlist), members, meta


def _deck_reader(playlist: str, key: str, members: list[str], meta: dict[str, dict], weight):
    """Как колоде перечитать набор посреди расчёта (deck.take, ``reread``) и
    подмес, который считает по последнему прочитанному."""
    latest = (members, meta)

    def reread() -> tuple[list[str], dict[str, dict]]:
        nonlocal latest
        latest = _deck_set(playlist)[1:]
        return latest

    if _library_mix(key, members, meta, weight) is None:
        return reread, None

    def mix(exclude: set[str]) -> list[str]:
        pick = _library_mix(key, *latest, weight)
        return pick(exclude) if pick is not None else []

    return reread, mix


@router.post("/api/deck/take")
def deck_take(req: DeckRequest, authenticated: bool = Depends(verify_token)):
    """Обычное перемешивание подборки или фонотеки: что играть дальше по
    общей колоде (adder/deck.py). Курсор двигают прослушивания, не этот запрос."""
    key, members, meta = _deck_set(req.playlist)
    weight = _taste_weight(meta)
    reread, mix = _deck_reader(req.playlist, key, members, meta, weight)
    return deck.take(
        key,
        members,
        meta,
        req.device,
        req.paths,
        weight=weight,
        mix=mix,
        cloud=_cloud_lookup(meta) if deck.wants_steer(key) else None,
        reread=reread,
    )


def _cloud_lookup(meta: dict[str, dict]):
    """Облако звучания трека (adder/sonic.py) — для смены звучания в колоде
    после пропусков подряд. Сбой не роняет выдачу: без облаков колода просто
    не меняет звучание."""
    try:
        space = sonic.load_space(list(meta.values()))
    except Exception:
        logger.warning("Deck: sound space unavailable", exc_info=True, extra={"task_id": "deck"})
        space = None

    def cloud_of(path: str) -> int | None:
        return space.cloud_of(path) if space is not None else None

    return cloud_of


# Подмешанное из фонотеки не повторяется, пока недавно звучало.
MIX_RECENT_DAYS = 14


def _library_mix(key: str, members: list[str], meta: dict[str, dict], weight):
    """Похожее из фонотеки для обычного перемешивания подборки
    (adder/deck.py, ``library_mix``): по звучанию, как «Похожие треки» под
    подборкой, без пропущенного и недавно звучавшего, без нелюбимого. Для
    фонотеки и при выключенной настройке — ничего."""
    if key == deck.LIBRARY_KEY or not deck.mix_enabled():
        return None

    def pick(exclude: set[str]) -> list[str]:
        rows = list(meta.values())
        space = None
        try:
            space = sonic.load_space(rows)
        except Exception:  # noqa: BLE001 — без звучания — по артистам
            logger.exception("Звучание не загрузилось — подмес по артистам")
        covered = sum(1 for row in rows if space is not None and row["path"] in space)
        if covered < sonic.MIN_COVERAGE * max(1, len(rows)):
            space = None
        recent = {
            row["path"]
            for row in db.db_query(
                "SELECT DISTINCT path FROM plays"
                " WHERE played_at >= datetime('now', 'localtime', ?)",
                (f"-{MIX_RECENT_DAYS} days",),
            )
        }
        disliked = {p for p in meta if float(weight(p)) < deck.DREG_WEIGHT}
        skip = exclude | recent | disliked | radio.recently_skipped()
        tracks = playlist_similar.from_library(
            members, rows, space, skipped=skip, limit=deck.MIX_BATCH, seed=key
        )
        return [t["path"] for t in tracks]

    return pick


def _taste_weight(meta: dict[str, dict] | None = None):
    """Множитель вкуса трека для колоды (adder/taste.py); неизвестный — 1.
    Считается при первом обращении: колода строится заново редко, а take
    зовут на каждый трек (ревью 02.12.2026). С ``meta`` и настройкой
    «Новое и давнее — раньше» — ещё и подъём нового и давно не звучавшего."""
    known: dict[str, float] | None = None

    def weight(path: str) -> float:
        nonlocal known
        if known is None:
            known = taste.current_multipliers()
            if meta and taste.fresh_enabled():
                last, full = taste.play_history()
                boost = taste.fresh_multipliers(meta.values(), known, last, full)
                for p, m in boost.items():
                    known[p] = known.get(p, 1.0) * m
        return known.get(path, 1.0)

    return weight


@router.post("/api/deck/reshuffle")
def deck_reshuffle(req: DeckRequest, authenticated: bool = Depends(verify_token)):
    """«Перемешать заново»: новый порядок несыгранной части круга."""
    key, members, meta = _deck_set(req.playlist)
    weight = _taste_weight(meta)
    reread, mix = _deck_reader(req.playlist, key, members, meta, weight)
    return deck.reshuffle(
        key,
        members,
        meta,
        req.device,
        req.paths,
        weight=weight,
        mix=mix,
        reread=reread,
    )


class FeedbackRequest(BaseModel):
    """Что человек сделал с треком в очереди, кроме прослушивания."""

    path: str = Field(min_length=1, max_length=4096)
    kind: Literal["removed"]
    mode: str = Field(default="", max_length=20)
    # Колода, из которой трек стоял в очереди; пусто — не обычное перемешивание.
    deck: str = Field(default="", max_length=1100)


@router.post("/api/feedback")
def feedback(req: FeedbackRequest, authenticated: bool = Depends(verify_token)):
    """Убрали из очереди — штраф треку (adder/taste.py), а при обычном
    перемешивании — ещё и место в конце круга всех колод, где он есть."""
    taste.record_removed(req.path, req.mode)
    moved = bool(req.deck and deck.removed(req.path))
    logger.info(
        "Убран из очереди (%s): %s",
        req.mode or "?",
        _one_line(req.path),
        extra={"task_id": "taste"},
    )
    return {"ok": True, "deck_moved": moved}


@router.post("/api/shuffle/smart")
def smart_shuffle_of(req: SmartShuffleRequest, authenticated: bool = Depends(verify_token)):
    """Умное перемешивание для любого набора треков, а не только подборки.

    Треки набора — костяк очереди, как у подборки. Пустой набор — вся
    фонотека. Неизвестные пути молча отбрасываются: набор мог собраться до
    того, как трек удалили.
    """
    if len(req.paths) > 5000:
        raise HTTPException(status_code=400, detail="Слишком много треков для перемешивания")
    size = min(max(req.size, 1), 200)
    tracks = _shuffle_tracks()
    if not tracks:
        return {"mode": "smart", "queue": [], "report": {}, "analysed": 0}
    core = None
    if req.paths:
        core = set(req.paths) & {track.path for track in tracks}
        if not core:
            raise HTTPException(status_code=404, detail="Этих треков нет в фонотеке")
    queue, payload = _smart_queue(tracks, size, core)
    body = _shuffle_body("smart", tracks, queue, _stamp(payload))
    body["engine"] = _engine_used()
    if core is not None:
        body["core"] = len(core)
    return body


def _radio_engine(
    eligible: list[shuffle.Track],
    size: int,
    core: set[str] | None,
    previous: shuffle.Track | None,
    seed: int | None,
    focus_artist: str,
) -> list[shuffle.Track]:
    """Радио на том же движке, что умное: сначала круг станции, а когда он
    кончился — добор из остальной фонотеки с весом похожести на артиста.

    Старый движок добирает сам (build_queue с core); новый перемешивает только
    круг, и недостачу добираем вторым проходом, продолжая от последнего трека
    станции. Раньше маленький круг выбрасывался целиком (разбор этапа 5).
    """
    queue = _engine_queue(
        eligible, size, core=core, previous=previous, seed=seed, focus_artist=focus_artist
    )
    if core is not None and len(queue) < size:
        taken = {t.path for t in queue} | ({previous.path} if previous else set())
        rest = [t for t in eligible if t.path not in taken]
        queue += _engine_queue(
            rest,
            size - len(queue),
            previous=queue[-1] if queue else previous,
            seed=None if seed is None else seed + 1,
            focus_artist=focus_artist,
        )
    return queue


class RadioRequest(BaseModel):
    """Радио от трека (``path``) или от артиста (``artist``) — одно из двух.

    ``recent`` — последние треки очереди радио по порядку: их в порции не
    будет, а последний из них — тот, за которым порция продолжает.
    """

    path: str = Field(default="", max_length=4096)
    artist: str = Field(default="", max_length=300)
    recent: list[Annotated[str, Field(max_length=4096)]] = Field(
        default_factory=list, max_length=radio.WINDOW
    )
    size: int = Field(default=radio.PORTION, ge=1, le=50)


@router.post("/api/radio")
def radio_portion(req: RadioRequest, authenticated: bool = Depends(verify_token)):
    """Следующая порция радио. Пустая очередь — играть больше нечего.

    Без сети (Deezer молчит) радио всё равно собирается — из всей фонотеки
    по темпу, без нового: как умное перемешивание.
    """
    if bool(req.path) == bool(req.artist.strip()):
        raise HTTPException(status_code=400, detail="Нужен трек или артист — одно из двух")
    tracks = _shuffle_tracks()
    seed_artist = req.artist.strip()
    if req.path:
        if outside.is_outside(req.path):
            key = outside.track_key(req.path)
            meta = outside.read_meta(key) if key else None
            if meta is None:
                raise HTTPException(status_code=404, detail="Этого трека уже нет")
            seed_artist = meta.get("artist") or ""
        else:
            track = next((t for t in tracks if t.path == req.path), None)
            if track is None:
                raise HTTPException(status_code=404, detail="Этого трека нет в фонотеке")
            seed_artist = track.artist
    outside.cleanup_now_and_then()
    skipped = radio.recently_skipped()
    local, found = radio.build(
        tracks,
        seed_artist,
        req.recent,
        previous=req.recent[-1] if req.recent else None,
        size=req.size,
        have=outside.library_keys(library.library_index()),
        skipped=skipped,
        engine=_radio_engine,
    )
    slots, language = _block_slots(local)
    payload = outside.weave(
        _queue_payload(local), found, len(found), slots=slots, language=language
    )
    woven = _woven(found, payload)
    outside.remember(woven)
    outside.mark_shown([item["key"] for item in woven])
    if local:
        # Добор — с теми же исключениями, что у радио: уже игравшее и недавно
        # пропущенное, и с весом похожести на артиста станции.
        payload, _ = _top_up(
            payload,
            local,
            tracks,
            req.size,
            None,
            skip=set(req.recent) | skipped,
            focus_artist=seed_artist,
        )
    payload = _stamp(payload)
    return {
        "artist": seed_artist,
        "engine": _engine_used(),
        "queue": payload,
        "external": sum(1 for entry in payload if entry.get("external")),
    }


class OutsideKeysRequest(BaseModel):
    keys: list[str]


@router.get("/api/outside/status")
def outside_status(keys: str = "", authenticated: bool = Depends(verify_token)):
    """Состояние треков со стороны: wanted, pending, later, ready, failed, unknown."""
    wanted = [key for key in keys.split(",") if key][:50]
    return {
        "status": {
            key: outside.player_status(key)
            for key in wanted
            if outside.track_key(outside.PREFIX + key)
        }
    }


@router.post("/api/outside/prefetch")
def outside_prefetch(req: OutsideKeysRequest, authenticated: bool = Depends(verify_token)):
    """Скачать заранее. Плеер просит следующие треки, пока играет текущий."""
    return {"status": outside.request(req.keys[:10])}


@router.post("/api/outside/{key}/keep")
def outside_keep(key: str, authenticated: bool = Depends(verify_token)):
    """«В фонотеку»: скачанный трек идёт обычным путём импорта.

    Тем же, что и файл с диска: проверка на дубликат, теги, обложка, папка
    артиста. Отдельного пути в фонотеку у трека со стороны нет —
    иначе он оказался бы там без того, что проверяется у всех остальных.
    """
    if outside.track_key(outside.PREFIX + key) is None:
        raise HTTPException(status_code=400, detail="Bad outside track key")
    meta = outside.read_meta(key)
    found = outside.audio_file(key)
    if meta is None or found is None:
        # Не скачан — сразу просим скачать, чтобы повторное нажатие сработало.
        # Состояние в ответе: плеер отличает «ещё качается» от «не нашёлся».
        state = outside.request([key], keep=True).get(key, "unknown") if meta else "unknown"
        return JSONResponse(
            status_code=409,
            content={"detail": "Трек ещё не скачан", "status": state},
        )
    name = ingest.sanitize_filename(f"{meta['artist']} - {meta['title']}") + ".m4a"
    source_key, _ = ingest.stash_upload(found.read_bytes(), name)
    tid = api_import._queue_source(source_key)
    if tid is not None:
        return {"task": tid, "queued": True}
    # Не поставлен: уже качается или уже в фонотеке — как у /api/add (_why_not).
    [task] = db.db_query("SELECT * FROM tasks WHERE url = ?", (source_key,)) or [None]
    why = api_import._why_not(source_key, task, {}) or {"why": "active"}
    return {"task": task["id"] if task else None, "queued": False, **why}


@router.post("/api/outside/{key}/ban")
def outside_ban(key: str, authenticated: bool = Depends(verify_token)):
    """«Не предлагать»: этот трек больше не подмешивается ни в умное, ни в радио."""
    if outside.track_key(outside.PREFIX + key) is None:
        raise HTTPException(status_code=400, detail="Bad outside track key")
    outside.ban(key)
    return {"banned": key}


# Что сравнивает /api/shuffle/blind сейчас (см. blind_trials.kind в db.py).
BLIND_KIND = "sonic"


@router.post("/api/shuffle/blind")
def start_blind_trial(size: int = 30, authenticated: bool = Depends(verify_token)):
    """Two queues, one of each kind, without saying which is which.

    The only honest way to answer "is it actually better". Which side got the
    smart queue is recorded here and not returned, so the answer cannot be
    read off the response.
    """
    size = min(max(size, 4), 100)
    tracks = _shuffle_tracks()
    if len(tracks) < 4:
        raise HTTPException(status_code=400, detail="Not enough tracks to compare")

    # С 19.11.2026 сравниваются новое умное (по звучанию) и старое (по темпу):
    # старое против обычного уже выиграно. Без звучания сравнивать нечего.
    if _sonic_space(tracks, force=True) is None:
        raise HTTPException(
            status_code=409,
            detail="Звучание фонотеки ещё не посчитано — сравнивать пока нечего",
        )
    smart = _engine_queue(tracks, size, engine="sonic")
    plain = _engine_queue(tracks, size, engine="classic")
    smart_side = secrets.choice(["A", "B"])

    cur = db.db_exec(
        "INSERT INTO blind_trials(smart_side, kind) VALUES(?, ?)", (smart_side, BLIND_KIND)
    )

    def blind(queue: list) -> list[dict]:
        # Без темпа: по нему умную сторону видно сразу — у неё он ровный.
        return [
            {key: value for key, value in entry.items() if key != "tempo"}
            for entry in _queue_payload(queue)
        ]

    return {
        "trial": cur.lastrowid,
        "A": blind(smart if smart_side == "A" else plain),
        "B": blind(plain if smart_side == "A" else smart),
    }


class BlindChoiceRequest(BaseModel):
    choice: str


@router.post("/api/shuffle/blind/{trial_id}")
def finish_blind_trial(
    trial_id: int,
    req: BlindChoiceRequest,
    authenticated: bool = Depends(verify_token),
):
    choice = (req.choice or "").strip().upper()
    if choice not in {"A", "B"}:
        raise HTTPException(status_code=400, detail="Choice must be A or B")

    rows = db.db_query("SELECT smart_side, choice FROM blind_trials WHERE id = ?", (trial_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="No such trial")

    # Условие — в самом UPDATE: два одновременных ответа не запишут оба.
    cur = db.db_exec(
        "UPDATE blind_trials SET choice = ?, decided_at = datetime('now','localtime') "
        "WHERE id = ? AND choice IS NULL",
        (choice, trial_id),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=409, detail="This trial already has an answer")
    return {"trial": trial_id, "recorded": choice}


@router.get("/api/shuffle/blind/results")
def blind_results(authenticated: bool = Depends(verify_token)):
    """How the comparison stands. Acceptance is 7 of 10 or better."""
    rows = db.db_query(
        "SELECT smart_side, choice FROM blind_trials WHERE choice IS NOT NULL AND kind = ?",
        (BLIND_KIND,),
    )
    decided = len(rows)
    smart_chosen = sum(1 for row in rows if row["choice"] == row["smart_side"])
    return {
        "decided": decided,
        "smart_chosen": smart_chosen,
        "share": round(smart_chosen / decided, 3) if decided else None,
        "passes": decided >= 10 and smart_chosen / decided >= 0.7,
    }
