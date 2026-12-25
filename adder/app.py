"""local-Spotify: служба целиком — запуск, слои и маршруты.

Сами маршруты — в модулях ``api_*``: здесь их подключение, то, что должно
работать, пока служба жива (lifespan, уборка), настройки, «продолжить на
другом устройстве», /health и страница. Работу делают модули без ``api_``:
фонотека — :mod:`adder.library`, загрузка — :mod:`adder.ingest`, очередь —
:mod:`adder.queue`.
"""

import logging
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Security,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from . import (
    api_home,
    api_import,
    api_library,
    api_playlists,
    api_quality,
    api_shuffle,
    api_stats,
    clean,
    config,
    covers,
    db,
    deck,
    discography,
    djorder,
    handoff,
    http_layers,
    ingest,
    journal,
    leveling,
    library,
    listenbrainz,
    lyrics,
    notify,
    outside,
    playlists,
    repair,
    runtime,
    shelves,
    sonic,
    soundcheck,
    taste,
    thumbs,
)
from . import queue as task_queue
from .api_common import _token_matches, security, verify_token

logger = logging.getLogger(__name__)


class _QuietHealth(logging.Filter):
    """Убирает из журнала удачные опросы /health.

    Сторож опрашивает службу каждые 10 секунд: 360 одинаковых строк в час
    топили в журнале всё остальное. Неудачный ответ (не 2xx) остаётся —
    по нему и видно, что служба болела.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            path, status = str(args[2]), args[4]
            if (
                path.split("?", 1)[0] == "/health"
                and isinstance(status, int)
                and 200 <= status < 300
            ):
                return False
        return True


# uvicorn настраивает свои журналы до импорта приложения и фильтры логгера не
# сбрасывает: повешенный здесь фильтр живёт весь срок службы.
logging.getLogger("uvicorn.access").addFilter(_QuietHealth())


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize runtime state and gracefully stop workers."""
    runtime.PROJECT.mkdir(parents=True, exist_ok=True)
    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    db.db_init()
    # Журнал всех действий: сообщения службы — туда же, что и запросы и нажатия.
    journal.install()
    journal.record("log", "service", level="INFO", detail="Служба запускается")

    # Start background workers.
    # Each worker consumes tasks from the shared queue and processes them.
    runtime.shutdown_event.clear()
    runtime.active_workers.clear()

    ingest.log_missing_dependencies()

    # Огрызки копий и отложенные «.replaced» от процесса, убитого посреди записи
    # в фонотеку. Сбой уборки службу не останавливает.
    try:
        ingest.recover_library_leftovers()
    except Exception:
        logger.exception("Уборка остатков записи в фонотеке не вышла")

    # Recover tasks left unfinished by a previous process.
    task_queue.recover_queued_tasks()

    # Remove stale temporary files from previous runs and trim the play
    # journal (again once a day, see _auto_requeue_loop).
    _housekeeping()
    outside.cleanup_now_and_then()

    # Тексты ищутся заранее, для всей фонотеки: иначе у трека, который ещё не
    # включали, текста нет, а промах не перепроверяется. См. lyrics.backfill.
    lyrics.start_backfill()

    listenbrainz.start()

    # «Артист целиком»: то, что ждало поиска на YouTube до перезапуска.
    discography.start(api_import._queue_artist_track)

    # Кривые подъёма тихих мест — для новых и заменённых треков, в фоне.
    if not runtime.under_test():
        leveling.start()

    # «Клипы» — очередь на починку: версии ищутся и сравниваются в фоне.
    repair.start()

    # Каждый новый файл меряется; плохому ищется та же запись получше.
    soundcheck.start()

    # Прогреть главную: первое открытие после перезапуска ждало сборки индекса
    # фонотеки и полок (~6 с на ThinkPad). В фоне — запуск службы не ждёт.
    # В тестах — нет: фоновый поток спорил бы с их подменами фонотеки.
    if not runtime.under_test():
        threading.Thread(target=api_home._keep_home_ready, name="warm-home", daemon=True).start()

    # Задачи, упавшие из-за ограничения YouTube, через час пробуют снова сами.
    threading.Thread(target=_auto_requeue_loop, name="auto-requeue", daemon=True).start()

    for i in range(config.MAX_WORKERS):
        worker_thread = threading.Thread(
            target=task_queue.worker,
            name=f"music-adder-worker-{i + 1}",
            daemon=True,
        )
        runtime.active_workers.append(worker_thread)
        worker_thread.start()

    logger.info(
        f"Started {len(runtime.active_workers)} worker(s)",
        extra={"task_id": "system"},
    )

    yield

    # Uvicorn handles SIGTERM and enters the lifespan shutdown phase.
    # Stop workers without blocking indefinitely.
    runtime.shutdown_event.set()

    if runtime.active_workers:
        deadline = time.monotonic() + config.SHUTDOWN_TIMEOUT
        for worker_thread in runtime.active_workers:
            remaining = max(0, deadline - time.monotonic())
            worker_thread.join(timeout=remaining)

        runtime.active_workers.clear()

    # Whatever the last seconds gathered is shown rather than lost.
    notify.flush_now()
    journal.record("log", "service", level="INFO", detail="Служба остановлена")
    journal.flush()

    # Cleanup temporary files after workers have stopped.
    if runtime.TMP_DIR.exists():
        for f in runtime.TMP_DIR.glob("*"):
            if f.is_dir():
                # tmp/import: загрузки, ждущие очереди, должны пережить перезапуск.
                continue
            try:
                f.unlink()
                logger.info(
                    f"Cleaned up temp file: {f.name}",
                    extra={"task_id": "system"},
                )
            except OSError as e:
                logger.warning(
                    f"Could not remove temp file during shutdown {f.name}: {e}",
                    extra={"task_id": "system"},
                )


# Без /docs, /redoc и /openapi.json: служба слушает всю домашнюю сеть, и карта
# всего API без ключа там ни к чему.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 без присланного значения. Стандартный ответ повторяет его, а NaN
    (его отклоняет allow_inf_nan=False) в JSON не записать — вместо 422
    выходил 500."""
    errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


app.add_middleware(http_layers.UploadSizeLimit)


app.add_middleware(http_layers.SecurityHeaders)


app.add_middleware(http_layers.StaticCaching)


app.add_middleware(http_layers.TextCompression)


app.add_middleware(http_layers.OnlyAllowedNets)
# Последним — значит снаружи всех: видит каждый запрос, даже отказанный раньше.
app.add_middleware(journal.RequestJournal)


app.mount(
    "/static",
    http_layers.PublicStaticFiles(directory=str(runtime.PROJECT.parent / "web")),
    name="static",
)


# Уборка временных файлов и журнала прослушиваний: при запуске и раз в сутки.
# Служба живёт неделями, и уборка только при запуске копила их всё это время.
HOUSEKEEPING_SECONDS = 24 * 3600


def _housekeeping() -> None:
    ingest.cleanup_old_temp_files()
    try:
        trashed = library.prune_trash()
        if trashed:
            logger.info(
                "Removed %d file(s) older than %d days from the trash",
                trashed,
                library.TRASH_KEEP_DAYS,
                extra={"task_id": "system"},
            )
    except Exception as exc:
        logger.warning("Could not prune the trash: %s", exc, extra={"task_id": "system"})
    try:
        removed = db.prune_play_history(config.PLAY_HISTORY_DAYS)
        if removed:
            logger.info("Pruned %d play journal entries", removed, extra={"task_id": "system"})
    except Exception as exc:
        logger.warning("Could not prune the play journal: %s", exc, extra={"task_id": "system"})
    # Чужие треки чистились только при перемешивании и запуске: без умного
    # неделями 300 МБ лежали до перезапуска (рецензия 24.11.2026).
    try:
        outside.cleanup_now_and_then()
    except Exception as exc:
        logger.warning("Could not clean outside tracks: %s", exc, extra={"task_id": "system"})
    try:
        removed = thumbs.prune()
        if removed:
            logger.info(
                "Removed %d unused cover thumbnail(s)", removed, extra={"task_id": "system"}
            )
    except Exception as exc:
        logger.warning("Could not prune thumbnails: %s", exc, extra={"task_id": "system"})


def _auto_requeue_loop() -> None:
    # По часам, а не monotonic: тот на Linux стоит, пока ноутбук спит, и
    # «раз в сутки» растягивалось на несколько дней.
    last_housekeeping = time.time()  # lifespan has just done it
    while not runtime.shutdown_event.wait(api_import.AUTO_REQUEUE_CHECK_SECONDS):
        try:
            api_import.requeue_failed(auto=True)
        except Exception:
            logger.exception("Automatic requeue failed", extra={"task_id": "system"})
        # Не посреди добавления: загрузка, долго ждавшая очереди, копируется в
        # tmp со старым mtime (copy2) и выглядела бы просроченной, пока её тегают.
        if abs(time.time() - last_housekeeping) < HOUSEKEEPING_SECONDS or runtime.PROCESSING_URLS:
            continue
        last_housekeeping = time.time()
        try:
            _housekeeping()
        except Exception:
            logger.exception("Daily housekeeping failed", extra={"task_id": "system"})


class SettingsRequest(BaseModel):
    # Оба поля необязательны: меню меняет одно, второе не трогается.
    outside_mix: Literal["off", "few", "on"] | None = None
    smart_engine: Literal["sonic", "classic"] | None = None
    # Ночная выгрузка полок в подборки «★ …» (adder/shelves.py).
    shelf_playlists: bool | None = None
    # Похожее из фонотеки в обычном перемешивании подборки (adder/deck.py).
    library_mix: bool | None = None
    # Новое и давно не звучавшее — раньше в круге (adder/taste.py).
    fresh_boost: bool | None = None
    # Порядок «как диджей» в колоде (adder/djorder.py).
    dj_order: bool | None = None
    # Готовое на экране «Без цензуры» — без кнопки (adder/clean.py).
    clean_by_itself: bool | None = None


@app.get("/api/settings")
def get_settings(authenticated: bool = Depends(verify_token)):
    """Настройки, общие для всех устройств (хранятся на сервере)."""
    return {
        "outside_mix": outside.mix_level(),
        "smart_engine": sonic.engine_level(),
        "shelf_playlists": shelves.export_enabled(),
        "library_mix": deck.mix_enabled(),
        "fresh_boost": taste.fresh_enabled(),
        "dj_order": djorder.enabled(),
        "clean_by_itself": clean.by_itself(),
    }


@app.put("/api/settings")
def put_settings(req: SettingsRequest, authenticated: bool = Depends(verify_token)):
    if req.outside_mix is not None:
        outside.set_mix_level(req.outside_mix)
    if req.smart_engine is not None:
        sonic.set_engine_level(req.smart_engine)
    if req.library_mix is not None:
        deck.set_mix_enabled(req.library_mix)
    if req.fresh_boost is not None:
        taste.set_fresh_enabled(req.fresh_boost)
    if req.dj_order is not None:
        djorder.set_enabled(req.dj_order)
    if req.clean_by_itself is not None:
        clean.set_by_itself(req.clean_by_itself)
        clean.replace_by_itself()
    if req.shelf_playlists is not None:
        shelves.set_export_enabled(req.shelf_playlists)
        if not req.shelf_playlists:
            _drop_shelf_playlists()
    return get_settings(authenticated)


def _drop_shelf_playlists() -> list[str]:
    """Выключили «★»-подборки — убрать и уже лежащие (в trash/, как обычное удаление)."""
    gone = []
    for item in playlists.listing():
        name = item["name"]
        if not name.startswith(shelves.PREFIX):
            continue
        try:
            playlists.delete(name)
        except HTTPException:
            continue  # уже убрали с другого устройства
        covers.delete(name)
        gone.append(name)
    return gone


# ---------------------------------------------------------------------------
# «Продолжить на другом устройстве» (adder/handoff.py)

HANDOFF_QUEUE_MAX = 20000


class HandoffTrack(BaseModel):
    path: str = Field(max_length=4096)
    artist: str = Field(default="", max_length=1000)
    title: str = Field(default="", max_length=1000)
    duration: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)


class HandoffReport(BaseModel):
    device: str = Field(min_length=8, max_length=64)
    label: str = Field(default="", max_length=40)
    track: HandoffTrack | None = None
    index: int = Field(default=0, ge=0, le=HANDOFF_QUEUE_MAX)
    at: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False)
    playing: bool = False
    claim: bool = False
    stamp: int = Field(default=0, ge=0)
    # Очередь целиком, как её хранит плеер (saveQueue в player.js), — только
    # когда она поменялась.
    queue: dict[str, Any] | None = None


class HandoffTake(BaseModel):
    device: str = Field(min_length=8, max_length=64)
    label: str = Field(default="", max_length=40)


@app.put("/api/now")
def report_now(req: HandoffReport, authenticated: bool = Depends(verify_token)):
    """Что играет на этом устройстве. Ответ ``yield`` — слушают уже на другом."""
    if req.queue is not None:
        tracks = req.queue.get("queue")
        if not isinstance(tracks, list) or not tracks or len(tracks) > HANDOFF_QUEUE_MAX:
            raise HTTPException(status_code=422, detail="Очередь пустая или слишком длинная")
    return handoff.report(
        req.device,
        req.label,
        req.track.model_dump() if req.track else None,
        req.index,
        req.at,
        req.playing,
        req.claim,
        req.stamp,
        req.queue,
    )


@app.get("/api/now")
def get_now(authenticated: bool = Depends(verify_token)):
    """Последнее, что играло (на любом устройстве), — для плашки «Продолжить»."""
    return {"now": handoff.current()}


@app.get("/api/now/queue")
def get_now_queue(stamp: int, authenticated: bool = Depends(verify_token)):
    saved = handoff.saved_queue(stamp)
    if saved is None:
        raise HTTPException(status_code=404, detail="Очередь уже другая")
    return saved


@app.post("/api/now/take")
def take_now(req: HandoffTake, authenticated: bool = Depends(verify_token)):
    """Нажали «Продолжить» здесь: другое устройство встанет на паузу."""
    handoff.take(req.device, req.label)
    return {"ok": True}


@app.get("/health")
def health(credentials: HTTPAuthorizationCredentials = Security(security)):
    """Health endpoint (Problem #21).

    Без ключа — только «жив ли»: служба слушает всю домашнюю сеть, а полный
    ответ выдаёт путь к фонотеке (с именем пользователя) и что сейчас качается.
    Подробности — с тем же ключом, что и остальное API.
    """
    try:
        # Check database connectivity
        db.db_exec("SELECT 1")
        db_status = "ok"
    except Exception as e:
        db_status = f"error: {str(e)[:100]}"

    # Check library path
    library_status = "ok" if config.LIBRARY.exists() else f"not found: {config.LIBRARY}"

    # Queue stats
    queue_size = runtime.TASK_QUEUE.qsize()

    # Without ffmpeg nothing can be downloaded, so the service is not healthy.
    # A missing JS runtime degrades YouTube downloads but does not stop them.
    dependencies = ingest.check_dependencies()
    healthy = db_status == "ok" and library_status == "ok" and dependencies["ffmpeg"] == "ok"
    if not _token_matches(credentials):
        short = {"status": "healthy" if healthy else "unhealthy"}
        if healthy:
            return short
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=short)
    tracks, albums = library.library_counts() if library_status == "ok" else (0, 0)

    payload = {
        "status": "healthy" if healthy else "unhealthy",
        "database": db_status,
        "library": library_status,
        "library_path": str(config.LIBRARY),
        **dependencies,
        "listenbrainz": listenbrainz.status(),
        "workers": config.MAX_WORKERS,
        "queue_size": queue_size,
        "max_queue_size": config.MAX_QUEUE_SIZE,
        "tracks": tracks,
        "albums": albums,
        "playlists": len(playlists.listing()) if library_status == "ok" else 0,
        # Что в работе прямо сейчас, а не только что ждёт своей очереди:
        # queue_size выше — это длина очереди, и пока качается единственный трек,
        # она равна нулю. Панель показывает этот список в рельсе, поэтому он
        # приходит вместе с остальным здоровьем, а не отдельным опросом каждые
        # три секунды.
        #
        # Ошибки попадают сюда за последний час: старая ошибка остаётся в
        # таблице навсегда, и без срока она висела бы в рельсе вечно.
        "active_tasks": (
            db.db_query(
                "SELECT artist, title, url, status FROM tasks "
                "WHERE status IN ('queued', 'downloading', 'tagging') "
                "   OR (status = 'error' "
                "       AND updated_at > datetime('now', 'localtime', '-1 hour')) "
                "   OR (status = 'done' "
                "       AND updated_at > datetime('now', 'localtime', '-2 minutes')) "
                "ORDER BY id DESC LIMIT 10"
            )
            if db_status == "ok"
            else []
        ),
        "plays_logged": db.plays_logged() if db_status == "ok" else 0,
    }

    if not healthy:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload,
        )

    return payload


@app.get("/sw.js")
def service_worker():
    """The offline worker (web/sw.js) — from the root, not /static/: a service
    worker only controls pages under its own path, and the player is at "/".
    no-cache so a new version is picked up on the next visit."""
    return FileResponse(
        runtime.PROJECT.parent / "web" / "sw.js",
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/", response_class=HTMLResponse)
def index():
    """Страница вместе с версиями файлов, которые она подключает.

    Без этого браузер держит style.css в кэше и не спрашивает сервер, свежий
    ли он. Выходит худшее из двух: новый app.js рисует то, чего старый css не
    умеет разложить, — обложки без размеров разворачиваются во весь экран, и
    выглядит это как сломанная вёрстка, а не как устаревший кэш.

    К каждой ссылке дописывается отпечаток самого файла. Файл не менялся —
    адрес тот же, и браузер честно берёт своё из кэша; изменился — адрес
    другой, и старому кэшу нечего подставить.
    """
    web = runtime.PROJECT.parent / "web"
    html = (web / "index.html").read_text(encoding="utf-8")
    for name in (
        "style.css",
        "journal.js",
        "app.js",
        "player.js",
        "eq.js",
        "mix.js",
        "offline.js",
        "look.js",
        "views.js",
        "clean.js",
        "repair.js",
        "handoff.js",
        "fonts/fonts.css",
    ):
        path = web / name
        if not path.is_file():
            continue
        html = html.replace(f"/static/{name}", f"/static/{name}?v={http_layers.static_stamp(path)}")
    return HTMLResponse(
        html, headers={"Content-Security-Policy": http_layers.CONTENT_SECURITY_POLICY}
    )


app.include_router(api_import.router)
app.include_router(api_library.router)
app.include_router(api_quality.router)
app.include_router(api_playlists.router)
app.include_router(api_shuffle.router)
app.include_router(api_home.router)
app.include_router(api_stats.router)
