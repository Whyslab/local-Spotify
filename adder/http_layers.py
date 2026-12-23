"""Слои вокруг маршрутов: пределы тела запроса, заголовки безопасности, кэш
и сжатие статики, доступ только с этой машины и из tailnet. Включает их
:mod:`adder.app` — там же порядок."""

import hashlib
import os
import threading
from contextlib import suppress
from pathlib import Path

from fastapi import (
    HTTPException,
)
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.security.utils import get_authorization_scheme_param
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from . import (
    config,
    runtime,
)
from .api_common import _token_matches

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


class PublicStaticFiles(StaticFiles):
    """StaticFiles that never serves a dotfile or anything inside a dot folder.

    web/ is a working directory too: tools leave .omc/, editors leave .swp, and
    all of it went out over the LAN with a 200.
    """

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        if any(part.startswith(".") for part in Path(path).parts):
            return "", None
        return super().lookup_path(path)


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
