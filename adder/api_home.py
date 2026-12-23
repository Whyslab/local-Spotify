"""Маршруты главной: подборки под настроение, находки, картинки артистов."""

import logging
import secrets
import threading
import time
import zlib
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from fastapi.responses import Response

from . import (
    api_shuffle,
    artist_photos,
    config,
    db,
    duplicates,
    ear,
    library,
    moods,
    releases,
    repair,
    runtime,
    shelves,
    similar,
    sonic,
    stats,
    thumbs,
    uncensored,
    webcovers,
    weekly,
)
from .api_common import verify_token

logger = logging.getLogger("adder.app")

router = APIRouter()

# «Под настроение» на главной считались заново при каждом её открытии:
# 0,5 с на сервере (3,5 с после перезапуска) — почти всё время ответа
# /api/home. Полки и так меняются раз в сутки (shelves.shelf_seed), поэтому
# ответ живёт MOOD_CACHE_TTL секунд или до перемен: другие сутки полок,
# фонотека изменилась (invalidate_library_index), другое умное, новые
# измерения темпа, пересобралось звучание.
MOOD_CACHE_TTL = 15 * 60
_MOOD_CACHE: dict[str, Any] = {"key": None, "at": 0.0, "value": None}
_MOOD_CACHE_LOCK = threading.Lock()


def _mood_shelves(features: list[dict], ahead: float = 0.0) -> list[dict]:
    """``ahead`` — считать устаревшим на столько секунд раньше: так прогрев
    обновляет подборки до того, как их срок застанет человека."""
    # Номер пространства, а не подпись таблицы: новое звучание считается в фоне,
    # и полки по прежнему запомнились бы под новой подписью на все 15 минут.
    sound = None
    if sonic.engine_level() == "sonic":
        try:
            space = sonic.load_space(library.library_index())
            sound = space.serial if space is not None else None
        except Exception:  # noqa: BLE001 — ключ без звучания; сбой запишет сам расчёт
            sound = None
    key = (
        shelves.shelf_seed(),
        library.index_generation(),
        sonic.engine_level(),
        len(features),
        sound,
    )
    with _MOOD_CACHE_LOCK:
        if _MOOD_CACHE["key"] == key and time.time() - _MOOD_CACHE["at"] < MOOD_CACHE_TTL - ahead:
            return _MOOD_CACHE["value"]
    value = _compute_mood_shelves(features)
    with _MOOD_CACHE_LOCK:
        _MOOD_CACHE.update({"key": key, "at": time.time(), "value": value})
    return value


def _compute_mood_shelves(features: list[dict]) -> list[dict]:
    """Подборки по настроению: по звучанию и в порядке нового умного, если
    звучание посчитано, иначе — как раньше, по темпу и громкости."""
    rows = library.library_index()
    by_path = {row["path"]: row for row in rows}

    def as_tracks(paths: list[str]) -> list[dict]:
        return [
            {k: by_path[p].get(k) for k in ("path", "artist", "title", "album", "duration")}
            for p in paths
            if p in by_path
        ]

    seed = shelves.shelf_seed()
    tracks = api_shuffle._shuffle_tracks()
    space = api_shuffle._sonic_space(tracks)
    chosen_moods = moods.sonic_collections(space, limit=40, seed=seed) if space else []
    if not chosen_moods:
        return [
            {"key": m.key, "name": m.name, "hint": m.hint, "tracks": as_tracks(m.paths)}
            for m in moods.collections(features, limit=40, seed=seed)
        ]
    out = []
    for m in chosen_moods:
        chosen = set(m.paths)
        # Зерно — от дня и подборки, не hash(): тот меняется с каждым запуском.
        ordered = api_shuffle._engine_queue(
            tracks, len(chosen), core=chosen, seed=zlib.crc32(f"{seed}:{m.key}".encode())
        )
        out.append(
            {
                "key": m.key,
                "name": m.name,
                "hint": m.hint,
                "tracks": as_tracks([t.path for t in ordered]),
            }
        )
    return out


def _warm_home() -> None:
    try:
        # Без заготовки подборки недели: перезапуск службы, когда никто не
        # слушает, не должен качать треки с YouTube (рецензия 24.11.2026).
        _home_payload(prefetch=False)
    except Exception:  # noqa: BLE001 — прогрев не обязателен, первая главная посчитает сама
        logger.info("Прогрев главной не вышел", exc_info=True, extra={"task_id": "system"})


# Главная обычно отвечает за полсекунды, но первый за час-другой заход ждал и
# 5, и 10 с: обход папки, срок подборок и пересборка звучания доставались ему
# (ревью 20.12, п. 32). Дорогое считается здесь, раз в две минуты; лёгкое
# (недавнее, счётчики) — как раньше, на каждый запрос, и потому свежее.
KEEP_HOME_SECONDS = 120


def _keep_home_ready() -> None:
    _warm_home()
    while not runtime.shutdown_event.wait(KEEP_HOME_SECONDS):
        _refresh_home()


def _refresh_home() -> None:
    try:
        library.library_index()
        features = db.db_query("SELECT path, tempo, energy, brightness FROM audio_features")
        _mood_shelves(features, ahead=2 * KEEP_HOME_SECONDS)
    except Exception:  # noqa: BLE001 — не вышло сейчас — выйдет в следующий раз
        logger.info("Главная заранее не посчиталась", exc_info=True, extra={"task_id": "system"})


@router.get("/api/home")
def home(authenticated: bool = Depends(verify_token)):
    """Главная: подборки по настроению, находки и несколько альбомов.

    Всё считается из того, что уже есть на диске. Единственный выход наружу —
    список похожих артистов, и он кэшируется навсегда: соседство артистов
    меняется годами, а не днями.
    """
    return _home_payload(prefetch=True)


def _home_payload(prefetch: bool) -> dict:
    rows = library.library_index()
    features = db.db_query("SELECT path, tempo, energy, brightness FROM audio_features")
    picks = weekly.current()
    # Подборка — сплошь треки со стороны: первые качаются заранее, чтобы
    # «Слушать» было с чего начать (плеер не скачанное пропускает).
    if prefetch:
        weekly.prefetch(picks["tracks"])

    by_path = {row["path"]: row for row in rows}

    def as_tracks(paths: list[str]) -> list[dict]:
        out = []
        for path in paths:
            row = by_path.get(path)
            if row:
                out.append(
                    {k: row.get(k) for k in ("path", "artist", "title", "album", "duration")}
                )
        return out

    albums: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        who = (row.get("albumartist") or row.get("artist") or "").strip()
        name = (row.get("album") or "").strip()
        if who and name:
            albums.setdefault((who, name), []).append(row)
    big = sorted((k for k, v in albums.items() if len(v) > 1), key=lambda k: -len(albums[k]))[:12]

    return {
        "moods": _mood_shelves(features),
        "discover": shelves.discover(rows, seed=shelves.shelf_seed()),
        # Новые релизы артистов фонотеки — из файла ночного прохода, без сети.
        "releases": releases.shelf(),
        # Подборка недели — из файла ночного прохода (adder/weekly.py).
        "weekly": picks,
        # Недавно слушали — из журнала прослушиваний, только то, что ещё на диске.
        "heard": as_tracks(stats.recently_heard(by_path)),
        # Одинаковые песни фонотеки, ждущие решения (adder/duplicates.py).
        "duplicates": duplicates.open_count(rows),
        # «Клипы» — очередь на починку (adder/repair.py).
        "repairs": repair.counts(),
        "ear": ear.waiting(),
        # Заглушённые треки с чистой копией (adder/uncensored.py, ревью 20.12, п. 1).
        "uncensored": uncensored.counts(),
        "albums": [
            {
                "artist": who,
                "album": name,
                "count": len(albums[(who, name)]),
                "cover": albums[(who, name)][0]["path"],
            }
            for who, name in big
        ],
    }


@router.get("/api/discover-external")
def discover_external(limit: int = 12, authenticated: bool = Depends(verify_token)):
    """Находки извне: треки похожих артистов, которых в фонотеке нет.

    Ничего не скачивает и ничего не ставит в очередь — только называет. Дальше
    человек открывает поиск и выбирает версию сам, как и в /api/search.

    Набор на каждый запрос новый: главная спрашивает при каждом заходе, и
    каждый раз должно быть что-то другое.

    Пустой список — нормальный ответ: Deezer мог не отозваться, а находки
    к очереди пристроены сбоку. Отдавать 502 значило бы объявить сбоем то, что
    им не является.
    """
    seed = secrets.randbits(32)
    return {"tracks": shelves.external(library.library_index(), want=limit, seed=seed)}


def _picture_response(art: tuple[bytes, str], size: int, cache: str) -> Response:
    if size > 0:
        art = thumbs.shrink(art, thumbs.nearest(size))
    return Response(content=art[0], media_type=art[1], headers={"Cache-Control": cache})


@router.get("/api/web-cover")
def web_cover(url: str, size: int = 0, authenticated: bool = Depends(verify_token)):
    """Обложка находки из Deezer — через службу, с её диска.

    Адрес приходит из /api/discover-external; чужие адреса (не CDN Deezer)
    не качаются вовсе — см. webcovers.allowed.
    """
    art = webcovers.fetch(url)
    if art is None:
        raise HTTPException(status_code=404, detail="Картинки нет")
    # Картинка по адресу не меняется: адрес Deezer содержит её хеш.
    return _picture_response(art, size, "private, max-age=604800")


@router.get("/api/artist-photo")
def artist_photo(name: str, size: int = 0, authenticated: bool = Depends(verify_token)):
    """Шапка артиста: своя, если поставлена, иначе фото из Deezer.

    204 — ни того, ни другого: тогда страница берёт обложку трека, как раньше.
    Не 404: «фото нет» — обычный ответ, а 404 браузер пишет в консоль ошибкой
    на каждый показ списка артистов (аудит 19.11, п. 19).
    no-cache: свою шапку меняют, и браузер не должен показывать прежнюю.
    """
    art = artist_photos.read(name)
    if art is None:
        url = similar.artist_picture(name, runtime.PROJECT / "similar-cache")
        art = webcovers.fetch(url) if url else None
    if art is None:
        return Response(status_code=204, headers={"Cache-Control": "private, no-cache"})
    return _picture_response(art, size, "private, no-cache")


@router.get("/api/artist-photo/info")
def artist_photo_info(name: str, authenticated: bool = Depends(verify_token)):
    """Своя ли шапка — чтобы «⋯» знал, предлагать ли вернуть фото из Deezer."""
    return {"name": name, "own": artist_photos.read(name) is not None}


@router.post("/api/artist-photo")
def upload_artist_photo(
    name: str,
    image: UploadFile = File(...),
    authenticated: bool = Depends(verify_token),
):
    """Своя шапка артиста вместо фото из Deezer."""
    # Не больше лимита плюс байт: store() сам скажет «слишком большая».
    data = image.file.read(config.MAX_COVER_BYTES + 1)
    media = artist_photos.store(name, data)
    return {"name": name, "media_type": media, "bytes": len(data)}


@router.delete("/api/artist-photo")
def delete_artist_photo(name: str, authenticated: bool = Depends(verify_token)):
    """Убрать свою шапку — снова будет фото из Deezer."""
    artist_photos.delete(name)
    return {"name": name, "own": False}
