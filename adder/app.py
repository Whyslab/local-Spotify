"""local-Spotify: HTTP surface. Everything else lives in its own module.

This file is deliberately thin: it wires FastAPI to the pieces and does no work
of its own. The library lives in :mod:`adder.library`, the processing pipeline
in :mod:`adder.ingest`, the queue and its retry policy in :mod:`adder.queue`.
"""

import datetime
import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import zlib
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import (
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Security,
    UploadFile,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from . import (
    artist_graph,
    artist_photos,
    config,
    covers,
    db,
    deck,
    discography,
    djorder,
    duplicates,
    ear,
    handoff,
    ingest,
    journal,
    leveling,
    library,
    library_health,
    listenbrainz,
    lyrics,
    moods,
    notify,
    opusgain,
    outside,
    playlist_import,
    playlist_similar,
    playlists,
    radio,
    releases,
    repair,
    runtime,
    shelves,
    shuffle,
    signing,
    similar,
    sonic,
    soundcheck,
    sources,
    stats,
    taste,
    thumbs,
    transitions,
    uncensored,
    webcovers,
    weekly,
)
from . import queue as task_queue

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

security = HTTPBearer(auto_error=False)


def verify_token(credentials: HTTPAuthorizationCredentials = Security(security)) -> bool:
    """Verify API token (Problem #19).

    config.py refuses to start the app at all if API_TOKEN is unset, so
    there is no "no token configured" case to allow through here.
    secrets.compare_digest avoids leaking the token via a timing side
    channel on the comparison.
    """
    if not _token_matches(credentials):
        raise HTTPException(status_code=401, detail="Invalid or missing API token")
    return True


def _token_matches(credentials: HTTPAuthorizationCredentials | None) -> bool:
    # Байты, а не строки: compare_digest на строке с не-ASCII символом бросает
    # TypeError, и кривой заголовок давал 500 вместо 401.
    return credentials is not None and secrets.compare_digest(
        credentials.credentials.encode(), config.API_TOKEN.encode()
    )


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
    discography.start(_queue_artist_track)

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
        threading.Thread(target=_keep_home_ready, name="warm-home", daemon=True).start()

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


# Limits on a request body, checked before it is read. Starlette writes a
# whole multipart part to /tmp (RAM on this machine) before the handler sees
# it, so the per-file check in the handler comes too late to protect memory.
COVER_BODY_LIMIT = 12 * 1024 * 1024
BODY_LIMITS = {
    "/api/import": 600 * 1024 * 1024,  # several files at once
    "/api/replace-file": 210 * 1024 * 1024,
    "/api/artist-photo": COVER_BODY_LIMIT,  # a photo straight from a phone
}
# Every other body: JSON. FastAPI reads and parses it before verify_token runs,
# so without a cap anyone on the network could make the service hold and parse
# hundreds of megabytes without a token. The largest real one — a playlist's
# whole order — is ~150 KB.
DEFAULT_BODY_LIMIT = 2 * 1024 * 1024
BODY_METHODS = ("POST", "PUT", "PATCH", "DELETE")


def upload_limit(method: str, path: str) -> int | None:
    """The limit of an upload (a file in the body), or None for any other body."""
    if method != "POST":
        return None
    if path in BODY_LIMITS:
        return BODY_LIMITS[path]
    if path.startswith("/api/playlists/") and path.endswith("/cover"):
        return COVER_BODY_LIMIT
    return None


def _bearer(headers: dict[bytes, bytes]) -> HTTPAuthorizationCredentials | None:
    """The bearer token from raw ASGI headers, parsed as HTTPBearer does."""
    value = headers.get(b"authorization", b"").decode("latin-1")
    scheme, credentials = get_authorization_scheme_param(value)
    if scheme.lower() != "bearer" or not credentials:
        return None
    return HTTPAuthorizationCredentials(scheme=scheme, credentials=credentials)


class _BodyTooLarge(HTTPException):
    """HTTPException: FastAPI turns any other error while reading a body into
    400, and this one must stay 413."""

    def __init__(self):
        super().__init__(status_code=413, detail="Upload is too large")


class UploadSizeLimit:
    """Plain ASGI, not @app.middleware: that one wraps every response, the
    audio streams included, and only the request matters here."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in BODY_METHODS:
            return await self.inner(scope, receive, send)
        limit = upload_limit(scope["method"], scope["path"])
        headers = dict(scope["headers"])
        length = headers.get(b"content-length", b"")
        if limit is not None and not _token_matches(_bearer(headers)):
            # FastAPI reads and spools the whole form before verify_token
            # runs: without this, anyone on the network could make it take in
            # 600 MB before answering 401. Every upload route needs the token
            # (test_every_route_but_the_public_few_needs_the_token).
            answer = JSONResponse({"detail": "Invalid or missing API token"}, status_code=401)
            return await answer(scope, receive, send)
        if limit is not None and not length.isdigit():
            # Uploads say their size up front: refused before a byte is read.
            answer = JSONResponse({"detail": "Content-Length is required"}, status_code=411)
            return await answer(scope, receive, send)
        limit = limit if limit is not None else DEFAULT_BODY_LIMIT
        too_large = JSONResponse({"detail": "Upload is too large"}, status_code=413)
        if length.isdigit() and int(length) > limit:
            return await too_large(scope, receive, send)

        # A body sent in chunks has no Content-Length: counted as it comes.
        seen = 0

        async def counted():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    raise _BodyTooLarge
            return message

        try:
            await self.inner(scope, counted, send)
        except _BodyTooLarge:
            await too_large(scope, receive, send)


app.add_middleware(UploadSizeLimit)


class SecurityHeaders:
    """nosniff on every answer, the Content-Security-Policy on every HTML one.

    The policy used to be set by the "/" route alone, and /static/index.html -
    the same app, working fully at that address - went out without it. Plain
    ASGI for the same reason as UploadSizeLimit: only the start message is
    touched, the audio streams pass through as they are.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                if headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
                    # A link out of the page (Deezer, YouTube) must not carry
                    # the address of this service on the LAN with it.
                    headers.setdefault("Referrer-Policy", "no-referrer")
            await send(message)

        await self.inner(scope, receive, with_headers)


app.add_middleware(SecurityHeaders)

WEB_DIR = runtime.PROJECT.parent / "web"
_STAMPS: dict[Path, tuple[tuple[int, int], str]] = {}
_STAMPS_LOCK = threading.Lock()


def static_stamp(path: Path) -> str:
    """Отпечаток файла из web/ для ?v=: начало sha1 содержимого.

    Считается заново, только когда у файла сменились mtime или размер: раньше
    каждый GET / читал и хешировал все семь файлов.
    """
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    with _STAMPS_LOCK:
        known = _STAMPS.get(path)
    if known and known[0] == key:
        return known[1]
    stamp = hashlib.sha1(path.read_bytes()).hexdigest()[:10]
    with _STAMPS_LOCK:
        _STAMPS[path] = (key, stamp)
    return stamp


IMMUTABLE = "public, max-age=31536000, immutable"


class StaticCaching:
    """Год в кэше браузера — только адресу с верным отпечатком.

    /static/app.js?v=<отпечаток> никогда не меняет содержимого: браузер берёт
    его из кэша, не спрашивая. Без отпечатка (шрифты из fonts.css, sw.js) или
    с чужим (страница открыта до обновления) — no-cache: браузер переспросит
    и по ETag получит 304, но устаревший файл на год не закрепится.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/static/"):
            return await self.inner(scope, receive, send)
        version = ""
        for pair in scope.get("query_string", b"").decode("latin-1").split("&"):
            if pair.startswith("v="):
                version = pair[2:]

        async def with_cache(message):
            if message["type"] == "http.response.start" and message["status"] == 200:
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-cache"
                if version:
                    with suppress(OSError, ValueError):
                        root = WEB_DIR.resolve()
                        path = (root / scope["path"].removeprefix("/static/")).resolve()
                        path.relative_to(root)  # только файл из web/, без «..»
                        if path.is_file() and static_stamp(path) == version:
                            headers["Cache-Control"] = IMMUTABLE
            await send(message)

        await self.inner(scope, receive, with_cache)


app.add_middleware(StaticCaching)

# Аудио и так сжато, и ответ на Range должен быть байтами самого файла.
# Пачка обложек — это JPEG: сжимать его второй раз — только тратить процессор.
UNCOMPRESSED = ("/api/stream", "/api/covers")


class TextCompression:
    """gzip для текста: страница, скрипты, стили, JSON.

    Узко, как UploadSizeLimit: GZipMiddleware Starlette и сам не трогает
    аудио, картинки, шрифты и ответы 206, а поток звука сюда не заходит
    вовсе. Сжатому ответу ETag ставится слабым: у двух тел одного адреса
    одинаковый сильный ETag значил бы, что это одни и те же байты.
    """

    def __init__(self, inner):
        self.inner = inner
        self.gzip = GZipMiddleware(inner, compresslevel=6)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(UNCOMPRESSED):
            return await self.inner(scope, receive, send)

        async def weak_etag(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                etag = headers.get("etag")
                if etag and not etag.startswith("W/") and headers.get("content-encoding") == "gzip":
                    headers["ETag"] = "W/" + etag
            await send(message)

        await self.gzip(scope, receive, weak_etag)


app.add_middleware(TextCompression)


class OnlyAllowedNets:
    """403 всем, кто не с этой машины и не из tailnet (config.ALLOWED_NETWORKS).

    Адрес — от uvicorn: за tailscale serve (127.0.0.1) он берёт его из
    X-Forwarded-For, а подделать заголовок можно только с самой машины.
    Список читается на каждый запрос (тесты его подменяют)."""

    def __init__(self, inner):
        self.inner = inner

    @staticmethod
    def allowed(host: str | None, server: object = None) -> bool:
        import ipaddress

        nets = config.ALLOWED_NETWORKS
        if nets is None:
            return True
        if host is None:
            # Без адреса — только unix-сокет (у него и server нет). У TCP адреса
            # нет, если клиент сбросил соединение (RST) раньше, чем uvicorn
            # спросил getpeername, — а запрос при этом доходит: не пускать.
            return server is None
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return any(ip in net for net in nets if net.version == ip.version)

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            if not self.allowed(client[0] if client else None, scope.get("server")):
                answer = PlainTextResponse("Forbidden: only this machine and Tailscale", 403)
                return await answer(scope, receive, send)
        return await self.inner(scope, receive, send)


app.add_middleware(OnlyAllowedNets)
# Последним — значит снаружи всех: видит каждый запрос, даже отказанный раньше.
app.add_middleware(journal.RequestJournal)


class PublicStaticFiles(StaticFiles):
    """StaticFiles that never serves a dotfile or anything inside a dot folder.

    web/ is a working directory too: tools leave .omc/, editors leave .swp, and
    all of it went out over the LAN with a 200.
    """

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        if any(part.startswith(".") for part in Path(path).parts):
            return "", None
        return super().lookup_path(path)


app.mount(
    "/static",
    PublicStaticFiles(directory=str(runtime.PROJECT.parent / "web")),
    name="static",
)


class AddRequest(BaseModel):
    links: list[str]


class DeleteRequest(BaseModel):
    path: str


class PlaylistCreateRequest(BaseModel):
    name: str
    paths: list[str] = []


class PlaylistRenameRequest(BaseModel):
    name: str


class PlaylistTracksRequest(BaseModel):
    """A whole new order in one request.

    Sending the complete list rather than a move instruction is what makes the
    write atomic: the file is replaced in one go, so a reader never sees a
    half-applied reorder. ``revision`` is the hash handed out by the matching
    GET, and it is what stops an edit made on the laptop from silently
    overwriting one just made on the phone.
    """

    paths: list[str]
    revision: str | None = None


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


# A client clock this far ahead is still believed (and pulled back to now).
HEARD_AT_SKEW_SECONDS = 300


@app.post("/api/add")
def add(req: AddRequest, authenticated: bool = Depends(verify_token)):
    """Add YouTube links to queue (Problem #19: API auth)."""
    # Problem #9: Check request limits
    if len(req.links) > config.MAX_LINKS_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=f"Too many links. Maximum {config.MAX_LINKS_PER_REQUEST} per request.",
        )

    # Problem #9: Check queue size limit
    current_queue_size = runtime.TASK_QUEUE.qsize()
    if current_queue_size + len(req.links) > config.MAX_QUEUE_SIZE:
        raise HTTPException(
            status_code=429,
            detail=f"Queue full. Current: {current_queue_size}, Max: {config.MAX_QUEUE_SIZE}",
        )

    # Сначала проверяются все ссылки, потом ставятся в очередь: кривая ссылка
    # в середине списка давала 400, а те, что до неё, уже стояли в очереди.
    links = []
    for link in req.links:
        link = link.strip()
        if not link:
            continue

        # Problem #10: Validate URL
        is_valid, error_msg = ingest.validate_url(link)
        if not is_valid:
            # Из нескольких строк — сказать, какая не годится.
            many = len([line for line in req.links if line.strip()]) > 1
            raise HTTPException(
                status_code=400, detail=f"Строка «{link[:80]}»: {error_msg}" if many else error_msg
            )

        # Normalize all supported YouTube URL forms to one canonical URL
        # before duplicate checks and database insertion.
        try:
            links.append(ingest.canonicalize_youtube_url(link))
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid YouTube URL: {exc}",
            ) from exc

    ids = []
    for link in links:
        # Problem #7: Check for duplicate URLs already in queue/processing
        with runtime.FILE_LOCK:
            if link in runtime.PROCESSING_URLS:
                continue  # Skip duplicate

            # Check if URL already exists in database.
            # Failed tasks can be explicitly retried by re-submitting the URL.
            existing = db.db_query(
                "SELECT id, status, result_path FROM tasks WHERE url = ?",
                (link,),
            )

            if existing:
                task = existing[0]

                if not _can_requeue(task):
                    continue  # Skip active/completed duplicate

                # Reuse the existing failed task instead of inserting a
                # second row, which would violate the UNIQUE(url) index.
                tid = task["id"]
                _reset_task(tid)
            else:
                cur = db.db_exec(
                    "INSERT INTO tasks(url, status) VALUES(?, 'queued')",
                    (link,),
                )
                tid = cur.lastrowid

            runtime.TASK_QUEUE.put((tid, link))
            runtime.PROCESSING_URLS.add(link)
            ids.append(tid)

    return {"added": ids}


@app.get("/api/tasks")
def tasks(authenticated: bool = Depends(verify_token)):
    rows = db.db_query("SELECT * FROM tasks ORDER BY id DESC LIMIT 50")
    for row in rows:
        row["gone"] = row["status"] == "done" and _can_requeue(row)
    # «Заменён» — по исчезнувшим, одной пачкой запросов: по запросу-другому на
    # каждую из 50 строк, да ещё каждый со своим соединением, — на каждый опрос.
    moved = library.replaced_by_many([row["result_path"] for row in rows if row["gone"]])
    for row in rows:
        row["replaced"] = row["gone"] and moved.get(row["result_path"]) is not None
    return rows


@app.get("/api/tasks/{tid}")
def one_task(tid: int, authenticated: bool = Depends(verify_token)):
    """Одна задача — плееру, который ждёт свою замену: в общем списке только
    50 последних, и при большом импорте она из него выпадала."""
    rows = db.db_query("SELECT * FROM tasks WHERE id = ?", (tid,))
    if not rows:
        raise HTTPException(status_code=404, detail="Task not found")
    return _describe_task(rows[0])


def _describe_task(row: dict) -> dict:
    # Готовая задача, чей трек потом удалили: «готово» в «Недавно
    # добавлены» выглядело так, будто трек ещё в фонотеке.
    row["gone"] = row["status"] == "done" and _can_requeue(row)
    row["replaced"] = row["gone"] and library.replaced_by(row["result_path"]) is not None
    return row


# A rate-limited task is tried again by itself this long after it failed, at
# most this many times; past that the pause is not what it is missing.
AUTO_REQUEUE_AFTER_MINUTES = 60
AUTO_REQUEUE_LIMIT = 3
AUTO_REQUEUE_CHECK_SECONDS = 600


def requeue_failed(auto: bool = False) -> list[int]:
    """Queue failed tasks again. Returns the ids that were queued.

    By hand (auto=False): every failed task that can be retried. Automatically:
    only rate-limited ones, an hour after they failed, at most three times.

    Two kinds are left out on purpose. A failed upload can be retried only while
    its file is still in the import folder. A failed replacement is not retried
    here: _queue_source would reset it into a plain add, and the "replace that
    track" half of the request would be silently lost.
    """
    sql = "SELECT id, url, auto_requeues FROM tasks WHERE status = 'error' AND replace_of IS NULL"
    params: tuple = ()
    if auto:
        sql += (
            " AND error_type = 'rate_limited' AND COALESCE(auto_requeues, 0) < ?"
            " AND updated_at <= datetime('now', 'localtime', ?)"
        )
        params = (AUTO_REQUEUE_LIMIT, f"-{AUTO_REQUEUE_AFTER_MINUTES} minutes")
    queued = []
    for row in db.db_query(sql + " ORDER BY id", params):
        url = row["url"]
        if url.startswith("file:") and ingest.stashed_upload(url) is None:
            continue
        tid = _queue_source(url, retry=True)
        if tid is None:
            continue
        count = (row["auto_requeues"] or 0) + 1 if auto else 0
        db.task_update(tid, auto_requeues=count)
        queued.append(tid)
    if queued:
        logger.info(
            "Requeued %d failed task(s)%s",
            len(queued),
            " after a rate limit" if auto else "",
            extra={"task_id": "system"},
        )
    return queued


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
    while not runtime.shutdown_event.wait(AUTO_REQUEUE_CHECK_SECONDS):
        try:
            requeue_failed(auto=True)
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


@app.post("/api/tasks/retry-failed")
def retry_failed(authenticated: bool = Depends(verify_token)):
    """Queue every failed task again, as re-submitting each link would."""
    return {"requeued": requeue_failed()}


@app.get("/api/library")
def list_library(
    q: str = "",
    limit: int = 200,
    sort: str = "new",
    authenticated: bool = Depends(verify_token),
):
    """List library tracks, optionally filtered by a substring of artist/title/album.

    ``sort=new`` ставит наверх недавно добавленное. Так список отвечает на
    вопрос, с которым его чаще всего и открывают: что приехало и куда это
    разложить. ``sort=name`` возвращает прежний порядок — по пути на диске,
    то есть по артисту.
    """
    needle = library.fold(q.strip())
    rows = library.library_index()
    if sort == "new":
        rows = sorted(rows, key=lambda r: r.get("added") or 0, reverse=True)
    out = []
    for row in rows:
        if needle and needle not in row["haystack"]:
            continue
        # albumartist нужен для группировки по альбомам: у трека с фитом
        # artist — это "A • B", а альбом всё равно принадлежит одному.
        out.append(
            {
                k: row[k]
                for k in (
                    "path",
                    "artist",
                    "albumartist",
                    "title",
                    "album",
                    "track",
                    "duration",
                    "added",
                    "source",
                    "size",
                    "stamp",
                )
            }
        )
        if len(out) >= limit:
            break
    return out


@app.get("/api/track")
def track_details(path: str, authenticated: bool = Depends(verify_token)):
    """Everything known about one track, for the panel beside the list.

    Tags come from the library index, the three measured numbers from the
    analysis table. A track that has not been measured yet simply has none of
    them -- the panel leaves that half blank rather than showing a zero, which
    would read as "this track has no tempo" instead of "nobody has looked".
    """
    if outside.is_outside(path):
        key = outside.track_key(path)
        meta = outside.read_meta(key) if key else None
        if meta is None:
            raise HTTPException(status_code=404, detail="Track not found")
        # Трек со стороны никто не измерял: чисел нет, и панель это покажет.
        return {
            "path": path,
            "artist": meta.get("artist") or "",
            "title": meta.get("title") or "",
            "album": meta.get("album") or "",
            "duration": meta.get("duration"),
            "external": True,
            "features": None,
        }
    # library_track answers with an absolute path and, more to the point,
    # refuses anything that escapes the library. The index is keyed on the
    # relative form, so take it back from the resolved file rather than
    # trusting the string that arrived.
    absolute = library.library_track(path)
    relative = str(absolute.relative_to(config.LIBRARY.resolve()))
    row = library.row_for(relative)
    if row is None:
        raise HTTPException(status_code=404, detail="Track not found")
    measured = db.db_query(
        "SELECT tempo, energy, brightness, music_key, mode FROM audio_features WHERE path = ?",
        (relative,),
    )
    # haystack is the lowercased blob the library search matches against. It is
    # an implementation detail of that search and three times the size of
    # everything else here.
    return {
        **{key: value for key, value in row.items() if key != "haystack"},
        "features": measured[0] if measured else None,
    }


@app.get("/api/library/health")
def library_health_report(authenticated: bool = Depends(verify_token)):
    """Counts and examples of library problems, and the state of a running fix."""
    return library_health.report()


class LibraryFix(BaseModel):
    what: str


@app.post("/api/library/health/fix")
def library_health_fix(req: LibraryFix, authenticated: bool = Depends(verify_token)):
    """Start the automatic fix for one problem: "covers" or "loudness"."""
    try:
        return library_health.start_fix(req.what)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class DuplicateChoice(BaseModel):
    task: int
    keep: str


@app.get("/api/duplicates")
def list_duplicates(authenticated: bool = Depends(verify_token)):
    """Tracks stored with a "looks like one you have" warning, each beside its twin."""
    return duplicates.pairs()


@app.post("/api/duplicates/resolve")
def resolve_duplicate(req: DuplicateChoice, authenticated: bool = Depends(verify_token)):
    """Keep one copy (the other goes to the trash, playlists follow) or both."""
    try:
        return duplicates.resolve(req.task, req.keep)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        # A playlist still points at the copy to be removed: refused, both kept.
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/duplicates/library")
def library_duplicates(authenticated: bool = Depends(verify_token)):
    """Одинаковые песни, уже лежащие в фонотеке: группами, с тем, по чему выбирать."""
    return duplicates.library_groups()


class LibraryDuplicateChoice(BaseModel):
    paths: list[str] = Field(min_length=2, max_length=20)
    keep: str | None = None  # None — оставить все


@app.post("/api/duplicates/library/resolve")
def resolve_library_duplicate(
    req: LibraryDuplicateChoice, authenticated: bool = Depends(verify_token)
):
    """Оставить один экземпляр (прочие — в корзину, подборки следуют) или все."""
    try:
        if req.keep is None:
            return duplicates.keep_all(req.paths)
        return duplicates.keep_one(req.paths, req.keep)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class TrackEdit(BaseModel):
    path: str
    title: str
    artists: list[str]
    album: str = ""
    refetch_cover: bool = False


@app.patch("/api/track")
def edit_track(req: TrackEdit, authenticated: bool = Depends(verify_token)):
    """Correct title, artists and album by hand; optionally look the cover up again."""
    if outside.is_outside(req.path):
        raise HTTPException(status_code=400, detail="Only library tracks can be edited")
    if len(req.title) > 300 or len(req.album) > 300 or len(req.artists) > 20:
        raise HTTPException(status_code=400, detail="Too long")
    absolute = library.library_track(req.path)
    try:
        cover = ingest.edit_track(
            absolute, req.title, req.artists, req.album, refetch_cover=req.refetch_cover
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    relative = str(absolute.relative_to(config.LIBRARY.resolve()))
    row = library.row_for(relative) or {}
    logger.info("Edited tags of %s", relative, extra={"task_id": "system"})
    return {
        **{key: value for key, value in row.items() if key != "haystack"},
        "cover": cover,
    }


@app.get("/api/lyrics")
def track_lyrics(path: str, authenticated: bool = Depends(verify_token)):
    """Текст играющего трека, по возможности с таймингами.

    Спрашивается один раз на трек и кладётся в кэш на диск: каталог текстов
    бесплатный и чужой, дёргать его при каждом воспроизведении незачем.
    Промах тоже запоминается, но на две недели — текст может появиться позже.
    """
    if outside.is_outside(path):
        key = outside.track_key(path)
        meta = outside.read_meta(key) if key else None
        if meta is None:
            return {"found": False, "reason": "Трека нет"}
        return lyrics.for_track(path, row={**meta, "path": path})
    return lyrics.for_track(path)


def _lyrics_row(path: str) -> dict:
    """Теги трека для поиска текста: из фонотеки или из кэша треков со стороны."""
    if outside.is_outside(path):
        key = outside.track_key(path)
        meta = outside.read_meta(key) if key else None
        if meta is None:
            raise HTTPException(status_code=404, detail="Track not found")
        return {**meta, "path": path}
    library.library_track(path)  # отказ всему, что вне фонотеки
    row = library.row_for(path)
    if row is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return row


@app.get("/api/lyrics/candidates")
def lyrics_candidates(path: str, q: str = "", authenticated: bool = Depends(verify_token)):
    """Варианты текста из каталога — выбрать руками, когда сам поиск не смог.

    ``q`` — свой запрос: у трека с кривыми тегами («NYSTORY MUSIC — Markul ft
    Oxxxymiron FATA MORGANA Audio») поиск по тегам безнадёжен.
    """
    found = lyrics.candidates(_lyrics_row(path), q[:200])
    if found is None:
        raise HTTPException(status_code=502, detail="Каталог текстов не ответил")
    return {"candidates": found}


class LyricsChoiceRequest(BaseModel):
    path: str
    id: int


@app.post("/api/lyrics/choose")
def lyrics_choose(req: LyricsChoiceRequest, authenticated: bool = Depends(verify_token)):
    result = lyrics.choose(req.path, _lyrics_row(req.path), req.id)
    if result is None:
        raise HTTPException(status_code=502, detail="Каталог текстов не ответил")
    if not result.get("found"):
        raise HTTPException(status_code=404, detail="В этой записи нет текста")
    return result


class LyricsPathRequest(BaseModel):
    path: str


@app.get("/api/lyrics/search")
def lyrics_search(q: str = "", authenticated: bool = Depends(verify_token)):
    """Треки, в тексте которых есть эта фраза, — со строкой, где она нашлась."""
    return lyrics.search(q[:200])


@app.post("/api/lyrics/remove")
def lyrics_remove(req: LyricsPathRequest, authenticated: bool = Depends(verify_token)):
    """Убрать текст, который не подходит. Сам он больше не найдётся;
    «Найти текст» по-прежнему даёт выбрать другой или вставить свой."""
    return lyrics.remove(req.path, _lyrics_row(req.path))


class TransitionRequest(BaseModel):
    from_: str = Field(alias="from", max_length=1024)
    to: str = Field(max_length=1024)


@app.post("/api/transitions")
def transition(req: TransitionRequest, authenticated: bool = Depends(verify_token)):
    """Связка перехода «как диджей» от трека к следующему (см. transitions.py).

    Не ждёт сведения: ответ «pending» — плеер спросит снова через несколько
    секунд; «none» с причиной — перехода для этой пары не будет.
    """
    return transitions.request(req.from_, req.to)


@app.get("/api/transitions/{name}")
def transition_audio(name: str, authenticated: bool = Depends(verify_token)):
    """Звук связки. Плеер берёт его fetch'ем (с токеном) и расшифровывает сам."""
    key, dot, suffix = name.partition(".")
    if dot != "." or suffix != "flac":
        raise HTTPException(status_code=404, detail="No such transition")
    return FileResponse(transitions.audio_file(key), media_type="audio/flac")


class LyricsTextRequest(BaseModel):
    path: str
    text: str


@app.post("/api/lyrics/custom")
def lyrics_custom(req: LyricsTextRequest, authenticated: bool = Depends(verify_token)):
    """Свой текст. С метками [мм:сс] он будет с таймингами."""
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Пустой текст")
    if len(req.text) > lyrics.MAX_CUSTOM_TEXT:
        raise HTTPException(status_code=400, detail="Слишком длинный текст")
    try:
        return lyrics.save_custom(req.path, _lyrics_row(req.path), req.text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="В тексте нет слов") from exc


@app.get("/api/cover")
def track_cover(path: str, size: int = 0, v: str = "", authenticated: bool = Depends(verify_token)):
    """The artwork inside a track, for the panel beside the list.

    Served from the file itself: the page already has a token for this
    service, and the picture is in the file either way. Без версии кэш —
    сутки: байты меняются при перетегировании, а путь остаётся прежним. С ``v``
    (поле ``stamp`` из списка треков) ответ вечный — но только если версия
    совпала с файлом сейчас: устаревшая ссылка не должна закрепить в кэше чужую
    картинку.
    """
    absolute = _audio_file(path)
    current = thumbs.version(absolute)
    # Тёплый запрос тегов не читает: thumbs помнит, какая миниатюра у файла.
    art = thumbs.cover(absolute, size)
    if art is None:
        raise HTTPException(status_code=404, detail="This track has no artwork")
    # private, а не public: ответ под токеном, общий кэш его хранить не должен.
    immutable = bool(v) and v == current
    return Response(
        content=art[0],
        media_type=art[1],
        headers={
            "Cache-Control": "private, max-age=31536000, immutable"
            if immutable
            else "private, max-age=86400"
        },
    )


# Обложек в одном ответе: экран телефона — десяток строк, сетка альбомов на
# большом экране — несколько десятков плиток с запасом.
COVERS_MAX = 64


class CoverItem(BaseModel):
    path: str = Field(max_length=4096)
    size: int = Field(gt=0, le=600)  # 1200 — по одной, большому плееру (/api/cover)


class CoversRequest(BaseModel):
    items: list[CoverItem] = Field(max_length=COVERS_MAX)


@app.post("/api/covers")
def track_covers(req: CoversRequest, authenticated: bool = Depends(verify_token)):
    """Обложки целого экрана одним ответом.

    По одной каждая обложка — своя поездка по сети, не больше четырёх разом:
    на телефоне десять строк на экране шли тремя кругами по 60 мс и больше.

    Ответ — 4 байта длины заголовка, заголовок JSON {"items": [...]} в
    порядке запроса и следом сами картинки: {"type", "length"} — картинка,
    {"missing": true} — обложки нет, {"later": true} — миниатюру ещё делать
    ffmpeg, её страница спросит у /api/cover сама. POST — потому что список
    путей длинный; service worker его не трогает.
    """
    items: list[dict] = []
    pictures: list[bytes] = []
    for item in req.items:
        # Один негодный путь (NUL — ValueError из resolve()) — одна обложка
        # «нет», а не 500 на весь экран.
        try:
            absolute = _audio_file(item.path)
            art = thumbs.cover(absolute, item.size, make=False)
        except (HTTPException, ValueError, OSError):
            items.append({"missing": True})
            continue
        if art is None:
            items.append({"missing": True})
        elif isinstance(art, str):
            items.append({"later": True})
        else:
            items.append({"type": art[1], "length": len(art[0])})
            pictures.append(art[0])
    head = json.dumps({"items": items}).encode()
    return Response(
        content=len(head).to_bytes(4, "big") + head + b"".join(pictures),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.delete("/api/library")
def delete_track(req: DeleteRequest, authenticated: bool = Depends(verify_token)):
    """Remove a track from the library, moving it to trash rather than unlinking.

    Every playlist drops it first: a line pointing into the trash does not
    play, and a player that reads the .m3u would stumble on it. The same order
    as a replacement (ingest._apply_replacement): a playlist that could not be
    rewritten keeps the file where it is, and the answer names it -- the other
    way round the line stayed for good, since a second try finds no file.
    """
    runtime.guard_real_library(config.LIBRARY, "delete a track")
    path = library.library_relative(req.path)
    dropped = playlists.drop_everywhere(path)
    left = playlists.still_pointing_at(path)
    if left:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Не удалил: не вышло убрать трек из подборок {', '.join(left)}"
                + (
                    f". Из остальных ({dropped}) убран, прежний вид — в их истории"
                    if dropped
                    else ""
                )
            ),
        )
    result = library.delete_track(path)
    result["playlists"] = dropped
    return result


# ---------------------------------------------------------------------------
# Getting music in
# ---------------------------------------------------------------------------


# Трек во flac — десятки мегабайт; двести — с запасом. Больше — почти
# наверняка не трек, а держать его целиком в памяти 8-гигабайтного ноутбука
# незачем.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024


def _can_requeue(task: dict) -> bool:
    """Можно ли поставить задачу с той же ссылкой заново.

    Упавшую — да. Готовую — только если её трека больше нет в фонотеке:
    удалённый трек иначе нельзя было добавить снова той же ссылкой, ответ
    молча говорил «уже есть».
    """
    if task["status"] == "error":
        return True
    if task["status"] == "done" and task.get("result_path"):
        return not (config.LIBRARY / task["result_path"]).exists()
    return False


def _reset_task(tid: int, keep_album: bool = False) -> None:
    # replace_of и result_path — тоже: старая неудавшаяся «замена A» иначе
    # оживала при обычном добавлении той же ссылки и уносила A в корзину.
    # Альбом — только при новой отправке: повтор трека альбома, упавшего на
    # лимите YouTube, должен лечь в тот же альбом, а не в «Singles».
    fields: dict[str, Any] = {} if keep_album else {"album_hint": None}
    db.task_update(
        tid,
        status="queued",
        artist=None,
        title=None,
        error=None,
        error_type=None,
        warning=None,
        similar_to=None,
        retry_count=0,
        replace_of=None,
        replace_outcome=None,
        result_path=None,
        **fields,
    )


def _queue_source(
    source_key: str,
    replace_of: str | None = None,
    album_hint: str | None = None,
    retry: bool = False,
) -> int | None:
    """Put one source key in the queue, or skip it if it is already there.

    Same rules as a pasted link: an active or finished task is left alone, a
    failed one is reset and tried again. ``retry`` is a requeue of the same
    task rather than a new submission, so it keeps its album.
    """
    with runtime.FILE_LOCK:
        if source_key in runtime.PROCESSING_URLS:
            return None
        existing = db.db_query(
            "SELECT id, status, result_path FROM tasks WHERE url = ?", (source_key,)
        )
        if existing:
            task = existing[0]
            if not _can_requeue(task):
                return None
            tid = task["id"]
            _reset_task(tid, keep_album=retry)
        else:
            cur = db.db_exec("INSERT INTO tasks(url, status) VALUES(?, 'queued')", (source_key,))
            tid = cur.lastrowid
        # До постановки в очередь: иначе работник мог взять задачу раньше, чем
        # у неё появится пометка «это замена» или альбом.
        if replace_of is not None:
            db.task_update(tid, replace_of=replace_of)
        if album_hint is not None:
            db.task_update(tid, album_hint=album_hint)
        runtime.TASK_QUEUE.put((tid, source_key))
        runtime.PROCESSING_URLS.add(source_key)
        return tid


def _stash_and_queue(data: bytes, filename: str, replace_of: str | None = None) -> int | None:
    # В потоке, а не в цикле событий: запись и sha256 двухсот мегабайт и
    # ожидание FILE_LOCK останавливали бы на это время всё остальное —
    # и воспроизведение тоже.
    source_key, _ = ingest.stash_upload(data, filename)
    return _queue_source(source_key, replace_of=replace_of)


@app.post("/api/import")
async def import_files(
    files: list[UploadFile] = File(...),
    authenticated: bool = Depends(verify_token),
):
    """Take audio files from the machine and put them through the same pipeline.

    Nothing is re-encoded: a file keeps the container it arrived in. Turning an
    mp3 into an m4a to make the folder uniform would cost a generation of
    quality for tidiness, and every player in use plays all of these as they are.
    """
    if len(files) > config.MAX_LINKS_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=f"Too many files. Maximum {config.MAX_LINKS_PER_REQUEST} per request.",
        )

    if runtime.TASK_QUEUE.qsize() + len(files) > config.MAX_QUEUE_SIZE:
        raise HTTPException(status_code=429, detail="Queue full")

    accepted, skipped = [], []
    for upload in files:
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in library.AUDIO_SUFFIXES:
            skipped.append(
                {
                    "file": upload.filename,
                    "reason": f"unsupported format {suffix or '(none)'}",
                }
            )
            continue
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            skipped.append({"file": upload.filename, "reason": "file is larger than 200 MB"})
            continue
        if not data:
            skipped.append({"file": upload.filename, "reason": "empty file"})
            continue
        tid = await run_in_threadpool(_stash_and_queue, data, upload.filename or "track" + suffix)
        if tid is None:
            skipped.append({"file": upload.filename, "reason": "already in the library or queued"})
        else:
            accepted.append({"file": upload.filename, "task": tid})

    return {"accepted": accepted, "skipped": skipped}


class ReplaceRequest(BaseModel):
    """Какой трек меняем и на что. Ссылка — для замены с YouTube.

    ``choice`` — что выбрал человек после предпросмотра (/api/replace/preview):
    «link» — его ссылка как есть (студийной не подменять), с главой
    ``start``–``end`` альбомного ролика, если она выбрана; «studio» — найденная
    студийная ``studio_url``. Без ``choice`` (старая страница) — как раньше.
    """

    path: str
    url: str
    choice: Literal["link", "studio"] | None = None
    start: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    end: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    title: str = Field(default="", max_length=300)
    studio_url: str = Field(default="", max_length=2048)


# Глава длиннее не бывает: это уже не трек, а кусок сборника.
CHAPTER_MAX_SECONDS = 3 * 3600
# Длиннее — переспросить (одним треком такое обычно не бывает).
REPLACE_LONG_SECONDS = 600


def _canonical_link(url: str) -> str:
    is_valid, error_msg = ingest.validate_url(url)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)
    try:
        return ingest.canonicalize_youtube_url(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid YouTube URL: {exc}") from exc


def _video_kind(meta: dict, found_chapters: list[dict]) -> str:
    """album, studio, clip или upload — что за ролик по ссылке."""
    from . import studio

    if len(found_chapters) >= 3 and (meta.get("duration") or 0) > REPLACE_LONG_SECONDS:
        return "album"
    described = None
    with suppress(Exception):
        described = studio.describe(meta.get("id") or "")
    video_type = described["type"] if described else None
    if video_type == studio.STUDIO:
        return "studio"
    if video_type == studio.OFFICIAL_VIDEO or studio.looks_like_clip(meta.get("title") or ""):
        return "clip"
    return "upload"


class RepairRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    video_id: str = Field("", max_length=32)


def _repair_call(call):
    try:
        return call()
    except repair.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/repairs")
def repairs_listing(authenticated: bool = Depends(verify_token)):
    """Карточки «Починки» для страницы «Клипов» и счётчик для главной."""
    return repair.listing()


@app.get("/api/repairs/listen")
def repairs_listen(path: str, which: str, authenticated: bool = Depends(verify_token)):
    """Кусок «послушать место» — нынешней версии или кандидата."""
    file = _repair_call(lambda: repair.excerpt(path, which))
    return FileResponse(file, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/repairs/replace")
def repairs_replace(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.replace(req.path, req.video_id))


@app.post("/api/repairs/keep")
def repairs_keep(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.keep(req.path))


@app.post("/api/repairs/queue")
def repairs_queue(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    """«Запикано — найти чистую»: трек в «Клипы», служба ищет сама."""
    return _repair_call(lambda: repair.ask_clean(req.path))


@app.post("/api/repairs/retry")
def repairs_retry(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.retry(req.path))


@app.get("/api/ear")
def ear_listing(authenticated: bool = Depends(verify_token)):
    """«Послушай»: ночная проверка не услышала слово (п. 2 ревью 20.12)."""
    return ear.listing()


@app.get("/api/ear/track")
def ear_track(path: str, authenticated: bool = Depends(verify_token)):
    """Итог проверки одного трека — страница ждёт его после замены по ссылке."""
    return ear.status(library.library_relative(path))


class EarDecision(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    verdict: str = Field(..., pattern="^(heard|muted)$")


@app.post("/api/ear/decide")
def ear_decide(req: EarDecision, authenticated: bool = Depends(verify_token)):
    try:
        return ear.decide(req.path, req.verdict)
    except (ear.Refused, repair.Refused) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/repairs/unchecked")
def repairs_unchecked(authenticated: bool = Depends(verify_token)):
    """Слова не сверены: служба ждёт текста и проверит сама."""
    return {"items": repair.unchecked()}


@app.get("/api/repairs/replaced")
def repairs_replaced(authenticated: bool = Depends(verify_token)):
    """«Заменено»: что можно вернуть, и сколько места держит старый звук."""
    return repair.replaced()


@app.post("/api/repairs/drop-old-sound")
def repairs_drop_old_sound(authenticated: bool = Depends(verify_token)):
    """Стереть старый звук всех замен — после этого их не вернуть."""
    return repair.drop_old_sound()


@app.get("/api/repairs/undoable")
def repairs_undoable(authenticated: bool = Depends(verify_token)):
    """У каких треков есть «Откатить замену»."""
    return {"paths": repair.undoable()}


@app.post("/api/repairs/undo")
def repairs_undo(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.undo(req.path))


@app.get("/api/sound")
def sound_listing(authenticated: bool = Depends(verify_token)):
    """Проверка звука: у каких треков он испорчен и что заменено само."""
    return soundcheck.listing()


@app.post("/api/sound/search")
def sound_search(authenticated: bool = Depends(verify_token)):
    """Искать замену и трекам, которые были здесь до проверки."""
    return soundcheck.search_old()


@app.post("/api/sound/try")
def sound_try(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    """Проверить названный ролик первым: заменит, только если запись та же."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", req.video_id):
        raise HTTPException(status_code=400, detail="Нужен номер ролика YouTube")
    return _repair_call(lambda: soundcheck.suggest(req.path, req.video_id))


@app.get("/api/uncensored")
def uncensored_listing(authenticated: bool = Depends(verify_token)):
    """Заглушённые треки, для которых есть чистая копия, — ждут решения."""
    return uncensored.listing()


@app.get("/api/uncensored/listen")
def uncensored_listen(
    path: str, n: int = Query(0, ge=0, le=20), authenticated: bool = Depends(verify_token)
):
    """Отрывок: сначала файл из фонотеки, пауза, потом чистая копия."""
    file = _repair_call(lambda: uncensored.clip(path, n))
    return FileResponse(file, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/uncensored/replace-all")
def uncensored_replace_all(authenticated: bool = Depends(verify_token)):
    """Все «готовые» — по одному в фоне; ход виден в /api/uncensored (``all``)."""
    return _repair_call(uncensored.replace_all)


@app.post("/api/uncensored/{what}")
def uncensored_decide(
    what: Literal["replace", "keep", "again"],
    req: RepairRequest,
    authenticated: bool = Depends(verify_token),
):
    call = {"replace": uncensored.replace, "keep": uncensored.keep, "again": uncensored.again}[what]
    return _repair_call(lambda: call(req.path))


@app.get("/api/library/replaced")
def library_replaced(since: float = 0.0, authenticated: bool = Depends(verify_token)):
    """Пути, заменённые на месте: телефон перекачивает их без общего предела."""
    return {"replaced": repair.replaced_since(since), "now": time.time()}


@app.get("/api/replace/preview")
def replace_preview(path: str, url: str, authenticated: bool = Depends(verify_token)):
    """Что будет скачано по ссылке — до замены (разбор 19.11.2026).

    18.11 замена Cristoforo Colombo ссылкой на ролик с целым альбомом
    (31 минута) и отметкой времени «прошла», но человек не видел, что именно
    качается: служба выбросила отметку и молча взяла студийную. Теперь видно
    название, длину и тип ролика, главу по отметке времени (или по названию
    трека) и студийную запись — как вариант, а не молчаливую подмену.
    """
    from . import studio

    replace_of = library.library_relative(path)
    link = _canonical_link(url)
    at = ingest.link_time(url)
    try:
        meta = ingest.yt_meta(link)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail=f"YouTube не ответил: {_one_line(str(exc))[:200]}"
        ) from exc
    row = library.row_for(replace_of) or {}
    found = ingest.chapters(meta)
    chapter = ingest.pick_chapter(found, at, row.get("title") or "") if found else None
    kind = _video_kind(meta, found)
    _, _, full_artist, meta_title = ingest.split_artist_title(meta)
    seconds = (chapter["end"] - chapter["start"]) if chapter else (meta.get("duration") or 0)

    song = None
    with suppress(Exception):
        if chapter or kind == "album":
            title = chapter["title"] if chapter else (row.get("title") or meta_title)
            artist = full_artist or row.get("artist") or ""
            song = studio.find(artist, title, seconds if chapter else None, tolerance=15)
        elif kind in ("clip", "studio"):
            choice = studio.for_link(
                meta.get("id") or "", meta.get("title") or "", full_artist, meta_title,
                meta.get("duration"),
            )  # fmt: skip
            song = choice.song if choice else None
    alternative = (
        {
            "url": song.url,
            "title": song.title,
            "artist": song.artist,
            "duration": song.duration,
            "explicit": song.explicit,
        }
        if song is not None and song.video_id != meta.get("id")
        else None
    )
    return {
        "link": link,
        "track": {
            "title": row.get("title") or "",
            "artist": row.get("artist") or "",
            "duration": row.get("duration"),
        },
        "video": {
            "id": meta.get("id"),
            "title": meta.get("title") or "",
            "channel": meta.get("channel") or meta.get("uploader") or "",
            "duration": meta.get("duration"),
            "kind": kind,
            "chapters": len(found),
        },
        "at": at,
        "chapter": chapter,
        "seconds": seconds,
        "long": bool(seconds and seconds > REPLACE_LONG_SECONDS),
        "studio": alternative,
    }


@app.post("/api/replace")
def replace_track(req: ReplaceRequest, authenticated: bool = Depends(verify_token)):
    """Заменить трек фонотеки другой его версией с YouTube.

    Бывает, что скачалась не та запись: концертник вместо студийной, дорожка
    из клипа вместо трека. Меняем не байты файла, а то, на что смотрят
    подборки: новая версия проходит обычный конвейер со своими тегами, а когда
    доедет — встаёт на место старой, сохраняя её место в списке. Старая уезжает
    в корзину.

    Всё это происходит после загрузки, в рабочем потоке: страницу можно закрыть.
    """
    # Путь проверяется сразу: замену несуществующего трека лучше отвергнуть
    # здесь, чем узнать об этом через минуту в журнале. И запоминается в том
    # виде, в каком он стоит в подборках, а не как прислан.
    replace_of = library.library_relative(req.path)
    link = _canonical_link(req.url)
    key = link
    if req.choice == "studio":
        link = _canonical_link(req.studio_url)
        key = ingest.task_link(link, keep=True)
    elif req.choice == "link":
        if (req.start is None) != (req.end is None):
            raise HTTPException(status_code=400, detail="Глава: нужны и начало, и конец")
        if (
            req.start is not None
            and req.end is not None
            and (not 0 <= req.start < req.end or req.end - req.start > CHAPTER_MAX_SECONDS)
        ):
            raise HTTPException(status_code=400, detail="Глава: неверные начало и конец")
        key = ingest.task_link(link, start=req.start, end=req.end, title=req.title, keep=True)

    # Трек по этой ссылке уже есть — он и встаёт на место старого, качать
    # нечего. Раньше здесь был отказ 409, и замена «не работала» (05.11.2026:
    # акустическую «КАК ДЕЛИШКИ» меняли ссылкой на обычную, а та уже была).
    existing = _already_have(ingest.task_source(key))
    if existing is not None:
        if existing == replace_of:
            raise HTTPException(status_code=409, detail="По этой ссылке и скачан этот трек")
        if not ingest.swap_into(replace_of, existing):
            raise HTTPException(
                status_code=409,
                detail="Старый трек оставлен: не все подборки удалось переписать",
            )
        return {"task": None, "replaced_with": existing}

    tid = _queue_source(key, replace_of=replace_of)
    if tid is None:
        raise HTTPException(status_code=409, detail="Эта ссылка уже качается — подожди")
    return {"task": tid}


def _already_have(link: str) -> str | None:
    """Путь трека фонотеки, скачанного по ``link``, если он на месте.

    Сначала по ссылке в тегах файла. Путь из задачи — только если в тегах
    того файла нет другой ссылки: замена с тем же именем кладёт под старый
    путь другую запись, и строка задачи об этом не знает.
    """
    found = library.find_by_source(link)
    if found:
        return found
    rows = db.db_query("SELECT status, result_path FROM tasks WHERE url = ?", (link,))
    done = rows[0] if rows and rows[0]["status"] == "done" else None
    path = done.get("result_path") if done else None
    if not path or not (config.LIBRARY / path).is_file():
        return None
    row = library.row_for(path)
    source = row.get("source") if row else None
    return path if not source or source == link else None


@app.post("/api/replace-file")
async def replace_track_with_file(
    path: str,
    file: UploadFile = File(...),
    authenticated: bool = Depends(verify_token),
):
    """То же самое, но правильная версия приходит файлом с диска."""
    replace_of = library.library_relative(path)

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in library.AUDIO_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"Формат {suffix or '(нет)'} не поддерживается")

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Файл больше 200 МБ")
    if not data:
        raise HTTPException(status_code=400, detail="Пустой файл")

    tid = await run_in_threadpool(
        _stash_and_queue, data, file.filename or "track" + suffix, replace_of
    )
    if tid is None:
        raise HTTPException(status_code=409, detail="Этот файл уже в очереди или уже в фонотеке")
    return {"task": tid}


@app.get("/api/search")
def search(q: str, limit: int = 8, authenticated: bool = Depends(verify_token)):
    """Look for a track on YouTube without downloading anything.

    The results are shown so a person can choose between them. Two uploads of
    the same song differ in length and in channel, and picking automatically is
    what filled the library with live versions the last time it was tried.
    """
    try:
        return {"results": sources.search_youtube(q, limit=limit)}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc


class PlaylistImportRequest(BaseModel):
    url: str


def _queue_candidates(
    candidates: list, album_hint: str | None = None
) -> tuple[list[int], list[dict]]:
    """Find each named track on YouTube and queue it. Returns (queued, unmatched)."""
    queued, unmatched = [], []
    for candidate in candidates:
        match = sources.best_youtube_match(candidate)
        if match is None:
            unmatched.append({"artist": candidate.artist, "title": candidate.title})
            continue
        tid = _queue_source(
            ingest.canonicalize_youtube_url(match["url"]), album_hint=album_hint or None
        )
        if tid is not None:
            queued.append(tid)
    return queued, unmatched


def _import_deezer_album(album_id: str) -> dict:
    try:
        about, candidates = sources.deezer_album(album_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc
    queued, unmatched = _queue_candidates(candidates, album_hint=about["id"])
    return {
        "source": "deezer-album",
        "album": about,
        "read": len(candidates),
        "queued": len(queued),
        "unmatched": unmatched,
        "truncated": False,
        "note": "",
    }


@app.get("/api/albums/search")
def album_search(q: str, authenticated: bool = Depends(verify_token)):
    """Albums on Deezer matching free text, to pick one before downloading it."""
    return sources.search_albums(q)


class AlbumImportRequest(BaseModel):
    id: str


@app.post("/api/import-album")
def import_album(req: AlbumImportRequest, authenticated: bool = Depends(verify_token)):
    """Queue every track of one Deezer album, each found on YouTube by the strict match."""
    if not req.id.isdigit():
        raise HTTPException(status_code=400, detail="Album id must be a Deezer number")
    return _import_deezer_album(req.id)


# ---------------------------------------------------------------------------
# Артист целиком (adder/discography.py)
# ---------------------------------------------------------------------------


def _queue_artist_track(item: dict) -> str:
    """Найти один трек артиста на YouTube и поставить в загрузку.

    Выбор ролика — тот же, что у умного перемешивания (outside.find_video):
    студийная запись YouTube Music, иначе поиск; длительность из Deezer,
    имена и латиницей, концертники и клипы мимо.
    Сбой поиска — TryLater: это «не дозвались», а не «такой записи нет»;
    после 429 тормозим все вызовы yt-dlp, как очередь загрузок.
    """
    try:
        match = outside.find_video(item["artist"], item["title"], item.get("duration"))
    except runtime.ShutdownRequested:
        raise
    except Exception as exc:
        if ingest.classify_exception(exc) == "rate_limited":
            runtime.pause_youtube(config.RATE_LIMIT_BACKOFF)
        raise discography.TryLater(str(exc)) from exc
    if match is None:
        return "missed"
    url = ingest.canonicalize_youtube_url(f"https://www.youtube.com/watch?v={match['id']}")
    tid = _queue_source(url, album_hint=item.get("album") or None)
    return "queued" if tid is not None else "had"


def _deezer_call(run):
    try:
        return run()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (similar._Unreachable, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=f"Deezer не ответил: {exc}"[:300]) from exc


@app.get("/api/artists/search")
def artists_search(q: str, authenticated: bool = Depends(verify_token)):
    """Артисты Deezer по имени — выбрать нужного, а не тёзку."""
    return _deezer_call(lambda: discography.search_artists(q))


@app.get("/api/artists/find")
def artists_find(name: str, authenticated: bool = Depends(verify_token)):
    """Артист фонотеки в Deezer — для «Скачать недостающее» на его странице."""
    return {"artist": _deezer_call(lambda: discography.find_artist(name))}


@app.get("/api/artists/{artist_id}/discography")
def artist_discography(artist_id: str, authenticated: bool = Depends(verify_token)):
    """Альбомы, EP и синглы с треками; что уже есть — помечено."""
    if not (artist_id.isascii() and artist_id.isdigit()):
        raise HTTPException(status_code=400, detail="Artist id must be a Deezer number")
    return _deezer_call(lambda: discography.discography(artist_id, library.library_index()))


class ArtistTrack(BaseModel):
    artist: str = Field(max_length=300)
    title: str = Field(max_length=300)
    # NaN выключал бы сверку длительности, и в фонотеку шёл бы любой клип.
    duration: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    # Номер альбома Deezer — он уходит в адрес запроса к Deezer.
    album: str = Field(default="", max_length=20, pattern=r"^\d*$")


class ArtistImportRequest(BaseModel):
    tracks: list[ArtistTrack] = Field(max_length=2000)


@app.post("/api/artists/import")
def artists_import(req: ArtistImportRequest, authenticated: bool = Depends(verify_token)):
    """Выбранные треки — в ожидание; дальше их по одному ищет фоновый поток."""
    added = discography.add([t.model_dump() for t in req.tracks])
    return {"added": added, **discography.status()}


@app.get("/api/artists/import")
def artists_import_status(authenticated: bool = Depends(verify_token)):
    return discography.status()


@app.delete("/api/artists/import")
def artists_import_clear(waiting: bool = False, authenticated: bool = Depends(verify_token)):
    """Убрать итоги прошлых загрузок; `waiting=true` — и не искать оставшееся."""
    if waiting:
        discography.cancel_waiting()
    else:
        discography.clear_finished()
    return discography.status()


@app.post("/api/import-playlist")
def import_playlist(req: PlaylistImportRequest, authenticated: bool = Depends(verify_token)):
    """Queue a whole playlist from one link, YouTube or Spotify.

    YouTube is direct: the links are already the thing to download. Spotify is
    not -- it names tracks, and each one has to be found on YouTube first.
    A track is only accepted when the artist, the title and the length all
    agree; anything else is reported rather than guessed at, because guessing
    is what produced a shelf of live takes and other people's covers.
    """
    url = (req.url or "").strip()

    # YouTube и Spotify — в фоне: ответ сразу, ход и итог — GET ниже. Что в
    # очередь не влезло, считается в задании (playlist_import), не теряется.
    if sources.spotify_playlist_id(url):
        return _start_playlist_import("spotify", url)

    album_id = sources.deezer_album_id(url)
    if album_id:
        return _import_deezer_album(album_id)

    is_valid, error_msg = ingest.validate_url(url)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)
    return _start_playlist_import("youtube", url)


def _start_playlist_import(source: str, url: str) -> JSONResponse:
    try:
        job = playlist_import.start(source, url, _queue_source)
    except playlist_import.TooManyJobs as exc:
        raise HTTPException(
            status_code=429, detail="Уже идут три импорта плейлистов — дождись их конца"
        ) from exc
    return JSONResponse(status_code=202, content=job)


@app.get("/api/import-playlist/{job_id}")
def import_playlist_status(job_id: str, authenticated: bool = Depends(verify_token)):
    """Ход импорта плейлиста. 404 — задания нет: служба перезапускалась."""
    job = playlist_import.get(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Импорт не найден: служба перезапускалась, и он прерван. "
            "Что успело встать в очередь — осталось в ней.",
        )
    return job


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------


def _audio_file(path: str) -> Path:
    """Файл трека очереди: из фонотеки или из кэша треков со стороны.

    Путь со стороны разбирается строго (см. ``outside.track_key``): всё, что
    начинается с приставки, но не является ключом, — отказ, а не попытка
    найти такой файл в фонотеке.
    """
    if outside.is_outside(path):
        key = outside.track_key(path)
        if key is None:
            raise HTTPException(status_code=400, detail="Bad outside track key")
        found = outside.audio_file(key)
        if found is None:
            raise HTTPException(status_code=404, detail="Track is not downloaded yet")
        return found
    return library.library_track(path)


@app.get("/api/stream-url")
def get_stream_url(path: str, authenticated: bool = Depends(verify_token)):
    """Mint a short-lived playable URL for one track.

    Issued when playback is about to start rather than when a list is rendered,
    so the lifetime is spent on the track rather than on the browsing that
    preceded it.
    """
    if outside.is_outside(path):
        # Трек со стороны: файл во временном кэше, длительность — из Deezer.
        # _audio_file же и отказывает всему, что ключом не является.
        _audio_file(path)
        meta = outside.read_meta(outside.track_key(path) or "") or {}
        return signing.stream_url(path, meta.get("duration"))
    try:
        track = library.library_track(path)
    except HTTPException as exc:
        # Заменённый по ссылке трек лежит под другим именем — страница
        # поправит у себя путь и сыграет новую версию, а не пропустит его.
        new = library.replaced_by(path) if exc.status_code == 404 else None
        if new is None:
            raise
        return JSONResponse(status_code=404, content={"detail": exc.detail, "replaced_by": new})
    row = library.row_for(path) or {}
    duration = row.get("duration")
    gain = row.get("gain")
    if duration is None:
        from mutagen.mp4 import MP4

        with suppress(Exception):
            info = MP4(track).info
            duration = info.length if info else None
    # ReplayGain travels with the link: the player turns the track down by it.
    return {**signing.stream_url(path, duration), "gain": gain}


@app.get("/api/levels")
def levels(request: Request, authenticated: bool = Depends(verify_token)) -> Response:
    """Кривые подъёма тихих мест всей фонотеки (leveling.py), одним ответом: плеер
    держит их у себя, service worker — на случай без сети. Не изменились — 304."""
    body, etag = leveling.payload()
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@app.get("/api/stream")
def stream(request: Request, path: str, exp: str = "", sig: str = "", norm: str = ""):
    """Serve one track to an <audio> element.

    Deliberately outside verify_token: an <audio> element sends no headers, and
    the signature is what stands in for the bearer token here. A missing or
    stale signature is refused; it is not a way around the token.

    ``norm=1`` is for players that cannot set a volume (iPhone): an Opus track
    is then served with its ReplayGain put into the stream's own header, which
    the phone's decoder applies. Only downwards, as the web player does; the
    file on disk is not touched (see opusgain). Unsigned on purpose: it can
    only make a track quieter.
    """
    if not signing.verify(path, exp, sig):
        raise HTTPException(status_code=403, detail="Stream link is invalid or has expired")
    track = _audio_file(path)
    media_type = STREAM_TYPES.get(track.suffix.lower(), "audio/mp4")
    if norm == "1" and track.suffix.lower() == ".m4a" and not outside.is_outside(path):
        gain = (library.row_for(path) or {}).get("gain")
        if isinstance(gain, (int, float)) and gain < 0 and opusgain.gain_offset(track) is not None:
            return opusgain.response(track, gain, media_type, request.headers.get("range"))
    # FileResponse handles Range itself, which is what makes seeking work:
    # starlette parses the header, answers 206, and returns 416 on a bad range.
    # По расширению: mp3, flac и opus из импорта с меткой audio/mp4 Safari
    # может не сыграть вовсе.
    # inline, как у opusgain.response: filename= по умолчанию даёт «attachment»,
    # а это поток для проигрывателя, не загрузка.
    return FileResponse(
        track, media_type=media_type, filename=track.name, content_disposition_type="inline"
    )


STREAM_TYPES = {
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
}


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


@app.get("/api/playlists")
def get_playlists(authenticated: bool = Depends(verify_token)):
    # Есть ли своя обложка — в списке: иначе страница спрашивала /cover у
    # каждой подборки, и у всех без своей картинки это был 404 на каждый показ.
    return [
        {**row, "cover": covers.media_type(row["name"]) is not None} for row in playlists.listing()
    ]


@app.post("/api/playlists")
def create_playlist(req: PlaylistCreateRequest, authenticated: bool = Depends(verify_token)):
    playlist = playlists.create(req.name, req.paths)
    return _playlist_payload(playlist)


@app.get("/api/playlists/{name}/tracks")
def get_playlist_tracks(name: str, authenticated: bool = Depends(verify_token)):
    return _playlist_payload(playlists.read(name))


@app.get("/api/playlists/{name}/similar")
def get_playlist_similar(
    name: str,
    part: Literal["library", "new"] = "library",
    authenticated: bool = Depends(verify_token),
):
    """«Похожие треки» под подборкой (adder/playlist_similar.py).

    ``part=library`` — из фонотеки по звучанию, сразу; ``part=new`` — два-три
    трека не из фонотеки, ждут Deezer (до нескольких секунд). Пустой список —
    нормальный ответ: нечего предложить или сеть молчит.
    """
    members = [entry.path for entry in playlists.read(name).entries]
    rows = library.library_index()
    if part == "new":
        try:
            return {"tracks": playlist_similar.from_outside(members, rows)}
        except Exception:  # noqa: BLE001 — новое — дополнение, не повод для 500
            logger.exception("Похожее со стороны не собралось")
            return {"tracks": []}
    space = None
    try:
        space = sonic.load_space(rows)
    except Exception:  # noqa: BLE001 — без звучания — по артистам
        logger.exception("Звучание не загрузилось — похожее по артистам")
    if space is not None and rows:
        heard = sum(1 for row in rows if row["path"] in space)
        if heard / len(rows) < sonic.MIN_COVERAGE:
            space = None
    tracks = playlist_similar.from_library(
        members, rows, space, skipped=radio.recently_skipped(), seed=name
    )
    return {"tracks": tracks, "by": "sound" if space is not None else "artists"}


@app.put("/api/playlists/{name}/tracks")
def put_playlist_tracks(
    name: str,
    req: PlaylistTracksRequest,
    authenticated: bool = Depends(verify_token),
):
    """Replace the order and contents of a playlist."""
    playlist = playlists.write(name, req.paths, req.revision)
    return _playlist_payload(playlist)


@app.patch("/api/playlists/{name}")
def rename_playlist(
    name: str,
    req: PlaylistRenameRequest,
    authenticated: bool = Depends(verify_token),
):
    """Rename a playlist: the file, its cover and its deck."""
    playlist = playlists.rename(name, req.name)
    try:
        deck.rename_playlist(name, playlist.name)
    except Exception as exc:  # колода — удобство: переименование уже сделано
        logger.warning("Deck of %r not moved to %r: %s", name, playlist.name, exc)
    covers.rename(name, req.name)
    return _playlist_payload(playlist)


@app.delete("/api/playlists/{name}")
def delete_playlist(name: str, authenticated: bool = Depends(verify_token)):
    """Delete a playlist and its cover."""
    result = playlists.delete(name)
    covers.delete(name)
    # Удалённая «★»-полка не должна вернуться следующей ночью.
    shelves.note_deleted(name)
    return result


def _playlist_payload(playlist: playlists.Playlist) -> dict:
    return {
        "name": playlist.name,
        "revision": playlist.revision,
        "cover": covers.media_type(playlist.name) is not None,
        "entries": [
            {
                "index": entry.index,
                "path": entry.path,
                "title": entry.title,
                "artist": entry.artist,
                "album": entry.album,
                "duration": entry.duration,
            }
            for entry in playlist.entries
        ],
    }


@app.post("/api/playlists/{name}/cover")
def upload_playlist_cover(
    name: str,
    image: UploadFile = File(...),
    authenticated: bool = Depends(verify_token),
):
    """Give a playlist its own picture.

    Stored as a file next to the playlists (adder/covers.py).
    """
    playlists.read(name)  # 404 for a playlist that does not exist
    # Обычная def, не async: запись файла иначе держала бы цикл событий — и
    # поток звука вместе с ним.
    # Читаем не больше лимита плюс байт: store() сам скажет «слишком большая».
    data = image.file.read(config.MAX_COVER_BYTES + 1)
    media = covers.store(name, data)
    return {
        "playlist": name,
        "media_type": media,
        "bytes": len(data),
    }


@app.get("/api/playlists/{name}/cover")
def get_playlist_cover(name: str, authenticated: bool = Depends(verify_token)):
    """Serve the stored cover."""
    image = covers.read_cover(name)
    if image is None:
        raise HTTPException(status_code=404, detail="No cover for this playlist")
    return Response(content=image[0], media_type=covers.media_type(name))


@app.delete("/api/playlists/{name}/cover")
def delete_playlist_cover(name: str, authenticated: bool = Depends(verify_token)):
    covers.delete(name)
    return {"playlist": name, "cover": "removed"}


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
    tracks = _shuffle_tracks()
    space = _sonic_space(tracks)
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
        ordered = _engine_queue(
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


@app.get("/api/home")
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


@app.get("/api/discover-external")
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


@app.get("/api/web-cover")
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


@app.get("/api/artist-photo")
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


@app.get("/api/artist-photo/info")
def artist_photo_info(name: str, authenticated: bool = Depends(verify_token)):
    """Своя ли шапка — чтобы «⋯» знал, предлагать ли вернуть фото из Deezer."""
    return {"name": name, "own": artist_photos.read(name) is not None}


@app.post("/api/artist-photo")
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


@app.delete("/api/artist-photo")
def delete_artist_photo(name: str, authenticated: bool = Depends(verify_token)):
    """Убрать свою шапку — снова будет фото из Deezer."""
    artist_photos.delete(name)
    return {"name": name, "own": False}


@app.get("/api/shuffle")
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


@app.post("/api/deck/take")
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


@app.post("/api/deck/reshuffle")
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


@app.post("/api/feedback")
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


@app.post("/api/shuffle/smart")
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


@app.post("/api/radio")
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


@app.get("/api/outside/status")
def outside_status(keys: str = "", authenticated: bool = Depends(verify_token)):
    """Состояние треков со стороны: wanted, pending, ready, failed, unknown."""
    wanted = [key for key in keys.split(",") if key][:50]
    return {
        "status": {
            key: outside.status(key) for key in wanted if outside.track_key(outside.PREFIX + key)
        }
    }


@app.post("/api/outside/prefetch")
def outside_prefetch(req: OutsideKeysRequest, authenticated: bool = Depends(verify_token)):
    """Скачать заранее. Плеер просит следующие треки, пока играет текущий."""
    return {"status": outside.request(req.keys[:10])}


@app.post("/api/outside/{key}/keep")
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
    tid = _queue_source(source_key)
    return {"task": tid, "queued": tid is not None}


@app.post("/api/outside/{key}/ban")
def outside_ban(key: str, authenticated: bool = Depends(verify_token)):
    """«Не предлагать»: этот трек больше не подмешивается ни в умное, ни в радио."""
    if outside.track_key(outside.PREFIX + key) is None:
        raise HTTPException(status_code=400, detail="Bad outside track key")
    outside.ban(key)
    return {"banned": key}


# Что сравнивает /api/shuffle/blind сейчас (см. blind_trials.kind в db.py).
BLIND_KIND = "sonic"


@app.post("/api/shuffle/blind")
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


@app.post("/api/shuffle/blind/{trial_id}")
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


@app.get("/api/shuffle/blind/results")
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


# ---------------------------------------------------------------------------
# Play journal
# ---------------------------------------------------------------------------

_PLAYS_WINDOW: dict[str, list[float]] = {}
_PLAYS_LOCK = threading.Lock()
PLAYS_PER_MINUTE = 60


_EVENTS_WINDOW: list[float] = []
EVENTS_PER_MINUTE = 60


def _one_line(text: str) -> str:
    """Text from the page, fit for the journal: everything unprintable escaped,
    so a "\n" in it cannot add a line that looks like the service's own, and
    bidi or zero-width characters cannot make a line read other than it is.
    The journal formatter escapes only line breaks: tags keep their NBSP."""
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in text)


@app.post("/api/player-event")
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


@app.post("/api/events")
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


@app.get("/api/events")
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


@app.post("/api/plays")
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


@app.get("/api/stats")
def listening_stats(period: stats.Period = "month", authenticated: bool = Depends(verify_token)):
    """Экран «Статистика»: сколько слушали, кого и что чаще, по дням или месяцам.

    Даты — по часам этой машины, как и played_at в журнале.
    """
    return stats.summary(period, library.library_index(), datetime.date.today())


@app.get("/api/stats/wrapped")
def wrapped_stats(
    year: int | None = Query(default=None, ge=2000, le=2100),
    authenticated: bool = Depends(verify_token),
):
    """«Итоги года» (stats.wrapped). Без ``year`` — те, что сейчас уместны:
    до 15 января — прошлого года."""
    today = datetime.date.today()
    return stats.wrapped(year or stats.wrapped_year(today), library.library_index(), today)


@app.get("/api/plays/stats")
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


# Второй рубеж за textContent: чужие скрипты, фреймы, адреса отправки и
# соединения закрыты. 'unsafe-inline' в script-src — из-за onclick= в
# index.html, и внедрённый в страницу обработчик он не остановит; первый рубеж —
# textContent и тест против innerHTML. Картинки Deezer (поиск альбомов, фото
# артистов, релизы) страница ставит прямо с их CDN.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self'",
        "img-src 'self' blob: data: https://*.dzcdn.net",
        "media-src 'self' blob:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
        "form-action 'self'",
    )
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
        "repair.js",
        "handoff.js",
        "fonts/fonts.css",
    ):
        path = web / name
        if not path.is_file():
            continue
        html = html.replace(f"/static/{name}", f"/static/{name}?v={static_stamp(path)}")
    return HTMLResponse(html, headers={"Content-Security-Policy": CONTENT_SECURITY_POLICY})
