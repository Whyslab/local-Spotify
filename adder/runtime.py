"""Process-wide state shared by every module: paths, logging, the task queue.

Paths live here as module attributes rather than as values imported into each
consumer. Every consumer reads ``runtime.DB_PATH`` at call time, so a test that
points them at a temporary directory redirects the whole process. Importing the
value instead would leave each module holding its own private copy of the real
path, and the redirect would silently fail to apply.
"""

import logging
import os
import queue
import threading
import time
import unicodedata
from pathlib import Path

from .config import TMP_TTL_HOURS

PROJECT = Path(__file__).resolve().parent
TMP_DIR = PROJECT / "tmp"
DB_PATH = PROJECT / "adder.db"
# Журнал всех действий (adder/journal.py): свой файл, живёт 90 дней.
JOURNAL_PATH = PROJECT / "journal.db"
# Deleted tracks land here rather than being unlinked, so a mistaken tap on a
# phone stays recoverable. It sits at the repository root, not under adder/,
# which is why the systemd unit needs its own ReadWritePaths entry for it.
TRASH_DIR = PROJECT.parent / "trash"
# Треки не из фонотеки, скачанные для умного перемешивания. Временные: живут
# 30 дней после последнего прослушивания, в фонотеку попадают только по кнопке.
OUTSIDE_DIR = PROJECT / "outside-cache"
# Уменьшенные обложки треков для списков: полноразмерные весили до 7 МБ при
# показе в 34 пикселя, и первые двести строк фонотеки тянули 81 МБ.
THUMB_DIR = PROJECT / "thumb-cache"
# Связки перехода «как диджей» (adder/transitions.py): кэш, его можно удалить.
TRANSITIONS_DIR = PROJECT / "transitions"
# Картинки из Deezer — обложки «Нового для вас» и фото артистов. Временный
# кэш, чистится сам (adder/webcovers.py).
WEB_COVERS_DIR = PROJECT / "web-covers"
# Своя шапка артиста, поставленная вместо фото из Deezer. Это не кэш: её
# выбрал человек, и пропасть сама она не должна.
ARTIST_PHOTOS_DIR = PROJECT / "artist-photos"
# «Артист целиком»: выбранные треки, ждущие поиска на YouTube. На диске —
# чтобы перезапуск службы посреди работы её не терял (adder/discography.py).
ARTIST_IMPORT_FILE = PROJECT / "artist-import.json"
# Новые релизы артистов фонотеки: пишет ночной проход (adder/releases.py),
# читает главная.
NEW_RELEASES_FILE = PROJECT / "new-releases.json"
# Подборка недели (adder/weekly.py): собирает ночной проход, читает главная.
WEEKLY_FILE = PROJECT / "weekly.json"
# Одинаковые песни фонотеки, о которых сказано «оставить все» (adder/duplicates.py).
DUPLICATES_DISMISSED_FILE = PROJECT / "duplicates-dismissed.json"
# yt-dlp keeps player data here and Deno its compiled scripts (both honour
# XDG_CACHE_HOME). Their default, ~/.cache, is read-only under the systemd
# unit's ProtectHome=read-only, so each call started from scratch.
CACHE_DIR = PROJECT / "cache"

TMP_TTL_SECONDS = TMP_TTL_HOURS * 3600

TASK_QUEUE: queue.Queue = queue.Queue()
# Guards the duplicate check and the final move together, so two workers cannot
# both accept identical audio.
FILE_LOCK = threading.Lock()
# URLs currently being processed, to keep a resubmission from queueing twice.
PROCESSING_URLS: set = set()

shutdown_event = threading.Event()
active_workers: list = []

# Monotonic time before which no yt-dlp call may start: set when YouTube
# rate-limits us, so the other workers stop hammering it too.
_yt_pause_until = 0.0
_yt_pause_lock = threading.Lock()


def pause_youtube(seconds: float) -> None:
    """Hold every yt-dlp call for at least ``seconds`` from now."""
    global _yt_pause_until
    with _yt_pause_lock:
        _yt_pause_until = max(_yt_pause_until, time.monotonic() + seconds)


def youtube_pause_left() -> float:
    with _yt_pause_lock:
        return max(0.0, _yt_pause_until - time.monotonic())


class ShutdownRequested(Exception):
    """Raised when a task is interrupted because the service is shutting down."""


# Всё, на чём текст разрывается на строки: управляющие символы (Cc — в их
# числе \n, \r, \x85) и разделители строк и абзацев Юникода (U+2028,
# U+2029). str.splitlines() режет по каждому из них, а внешние плееры (так читал
# и Navidrome) — только по \n, и одна строка .m3u превращалась у нас в две. Неразрывный пробел,
# склейки эмодзи и новые эмодзи — не из них: их не трогаем.
_BREAKING = ("Cc", "Zl", "Zp")


def breaks_lines(ch: str) -> bool:
    return unicodedata.category(ch) in _BREAKING


def one_line(text: str) -> str:
    """Текст для журнала: такие символы — экранированными (\n, \u2028),
    чтобы строка из тегов или со страницы не дописала в журнал строку,
    похожую на строку самой службы."""
    return "".join(repr(ch)[1:-1] if breaks_lines(ch) else ch for ch in text)


class TaskIdFormatter(logging.Formatter):
    """Formatter that tolerates log records without task_id, and keeps every
    message on one line: titles from tags reach the journal in many places
    (lyrics, outside tracks), and escaping each call site missed some. The
    traceback, appended after the message, keeps its own lines."""

    def format(self, record):
        if not hasattr(record, "task_id"):
            record.task_id = "-"
        message = record.getMessage()
        safe = one_line(message)
        if safe != message:
            record = logging.makeLogRecord(record.__dict__)
            record.msg, record.args = safe, None
        return super().format(record)


# Уровень в строке не для красоты: журнал службы — это сотни тысяч строк
# доступа в сутки, и systemd раздаёт им всем один приоритет info, потому
# что они приходят через stdout. Без имени уровня предупреждение о сбое
# нельзя ни найти глазами, ни отфильтровать.
_LOG_FORMAT = "[%(asctime)s] [%(levelname)s] [task=%(task_id)s] %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def configure_logging() -> None:
    """Install the tolerant formatter on the root handlers.

    Third-party libraries (httpx, uvicorn) log without a task_id; without this
    the format string above would raise KeyError on their records.
    """
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(TaskIdFormatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))


configure_logging()


# Имена переменных окружения, в которых лежат секреты службы (API_TOKEN,
# LISTENBRAINZ_TOKEN, ...). Дочерним программам — yt-dlp, ffmpeg — они не нужны.
_SECRET_MARKERS = ("TOKEN", "SECRET", "KEY", "PASSWORD")


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Окружение для дочернего процесса: своё, без секретов.

    Каждый запуск внешней программы берёт окружение отсюда, а не из
    ``os.environ``: yt-dlp гонит чужие плагины и сайты, ему токены службы ни к
    чему. PATH, HOME, LANG, прокси и прочее остаётся.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if not any(marker in name.upper() for marker in _SECRET_MARKERS)
    }
    if extra:
        env.update(extra)
    return env


def under_test() -> bool:
    """True while a pytest run is in progress."""
    return "PYTEST_CURRENT_TEST" in os.environ


def guard_real_library(library: Path, operation: str) -> None:
    """Refuse destructive work against a library that looks like the real one.

    The test fixtures redirect the library to a temporary directory. If a
    refactor ever breaks that redirect, the tests would keep passing while
    quietly moving the user's actual music into trash/. Failing loudly here is
    the difference between a red test run and a silent data loss.
    """
    if not under_test():
        return
    default = Path.home() / "Music" / "Normalized Library"
    if library.resolve() == default.resolve():
        raise RuntimeError(
            f"Refusing to {operation} against the real library at {library} during a test run. "
            "A fixture is no longer redirecting adder.config.LIBRARY."
        )
