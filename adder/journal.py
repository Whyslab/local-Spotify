"""Журнал всех действий: каждое нажатие в плеере, каждый запрос к службе и
каждое сообщение самой службы — одной таблицей с отметкой времени.

Зачем отдельно от журнала systemd: там строки доступа без длительности и без
того, что делал человек на странице, а прослушивания (``plays``) — только
итог трека. Разбор «нажал дальше, а играет прежний» требует видеть подряд:
нажатие → запросы страницы → ответы службы → события звука.

Хранится в своём файле (``runtime.JOURNAL_PATH``), не в ``adder.db``: запись
идёт постоянно, а основной базе хватает своих писателей. Живёт
``KEEP_DAYS`` дней, история прослушиваний — отдельно и дольше.

Запись не должна тормозить ответы: ``record`` кладёт событие в очередь,
отдельный поток пишет пачками. Сбой записи журнала — не повод ронять
запрос: такие ошибки глотаются (одна строка в журнал systemd за раз).

Читать: ``scripts/journal.py`` (по времени, источнику, треку, словам) или
``GET /api/events``.
"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qsl

from . import runtime

logger = logging.getLogger(__name__)

KEEP_DAYS = 90
# Поток пишет раз в FLUSH_SECONDS или как только набралось BATCH событий.
FLUSH_SECONDS = 1.0
BATCH = 500
# Очередь не растёт без конца, если диск встал: лишнее теряется, а не съедает память.
MAX_PENDING = 50_000
PRUNE_EVERY_SECONDS = 6 * 3600
DETAIL_MAX = 4000

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,          -- время события, секунды Unix (у страницы — её часы)
    got REAL NOT NULL,         -- когда служба его получила
    src TEXT NOT NULL,         -- ui | http | log
    action TEXT NOT NULL,      -- что случилось: «click», «next», «GET /api/…», имя модуля
    device TEXT,               -- устройство (id из localStorage страницы)
    track TEXT,                -- путь трека, если событие о треке
    level TEXT,                -- для log: INFO/WARNING/ERROR
    status INTEGER,            -- для http: код ответа
    ms REAL,                   -- для http: сколько служба думала до ответа
    detail TEXT,               -- остальное: JSON или текст
    uid TEXT                   -- у событий страницы: устройство + номер (повтор не пишется)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_uid ON events(uid) WHERE uid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_src_ts ON events(src, ts);
CREATE INDEX IF NOT EXISTS idx_events_track ON events(track) WHERE track IS NOT NULL;
"""

_COLUMNS = (
    "ts",
    "got",
    "src",
    "action",
    "device",
    "track",
    "level",
    "status",
    "ms",
    "detail",
    "uid",
)
# OR IGNORE: страница после перезагрузки досылает сохранённое, часть которого
# уже дошла запросом при уходе (ревью 02.12.2026) — повтор по uid пропускается.
_INSERT = (
    f"INSERT OR IGNORE INTO events({','.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})"
)

_pending: queue.SimpleQueue = queue.SimpleQueue()
_pending_count = 0
_count_lock = threading.Lock()
_write_lock = threading.Lock()
_thread: threading.Thread | None = None
_thread_lock = threading.Lock()
_last_prune = 0.0
_last_error = 0.0
_dropped = 0
_schema_done: set[str] = set()
# Путь, под которым живёт настоящий журнал: тесты, забывшие подменить
# JOURNAL_PATH, не должны писать в него (фоновый поток переживает тест).
_REAL_PATH = runtime.JOURNAL_PATH


def _clip(value: Any, limit: int = DETAIL_MAX) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
        except (TypeError, ValueError):
            value = str(value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def record(
    src: str,
    action: str,
    *,
    ts: float | None = None,
    device: str | None = None,
    track: str | None = None,
    level: str | None = None,
    status: int | None = None,
    ms: float | None = None,
    detail: Any = None,
    uid: str | None = None,
) -> None:
    """Положить событие в очередь на запись. Никогда не бросает."""
    global _pending_count, _dropped
    try:
        now = time.time()
        with _count_lock:
            if _pending_count >= MAX_PENDING:
                _dropped += 1
                return
            _pending_count += 1
        _pending.put(
            (
                float(ts) if ts is not None else now,
                now,
                src[:16],
                (action or "?")[:200],
                (device or None) and device[:64],
                (track or None) and track[:1000],
                level,
                status,
                None if ms is None else round(float(ms), 1),
                _clip(detail),
                (uid or None) and uid[:160],
            )
        )
        _ensure_thread()
    except Exception:  # noqa: BLE001 — журнал не роняет того, кто пишет
        pass


def _ensure_thread() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _thread_lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, name="journal", daemon=True)
        _thread.start()


def _loop() -> None:
    while True:
        time.sleep(FLUSH_SECONDS)
        flush()


def _connect() -> sqlite3.Connection:
    path = runtime.JOURNAL_PATH
    con = sqlite3.connect(path, timeout=10)
    con.execute("PRAGMA synchronous=NORMAL")
    # Схема и WAL — раз на файл за жизнь процесса, а не каждую секунду.
    if str(path) not in _schema_done:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        _schema_done.add(str(path))
    return con


def flush() -> int:
    """Записать всё, что ждёт в очереди. Возвращает число записанных."""
    global _pending_count, _last_prune, _last_error, _dropped
    with _write_lock:
        rows = []
        while True:
            try:
                rows.append(_pending.get_nowait())
            except queue.Empty:
                break
        if not rows:
            return 0
        with _count_lock:
            _pending_count = max(0, _pending_count - len(rows))
        # Под pytest настоящий журнал не пишется никогда: фоновый поток и
        # сервер тестов страницы переживают тест, и PYTEST_CURRENT_TEST тогда
        # уже нет (ревью 02.12.2026: 142 тестовых события в журнале копии).
        if runtime.JOURNAL_PATH == _REAL_PATH and (runtime.under_test() or "pytest" in sys.modules):
            return 0
        try:
            con = _connect()
            try:
                with con:
                    con.executemany(
                        _INSERT,
                        rows,
                    )
                now = time.time()
                if now - _last_prune > PRUNE_EVERY_SECONDS:
                    _last_prune = now
                    with con:
                        con.execute("DELETE FROM events WHERE ts < ?", (now - KEEP_DAYS * 86400,))
            finally:
                con.close()
            return len(rows)
        except Exception as error:  # noqa: BLE001
            # Пачка не теряется: назад в очередь, пока в ней есть место.
            with _count_lock:
                room = max(0, MAX_PENDING - _pending_count)
                _pending_count += min(room, len(rows))
                _dropped += max(0, len(rows) - room)
            for row in rows[:room]:
                _pending.put(row)
            now = time.time()
            if now - _last_error > 300:
                _last_error = now
                # Не через logger: обработчик журнала поймал бы это и пошёл по кругу.
                print(f"journal: write failed: {error}", flush=True)
            return 0


def query(
    since: float | None = None,
    until: float | None = None,
    src: list[str] | None = None,
    text: str = "",
    track: str = "",
    device: str = "",
    limit: int = 1000,
    newest_first: bool = False,
) -> list[dict]:
    """События по условиям. ``text`` ищется в action и detail."""
    flush()
    where: list[str] = []
    args: list[Any] = []
    if since is not None:
        where.append("ts >= ?")
        args.append(since)
    if until is not None:
        where.append("ts <= ?")
        args.append(until)
    if src:
        where.append(f"src IN ({','.join('?' * len(src))})")
        args.extend(src)
    if text:
        where.append("(action LIKE ? OR detail LIKE ?)")
        args.extend([f"%{text}%", f"%{text}%"])
    if track:
        where.append("track LIKE ?")
        args.append(f"%{track}%")
    if device:
        where.append("device LIKE ?")
        args.append(f"{device}%")
    sql = "SELECT * FROM events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY ts {'DESC' if newest_first else 'ASC'}, id LIMIT ?"
    args.append(max(1, min(int(limit), 20000)))
    if not runtime.JOURNAL_PATH.exists():
        return []
    con = sqlite3.connect(f"file:{runtime.JOURNAL_PATH}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def stats() -> dict:
    with _count_lock:
        pending = _pending_count
    return {"pending": pending, "dropped": _dropped, "path": str(runtime.JOURNAL_PATH)}


# ---------------------------------------------------------------------------
# Сообщения самой службы
# ---------------------------------------------------------------------------

# Строки доступа uvicorn — нет: каждый запрос пишет промежуточный слой
# (с длительностью и без подписи ссылки). Свои сообщения журнала — тоже нет.
_SKIP_LOGGERS = ("uvicorn.access", __name__)


class JournalHandler(logging.Handler):
    """Каждое сообщение службы (INFO и выше) — в журнал действий."""

    def emit(self, rec: logging.LogRecord) -> None:
        if rec.name.startswith(_SKIP_LOGGERS):
            return
        try:
            message = rec.getMessage()
            if rec.exc_info and rec.exc_info[1] is not None:
                message += f" | {type(rec.exc_info[1]).__name__}: {rec.exc_info[1]}"
            task = getattr(rec, "task_id", None)
            record(
                "log",
                rec.name,
                ts=rec.created,
                level=rec.levelname,
                detail=message if task in (None, "-") else f"[{task}] {message}",
            )
        except Exception:  # noqa: BLE001
            pass


_handler: JournalHandler | None = None


def install() -> None:
    """Подключить журнал к сообщениям службы (один раз на процесс)."""
    global _handler
    if _handler is not None:
        return
    _handler = JournalHandler(level=logging.INFO)
    logging.getLogger().addHandler(_handler)


# ---------------------------------------------------------------------------
# Каждый запрос
# ---------------------------------------------------------------------------

# Части адреса, которые в журнал не идут: подпись ссылки на звук и ключ.
_SECRET_PARAMS = {"sig", "token", "key", "exp", "expires"}
# Удачные опросы сторожа — каждые 10 с, ничего не говорят (как _QuietHealth).
_QUIET_PATHS = {"/health"}
# «Играю, всё так же» раз в 10 с: 16 500 строк за 17 дней — чаще всего в журнале
# (ревью 20.12, п. 31). Сами нажатия и смены треков страница пишет в /api/events.
_QUIET_REQUESTS = {("PUT", "/api/now")}
# Сама отправка журнала страницей — её содержимое и так в журнале.
_SELF_PATHS = {"/api/events"}


def _clean_query(raw: bytes) -> tuple[str, str | None]:
    """Строка запроса без секретов (читаемая, не %-кодированная) и трек из ``path=``."""
    if not raw:
        return "", None
    try:
        pairs = parse_qsl(raw.decode("latin-1"), keep_blank_values=True, encoding="utf-8")
    except ValueError:
        return "", None
    track = next((v for k, v in pairs if k == "path"), None)
    kept = "&".join(
        f"{k}={'…' if k.lower() in _SECRET_PARAMS else v}" for k, v in pairs if k != "path"
    )
    return kept, track


class RequestJournal:
    """Промежуточный слой ASGI: каждый HTTP-запрос — строка журнала.

    Время — до начала ответа (сколько служба думала); у потоков звука ещё
    и сколько байт ушло. Устройство — заголовок ``X-Device`` страницы.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        path = scope.get("path", "")
        if path in _SELF_PATHS:
            return await self.inner(scope, receive, send)
        started = time.monotonic()
        wall = time.time()
        state = {"status": 0, "ms": None, "bytes": 0}

        async def sending(message):
            if message["type"] == "http.response.start":
                state["status"] = message.get("status", 0)
                state["ms"] = (time.monotonic() - started) * 1000
            elif message["type"] == "http.response.body":
                state["bytes"] += len(message.get("body", b""))
            await send(message)

        error = None
        try:
            await self.inner(scope, receive, sending)
        except Exception as exc:  # noqa: BLE001 — записать и бросить дальше
            error = exc
            raise
        finally:
            status = state["status"] or (500 if error else 0)
            quiet = path in _QUIET_PATHS or (scope.get("method"), path) in _QUIET_REQUESTS
            if not (quiet and 200 <= status < 300):
                headers = dict(scope.get("headers") or [])
                device = headers.get(b"x-device", b"").decode("latin-1", "replace")[:64]
                query_text, track = _clean_query(scope.get("query_string", b""))
                detail: dict[str, Any] = {}
                if query_text:
                    detail["q"] = query_text
                if state["bytes"]:
                    detail["bytes"] = state["bytes"]
                total = (time.monotonic() - started) * 1000
                if state["ms"] is not None and total - state["ms"] > 50:
                    detail["total_ms"] = round(total)
                if error is not None:
                    detail["error"] = f"{type(error).__name__}: {error}"
                client = scope.get("client")
                if client:
                    detail["ip"] = client[0]
                record(
                    "http",
                    f"{scope.get('method', '?')} {path}",
                    ts=wall,
                    device=device or None,
                    track=track,
                    status=status,
                    ms=state["ms"] if state["ms"] is not None else total,
                    detail=detail or None,
                )
