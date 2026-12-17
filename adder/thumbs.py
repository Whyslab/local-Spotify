"""Миниатюры обложек треков: уменьшение, кэш на диске и в памяти, заготовка.

Миниатюра лежит в ``runtime.THUMB_DIR`` под хешем самой обложки и размера —
не пути и времени изменения файла: edit_track возвращает mtime на место, и
заново найденная обложка иначе навсегда показывалась старой миниатюрой.
Заодно треки одного альбома делят одну.

Чтобы тёплый запрос не читал теги, в памяти держится соответствие «отпечаток
файла (mtime, размер, ctime) → имена его миниатюр». ctime меняет любая запись
в файл, даже та, что вернула mtime, — новая обложка даёт новый отпечаток.
"""

import hashlib
import logging
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Literal, overload

from . import ingest, library, runtime

logger = logging.getLogger("adder")

SIZES = (96, 300, 600, 1200)
# Строка списка и плитка: их заготавливаем заранее. 600 — большой плеер,
# он один на экране; 1200 — он же на экране телефона (три точки на пиксель).
PREPARED = (96, 300)
# Холодный список просил сорок миниатюр разом и запускал сорок ffmpeg.
_FFMPEG = threading.BoundedSemaphore(2)
_KNOWN: dict[str, tuple[tuple[int, int, int], dict[int, str] | None]] = {}
_KNOWN_MAX = 50_000
_LOCK = threading.Lock()
# «Миниатюры ещё нет, её делать ffmpeg»: ответ cover(..., make=False).
LATER = "later"


def nearest(size: int) -> int:
    """Ближайший из размеров SIZES: иначе кэш рос бы на каждый пиксель."""
    return next((s for s in SIZES if s >= size), SIZES[-1])


def _key(art: bytes, size: int) -> str:
    digest = hashlib.sha1(art)
    digest.update(f"|{size}".encode())
    return digest.hexdigest()


def shrink(art: tuple[bytes, str], size: int) -> tuple[bytes, str]:
    """Обложка, уменьшенная до ``size`` по большей стороне, в JPEG.

    ffmpeg — не новая зависимость: без него служба не принимает ни одного
    файла. Не вышло уменьшить — отдаём как есть.
    """
    cached = runtime.THUMB_DIR / f"{_key(art[0], size)}.jpg"
    if cached.is_file():
        return cached.read_bytes(), "image/jpeg"
    with _FFMPEG:
        # Пока ждали очереди, ту же миниатюру мог сделать соседний запрос.
        if cached.is_file():
            return cached.read_bytes(), "image/jpeg"
        try:
            done = subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-f", "image2pipe", "-i", "pipe:0",
                    # Не больше самой картинки: растянутая весит больше, а чётче не станет.
                    "-vf", f"scale='min({size},iw)':'min({size},ih)'"
                           ":force_original_aspect_ratio=decrease",
                    "-frames:v", "1", "-q:v", "4", "-f", "mjpeg", "pipe:1",
                ],
                input=art[0],
                capture_output=True,
                timeout=15,
                env=runtime.child_env(),
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            return art
    if done.returncode != 0 or not done.stdout:
        return art
    runtime.THUMB_DIR.mkdir(parents=True, exist_ok=True)
    ingest.write_atomic(cached, done.stdout)
    return done.stdout, "image/jpeg"


def _stamp(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_mtime_ns, st.st_size, st.st_ctime_ns


def version(path: Path) -> str | None:
    """Версия файла для ссылки на обложку: та же строка, что ``stamp`` в индексе.

    Меняется при любой записи в файл, в том числе при новой обложке, — ссылка
    с этой версией никогда не покажет другую картинку, и её можно кэшировать
    навсегда. None — файла уже нет.
    """
    try:
        return "-".join(f"{n:x}" for n in _stamp(path))
    except OSError:
        return None


@overload
def cover(path: Path, size: int, make: Literal[True] = True) -> tuple[bytes, str] | None: ...
@overload
def cover(path: Path, size: int, make: Literal[False]) -> tuple[bytes, str] | str | None: ...
def cover(path: Path, size: int, make: bool = True) -> tuple[bytes, str] | str | None:
    """Обложка трека: ``size`` > 0 — миниатюра, 0 — как в файле; None — её нет.

    ``make=False`` — только готовая миниатюра: если её надо делать, ответ
    LATER, а не ожидание ffmpeg (пачка обложек экрана не ждёт одну холодную).
    """
    if size <= 0:
        return library.embedded_cover(path)
    size = nearest(size)
    try:
        stamp = _stamp(path)
    except OSError:
        return None  # удалён, пока шёл запрос: обложки нет, как и было до отпечатка
    with _LOCK:
        known = _KNOWN.get(str(path))
    if known and known[0] == stamp:
        if known[1] is None:
            return None
        with suppress(OSError):
            return (runtime.THUMB_DIR / f"{known[1][size]}.jpg").read_bytes(), "image/jpeg"
    # Отпечаток снят до чтения: если файл перепишут, пока его читаем, сохранённый
    # окажется старым, и следующий запрос прочтёт файл заново.
    art = library.embedded_cover(path)
    names = {s: _key(art[0], s) for s in SIZES} if art else None
    with _LOCK:
        if len(_KNOWN) >= _KNOWN_MAX:
            _KNOWN.clear()
        _KNOWN[str(path)] = (stamp, names)
    if art is None:
        return None
    if not make:
        cached = runtime.THUMB_DIR / f"{_key(art[0], size)}.jpg"
        try:
            return cached.read_bytes(), "image/jpeg"
        except OSError:
            return LATER
    return shrink(art, size)


# Миниатюра под хешем картинки: замена обложки оставляла старые навсегда
# (94 МБ на 24.11.2026). Живые читаются каждую ночь (prepare_library) и при
# показе — atime (relatime: раз в сутки) у них свежий. Удалённая по ошибке
# просто сделается заново при следующем показе.
THUMB_KEEP_DAYS = 90


def prune(now: float | None = None) -> int:
    """Удалить миниатюры, которых не читали ``THUMB_KEEP_DAYS`` дней."""
    cutoff = (time.time() if now is None else now) - THUMB_KEEP_DAYS * 24 * 3600
    removed = 0
    for file in runtime.THUMB_DIR.glob("*.jpg"):
        try:
            st = file.stat()
        except OSError:
            continue
        if max(st.st_atime, st.st_mtime) < cutoff:
            with suppress(OSError):
                file.unlink()
                removed += 1
    return removed


def prepare(path: Path) -> None:
    """Миниатюры строки и плитки — заранее, чтобы первый показ их не ждал."""
    for size in PREPARED:
        cover(path, size)


def prepare_library(root: Path) -> int:
    """Заготовить для всей фонотеки; возвращает, сколько файлов обошли."""
    count = 0
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in library.AUDIO_SUFFIXES or not path.is_file():
            continue
        try:
            prepare(path)
        except OSError as exc:
            logger.warning("Thumbnails for %s: %s", path, exc, extra={"task_id": "system"})
        count += 1
    return count
