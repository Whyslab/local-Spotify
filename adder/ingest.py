"""Turning a source into a library track: naming, downloading, tagging, filing.

The pipeline is split in two on purpose. ``download_to_temp`` is the part that
knows about YouTube; ``ingest_temp_file`` is the part that knows about the
library. Importing a file from disk reuses the second half untouched, which is
what keeps "nothing enters the library unchecked" true for every source rather
than only for links.
"""

import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import mutagen
import requests
from fastapi import HTTPException
from mutagen.mp4 import MP4, MP4Cover

from . import config, db, enrich, library, loudness, runtime

logger = logging.getLogger(__name__)


# Linux allows 255 bytes per path component. Leave room for " (12).m4a".
MAX_NAME_BYTES = 200


def sanitize_filename(name: str) -> str:
    if not name:
        return "Unknown"
    name = re.sub(r"[\[\]'\"]", "", str(name))
    name = re.sub(r'[\\/*?:"<>|]', "", name)
    # Управляющие символы из тегов и ведущие точки: «..» уводил бы из папки,
    # «.m4a» становился скрытым файлом без имени.
    name = "".join(ch for ch in name if not runtime.breaks_lines(ch))
    name = name.strip().lstrip(".").strip()
    # Длинное имя из эмодзи или кириллицы не влезало в 255 байт и роняло
    # задачу с «File name too long». Режем по границе символа.
    encoded = name.encode("utf-8")
    if len(encoded) > MAX_NAME_BYTES:
        name = encoded[:MAX_NAME_BYTES].decode("utf-8", errors="ignore").strip()
    return name or "Unknown"


JUNK = [
    r"official\s+(music\s+)?(video|audio|lyric\s+video|clip)",
    r"official\s+(video|audio)",
    r"(lyric(s)?\s+video|visuali[sz]er|music\s+video)",
    r"премьера(\s+(трека|клипа))?",
    r"текст\s+песни",
    # «(текст)», «[lyrics]», «(audio)», «(клип)» — пометки ролика, а не названия.
    r"[(\[]\s*(текст|lyrics|audio|клип|clip)\s*[)\]]",
    # «Song + lyrics», «Песня - текст» в конце: ролик с текстом на экране.
    # Только через «+» или тире — «Мой текст» может быть названием песни.
    r"\s*(\+|\s[-–—|])\s*(текст|lyrics)\s*$",
]

# Version keywords that should be preserved in metadata (Problem #13)
_VERSION = r"(live|remix|acoustic|radio\s+edit|remastered|deluxe|explicit|clean)"
# Only where a version marker actually sits: in brackets, or after a dash at
# the end ("Song - Remastered 2011"). A bare word anywhere used to be removed
# too, so "Live Forever" was filed as "Forever" and "Clean Up" as "Up".
VERSION_KEYWORDS = [
    rf"\({_VERSION}\b[^)]*\)",
    rf"\[{_VERSION}\b[^\]]*\]",
    rf"\s[-–—]\s*{_VERSION}\b[^()\[\]]*$",
]


def clean_title(s: str, for_filename: bool = True) -> str:
    """Clean YouTube title for filesystem or metadata use."""

    for pattern in JUNK:
        s = re.sub(pattern, " ", s, flags=re.IGNORECASE)

    # Remove empty brackets left behind after junk removal.
    # Example: "Get Lucky (Official Video)" -> "Get Lucky".
    s = re.sub(r"\(\s*\)", " ", s)
    s = re.sub(r"\[\s*\]", " ", s)

    # For filenames, remove version information.
    # Metadata keeps version information such as "(Live)".
    if for_filename:
        for pattern in VERSION_KEYWORDS:
            s = re.sub(pattern, " ", s, flags=re.IGNORECASE)

        # Version removal can leave empty brackets.
        s = re.sub(r"\(\s*\)", " ", s)
        s = re.sub(r"\[\s*\]", " ", s)

    # Collapse whitespace.
    s = re.sub(r"\s{2,}", " ", s)

    # Only strip separators from the outside.
    # Do NOT strip parentheses/brackets because they can be meaningful
    # metadata, e.g. "Song (Live)".
    s = s.strip(" -–—|_,:")

    return s or "Unknown"


def channel_artist(uploader: str) -> str:
    """The artist behind a channel name, as far as the name itself tells.

    YouTube's auto-generated channels are "<Artist> - Topic" and label-run
    ones "<Artist>VEVO"; used verbatim, those became the artist folder and
    the Deezer query, which then found nothing. Camel case is left alone:
    "TaylorSwift" could be split, "McFly" could not.
    """
    name = re.sub(r"\s+-\s+topic$", "", uploader.strip(), flags=re.IGNORECASE)
    name = re.sub(r"\s*vevo$", "", name, flags=re.IGNORECASE)
    return name.strip()


# "Artist - Title", and the same with an en or em dash: YouTube titles and
# file names use all three. Only a dash with spaces round it; the one in
# "T-Fest" is part of the name.
ARTIST_TITLE_DASH = re.compile(r"\s[-–—]\s")
# The same dash with a space on one side only: «Михаил Круг- Кольщик» (iPhone
# test 24.10). Read only when it is the one dash of its kind in the title; a
# dash inside a name («AC-DC») has no space next to it.
ARTIST_TITLE_LOOSE_DASH = re.compile(r"(?<=\w)[-–—]\s|\s[-–—](?=\w)")
# What follows a one-sided dash in a title that is not «Artist- Title».
VERSION_AFTER_DASH = re.compile(
    r"(?:(?:re)?mix|edit|version|live|acoustic|instrumental|remaster|cover|slowed|sped"
    r"|ремикс|кавер|версия|акустика|минус)\b",
    re.IGNORECASE,
)


def _plausible_side(text: str) -> bool:
    """Long enough to be a name: «Re- Up», «Что- то», «2020- 2021» are not."""
    text = text.strip()
    return bool(re.search(r"[^\W\d_]", text)) and (len(text) > 3 or " " in text)


def title_dash(title: str) -> tuple[re.Match | None, bool]:
    """The dash between artist and title, and whether it is only a guess.

    « - » with spaces on both sides is taken as it is. A one-sided one
    («Михаил Круг- Кольщик») is a guess: only when it is the one dash of its
    kind and both sides look like names.
    """
    split = ARTIST_TITLE_DASH.search(title)
    if split:
        return split, False
    loose = list(ARTIST_TITLE_LOOSE_DASH.finditer(title))
    if len(loose) != 1:
        return None, False
    left, right = title[: loose[0].start()], title[loose[0].end() :]
    if not (_plausible_side(left) and _plausible_side(right)) or VERSION_AFTER_DASH.match(
        right.strip()
    ):
        return None, False
    return loose[0], True


def names_doubt(meta: dict) -> str:
    """Why the artist in split_artist_title(meta) may be wrong; "" when it is not in doubt."""
    if meta.get("artist") or meta.get("creator"):
        return ""
    split, guessed = title_dash(meta.get("track") or meta.get("title") or "Unknown")
    if guessed:
        return "Исполнитель и название разделены наугад"
    if split:
        return ""
    if channel_artist(meta.get("uploader") or ""):
        return "Исполнитель — название канала YouTube"
    return "Исполнитель неизвестен"


def split_artist_title(meta: dict):
    artist = meta.get("artist") or meta.get("creator") or ""
    title = meta.get("track") or meta.get("title") or "Unknown"
    # A missed split left the channel as the artist.
    split = title_dash(title)[0] if not artist else None
    if split:
        artist, title = title[: split.start()].strip(), title[split.end() :].strip()
    elif artist and not meta.get("track"):
        # YouTube Music fills "artist" but not always "track"; the video title
        # then repeats the artist, which used to end up inside the title tag.
        prefix = re.match(rf"\s*{re.escape(artist)}\s+[-–—]\s+", title, flags=re.IGNORECASE)
        if prefix:
            title = title[prefix.end() :]
    if not artist:
        artist = channel_artist(meta.get("uploader") or "") or "Unknown Artist"

    # Problem #12: Preserve full artist metadata
    full_artist = artist.strip()

    # For filesystem, use primary artist only (safe naming)
    if not config.PRESERVE_FEAT_ARTISTS:
        # Whole words only: splitting on the bare substrings " feat" and " ft"
        # also cut names such as "Joe Feather" or "Lefty Ftw" short.
        fs_artist = re.split(
            r",|\s+(?:feat\.?|ft\.?|featuring)(?=\s)", artist, maxsplit=1, flags=re.IGNORECASE
        )[0]
    else:
        # Keep full artist string but sanitize for filesystem
        fs_artist = artist

    return (
        sanitize_filename(fs_artist),
        sanitize_filename(clean_title(title, for_filename=True)),
        full_artist,
        clean_title(title, for_filename=False),
    )


def validate_url(url: str) -> tuple[bool, str]:
    """Validate that a URL points to a supported YouTube host.

    Returns:
        (is_valid, error_message) -- the message goes to the page as is, so it
        is in Russian like the rest of the page («Invalid URL: …» was the one
        English line the iPhone test met, 24.10).
    """
    if not url or not url.strip():
        return False, "Пустая ссылка"

    url = url.strip()

    # Max length check
    if len(url) > 2048:
        return False, "Ссылка слишком длинная (больше 2048 знаков)"

    # Parse URL
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Это не похоже на ссылку"

    # Check scheme
    if parsed.scheme not in ("http", "https"):
        return False, "Это не ссылка — ссылка начинается с https://"

    # Check hostname exists
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False, "В ссылке нет адреса сайта"

    # Only YouTube URLs are supported.
    allowed_hosts = {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }

    if hostname not in allowed_hosts:
        return False, "Нужна ссылка на YouTube"

    return True, ""


def canonicalize_youtube_url(url: str) -> str:
    """Return one canonical URL for a supported YouTube video URL.

    The function normalizes different YouTube URL forms to:

        https://www.youtube.com/watch?v=VIDEO_ID

    It intentionally does not verify whether the video actually exists.
    That is the responsibility of yt-dlp during task processing.
    """
    from urllib.parse import parse_qs

    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower().rstrip(".")

    if hostname in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    }:
        # Shorts, live replays and embeds are ordinary videos under another
        # path; they were refused with "must use /watch" before.
        other_form = re.fullmatch(r"/(?:shorts|live|embed|v)/([^/]+)/?", parsed.path)
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [None])[0]
        elif other_form:
            video_id = other_form.group(1)
        else:
            raise ValueError("YouTube URL must use /watch?v=VIDEO_ID")

    elif hostname in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.lstrip("/").split("/", 1)[0]

    else:
        raise ValueError("URL must be a YouTube URL")

    if not video_id:
        raise ValueError("YouTube URL is missing video ID")

    # YouTube video IDs use URL-safe characters. We keep this check
    # deliberately independent of yt-dlp/existence validation so unit
    # tests can use synthetic IDs such as "abc123".
    if not re.fullmatch(r"[A-Za-z0-9_-]+", video_id):
        raise ValueError("Invalid YouTube video ID")

    return f"https://www.youtube.com/watch?v={video_id}"


# ---------------------------------------------------------------------------
# «Заменить по ссылке»: отметка времени, главы альбомного ролика, выбор
# ---------------------------------------------------------------------------

_TIME_PART = re.compile(r"(\d+)([hms])")


def link_time(url: str) -> float | None:
    """Отметка времени из ссылки YouTube (``t=95``, ``t=1m35s``, ``start=95``,
    ``#t=95``) в секундах, или None.

    canonicalize_youtube_url её выбрасывает, а у альбомного ролика она и есть
    указание, какой трек нужен (18.11.2026: Cristoforo Colombo).
    """
    from urllib.parse import parse_qs

    parsed = urlparse((url or "").strip())
    found = parse_qs(parsed.query).get("t") or parse_qs(parsed.query).get("start")
    if not found and parsed.fragment:
        found = parse_qs(parsed.fragment).get("t")
    if not found:
        return None
    raw = found[0].strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?s?", raw):
        return float(raw.rstrip("s"))
    parts = _TIME_PART.findall(raw)
    if not parts or "".join(n + u for n, u in parts) != raw:
        return None
    scale = {"h": 3600, "m": 60, "s": 1}
    return float(sum(int(n) * scale[u] for n, u in parts))


def chapters(meta: dict) -> list[dict]:
    """Главы ролика (yt-dlp ``-J``): [{title, start, end}], по порядку."""
    out = []
    for item in meta.get("chapters") or []:
        try:
            start, end = float(item["start_time"]), float(item["end_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            out.append({"title": str(item.get("title") or "").strip(), "start": start, "end": end})
    return sorted(out, key=lambda c: c["start"])


def pick_chapter(found: list[dict], at: float | None, title: str = "") -> dict | None:
    """Глава, на которую указывает время ``at``, а без него — глава с тем же
    названием, что у заменяемого трека; None — ни того, ни другого."""
    if at is not None:
        for chapter in found:
            if chapter["start"] <= at < chapter["end"]:
                return chapter
        return None
    want = enrich.normalize(title) if title else ""
    if not want:
        return None
    same = [c for c in found if enrich.normalize(c["title"]) == want]
    if not same:
        # «03. Cristoforo Colombo» — номер в начале главы не часть названия.
        same = [
            c
            for c in found
            if enrich.normalize(re.sub(r"^\s*\d{1,2}[.)\s-]+", "", c["title"])) == want
        ]
    return same[0] if len(same) == 1 else None


# Выбор, сделанный при замене, живёт в ссылке задачи (её фрагменте): задачи
# различаются по ссылке, глава альбома — не весь альбом, а перезапуск службы
# не должен этот выбор терять.
_TASK_MARK = "replace:"


def task_link(
    link: str,
    *,
    start: float | None = None,
    end: float | None = None,
    title: str = "",
    keep: bool = False,
) -> str:
    """Ссылка задачи: ``link`` плюс глава и «качать как прислано» (``keep`` —
    не подменять студийной: ссылку вставил человек)."""
    from urllib.parse import urlencode

    fields: dict[str, str] = {}
    if start is not None and end is not None:
        fields.update(start=f"{start:.3f}", end=f"{end:.3f}", title=title)
    if keep:
        fields["keep"] = "1"
    return f"{link}#{_TASK_MARK}{urlencode(fields)}" if fields else link


def split_task_link(url: str) -> tuple[str, dict]:
    """Обратно: (ссылка без фрагмента, {start, end, title, keep})."""
    from urllib.parse import parse_qs

    link, _, fragment = url.partition("#")
    if not fragment.startswith(_TASK_MARK):
        return url, {}
    raw = parse_qs(fragment[len(_TASK_MARK) :])
    opts: dict = {"keep": raw.get("keep") == ["1"]}
    try:
        start, end = float(raw["start"][0]), float(raw["end"][0])
    except (KeyError, IndexError, ValueError):
        return link, opts
    if 0 <= start < end:
        opts.update(start=start, end=end, title=(raw.get("title") or [""])[0])
    return link, opts


def task_source(url: str) -> str:
    """Какой ссылкой трек этой задачи помечен в фонотеке (тег SOURCE_URL):
    без служебного фрагмента, а у главы — с её отметкой времени."""
    link, opts = split_task_link(url)
    return f"{link}&t={int(opts['start'])}" if "start" in opts else link


def cut_section(path: Path, start: float, end: float) -> Path:
    """Оставить от скачанного только кусок [start, end) — главу альбома.

    Без перекодирования (Opus в .m4a режется по пакетам, по 20 мс). Результат
    ложится рядом под тем же именем.
    """
    partial = path.with_name(path.stem + ".cut.m4a")
    command = [
        "ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
        "-i", str(path), "-map", "0:a:0", "-vn", "-c:a", "copy",
        "-movflags", "+faststart", "-f", "mp4", str(partial),
    ]  # fmt: skip
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=REMUX_TIMEOUT, env=runtime.child_env()
        )
    except (OSError, subprocess.SubprocessError) as exc:
        partial.unlink(missing_ok=True)
        raise RuntimeError("Download failed: could not cut the chapter") from exc
    if done.returncode != 0 or not partial.is_file():
        partial.unlink(missing_ok=True)
        raise RuntimeError("Download failed: could not cut the chapter")
    target = path.with_suffix(".m4a")
    partial.replace(target)
    if path != target:
        path.unlink(missing_ok=True)
    return target


def ytdlp_env() -> dict[str, str]:
    """The environment for yt-dlp: its own and Deno's cache in a writable place."""
    runtime.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return runtime.child_env({"XDG_CACHE_HOME": str(runtime.CACHE_DIR)})


def run_yt_dlp(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run yt-dlp with timeout and shutdown-aware subprocess handling.

    The subprocess is placed in its own process group so that yt-dlp and
    children such as ffmpeg can be terminated together during shutdown.

    stdout and stderr are drained continuously in non-blocking mode to
    prevent pipe-buffer deadlocks when yt-dlp produces a large amount
    of output.
    """
    import selectors

    # YouTube rate-limited an earlier call: wait it out here, before the
    # timeout starts counting, and give way at once to a shutdown.
    left = runtime.youtube_pause_left()
    if left and runtime.shutdown_event.wait(left):
        raise runtime.ShutdownRequested()

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        start_new_session=True,
        env=ytdlp_env(),
    )

    selector = selectors.DefaultSelector()

    if process.stdout is not None:
        os.set_blocking(process.stdout.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")

    if process.stderr is not None:
        os.set_blocking(process.stderr.fileno(), False)
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    start_time = time.monotonic()

    def terminate_process() -> None:
        """Terminate the entire yt-dlp process group."""
        if process.poll() is not None:
            return

        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return

        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    def drain_pipes() -> None:
        """Drain all currently available data without blocking."""
        for key in list(selector.get_map().values()):
            stream = key.fileobj

            while True:
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    break
                except OSError:
                    with suppress(Exception):
                        selector.unregister(stream)
                    break

                if not chunk:
                    with suppress(Exception):
                        selector.unregister(stream)
                    break

                if key.data == "stdout":
                    stdout_chunks.append(chunk)
                else:
                    stderr_chunks.append(chunk)

    try:
        while True:
            events = selector.select(timeout=0.25)

            for key, _ in events:
                stream = key.fileobj

                while True:
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        break
                    except OSError:
                        with suppress(Exception):
                            selector.unregister(stream)
                        break

                    if not chunk:
                        with suppress(Exception):
                            selector.unregister(stream)
                        break

                    if key.data == "stdout":
                        stdout_chunks.append(chunk)
                    else:
                        stderr_chunks.append(chunk)

            if process.poll() is not None:
                drain_pipes()

                # systemd sends SIGTERM to the whole service cgroup, so
                # yt-dlp may be terminated before the worker observes
                # runtime.shutdown_event itself. Treat that subprocess termination
                # as an intentional shutdown, not as a task failure.
                if runtime.shutdown_event.is_set():
                    raise runtime.ShutdownRequested()

                break

            if runtime.shutdown_event.is_set():
                logger.info(
                    "Stopping yt-dlp subprocess due to shutdown",
                    extra={"task_id": "system"},
                )
                terminate_process()
                drain_pipes()
                raise runtime.ShutdownRequested()

            if time.monotonic() - start_time >= timeout:
                terminate_process()
                drain_pipes()
                raise subprocess.TimeoutExpired(cmd, timeout)

        return subprocess.CompletedProcess(
            cmd,
            process.returncode,
            b"".join(stdout_chunks).decode("utf-8", errors="replace"),
            b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        )

    except BaseException:
        terminate_process()
        raise

    finally:
        selector.close()


def ytdlp_base() -> list[str]:
    """The yt-dlp invocation every call starts from.

    The cookies belong here rather than on the download alone: YouTube applies
    its bot check to the metadata request too, and that one runs first, so a
    gated video never reaches the download step to benefit from them.
    """
    # nice goes in the command rather than on the systemd unit: yt-dlp and the
    # ffmpeg it spawns are children of this unit and inherit its priority, so
    # Nice= there would move the service as a whole and change nothing between
    # a download and a stream inside it. preexec_fn would work too, but it is
    # documented as unsafe in a threaded process, and this one is threaded.
    command = ["nice", "-n", "10", sys.executable, "-m", "yt_dlp"]
    if config.COOKIES_FROM_BROWSER:
        command += ["--cookies-from-browser", config.COOKIES_FROM_BROWSER]
    return command


# Последний ответ check_dependencies и то, по чему он получен: /health зовёт его
# раз в три секунды, а shutil.which обходит весь PATH по каждому имени.
_DEPS_CACHE: tuple[tuple, tuple, dict[str, str]] | None = None


def _stat_key(path: str) -> tuple | None:
    try:
        st = os.stat(path or ".")
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_ino)


def _path_stamp() -> tuple:
    """PATH и состояние каждой его папки: файл появился или исчез — mtime папки."""
    path = os.environ.get("PATH", "")
    return (path, *(_stat_key(folder) for folder in path.split(os.pathsep)))


def check_dependencies() -> dict[str, str]:
    """Report the external programs yt-dlp relies on that are missing from PATH.

    ffmpeg and ffprobe are required: yt-dlp needs them to extract the audio, so
    without them every task fails in post-processing. Deno is the JavaScript
    runtime yt-dlp uses by default to solve YouTube's player challenges;
    without it some videos still download, others lose formats or fail.

    Ответ помнится, пока не изменились PATH, его папки и найденные файлы
    (заменён, лишён права на запуск): программу поставили или убрали —
    следующий вызов видит это сразу, без перезапуска службы.
    """
    global _DEPS_CACHE
    stamp = _path_stamp()
    cached = _DEPS_CACHE
    if cached and cached[0] == stamp and all(_stat_key(p) == k for p, k in cached[1]):
        return dict(cached[2])
    names = ("ffmpeg", "ffprobe", "deno")
    found = {name: shutil.which(name) for name in names}
    result = {
        "ffmpeg": "ok" if found["ffmpeg"] and found["ffprobe"] else "missing",
        "js_runtime": "ok" if found["deno"] else "missing",
    }
    # За чем следить: за найденным и за любым файлом с этим именем в PATH — и
    # за неисполняемым тоже: chmod +x не меняет mtime папки, а ответ меняет.
    watched = {
        p
        for folder in os.environ.get("PATH", "").split(os.pathsep)
        for name in names
        if os.path.lexists(p := os.path.join(folder or ".", name))
    } | {p for p in found.values() if p}
    seen = tuple((p, _stat_key(p)) for p in sorted(watched))
    # Найденный путь, которого нет на диске, ничем не подтвердить — не помним.
    _DEPS_CACHE = (stamp, seen, result) if all(_stat_key(p) for p in found.values() if p) else None
    return dict(result)


def log_missing_dependencies() -> None:
    deps = check_dependencies()
    if deps["ffmpeg"] != "ok":
        logger.error(
            "ffmpeg/ffprobe not found on PATH: every download will fail. "
            "Install ffmpeg (e.g. sudo apt install ffmpeg) and restart the service.",
            extra={"task_id": "system"},
        )
    if deps["js_runtime"] != "ok":
        logger.warning(
            "Deno not found on PATH: yt-dlp needs it to solve YouTube's JavaScript "
            "challenges, so some downloads may fail. See README, Quick start.",
            extra={"task_id": "system"},
        )


def ytdlp_error(stderr: str) -> str:
    """The reason yt-dlp gave for failing, not just the tail of its output.

    yt-dlp states the cause on an ``ERROR:`` line that is often longer than
    the 300 characters kept for a task, so taking the tail of stderr kept the
    trailing FAQ links and cut off the cause itself.
    """
    errors = [line.strip() for line in stderr.splitlines() if line.strip().startswith("ERROR:")]
    if errors:
        return errors[-1]
    return stderr.strip()[-300:] or "yt-dlp failed without an error message"


class YtDlpError(RuntimeError):
    """yt-dlp завершился ошибкой; текст — строка ``ERROR:`` из его stderr.

    yt-dlp запускается отдельным процессом, его исключений здесь нет. Вместо
    них — код HTTP из той же строки: по числу класс ошибки определяется точнее,
    чем по словам вокруг (classify_exception).
    """

    def __init__(self, stderr: str):
        super().__init__(ytdlp_error(stderr))
        found = re.search(r"HTTP Error (\d{3})", str(self), re.IGNORECASE)
        self.http_status: int | None = int(found.group(1)) if found else None


def yt_meta(url: str) -> dict:
    p = run_yt_dlp(
        [*ytdlp_base(), "-J", "--no-playlist", url],
        timeout=120,
    )
    if p.returncode != 0:
        raise YtDlpError(p.stderr)
    return json.loads(p.stdout)


def check_downloadable(meta: dict) -> None:
    """Refuse live streams and over-long videos before downloading anything.

    A stream never ends, so it ran into the 10-minute download timeout and was
    then retried; a many-hour mix did the same. Both held a worker for half an
    hour to produce nothing useful as a track.
    """
    if meta.get("is_live") or meta.get("live_status") in ("is_live", "is_upcoming"):
        raise RuntimeError("Unsupported video: live streams cannot be added as tracks")
    limit = config.MAX_DURATION_MINUTES
    duration = meta.get("duration") or 0
    if limit and duration > limit * 60:
        raise RuntimeError(
            f"Unsupported video: {duration // 60} min is longer than MAX_DURATION_MINUTES={limit}"
        )


# YouTube's best audio is Opus (format 251, full band to 20 kHz). Its AAC
# stream (140) is cut off above 16 kHz, and converting Opus to AAC is a second
# lossy pass that also flattens peaks above full scale. So the best stream is
# kept exactly as YouTube sent it: "-x --audio-format best" extracts without
# re-encoding, and ensure_m4a() moves Opus into an .m4a container untouched.
AUDIO_FORMAT = "bestaudio/best"

# Codecs an .m4a (MP4) can carry as they are. Opus in MP4 plays in Firefox,
# Chromium, WebKitGTK, and Safari on iOS 17+.
M4A_COPYABLE_CODECS = {"aac", "alac", "opus"}
# Lossless audio from elsewhere stays lossless: ALAC is MP4's own.
M4A_LOSSLESS_CODECS = {"flac", "wavpack", "tta", "truehd"}
REMUX_TIMEOUT = 120


def ensure_m4a(path: Path) -> Path:
    """Put the audio of `path` into an .m4a next to it and return that file.

    The library and the smart-shuffle cache are .m4a throughout (MP4 tags,
    covers, external players), so a download that came out as .opus is moved
    into that container with its audio copied bit for bit. Lossless audio
    becomes ALAC; only a lossy codec MP4 cannot hold is converted to AAC. A
    file ffprobe rejects is returned as it is: the integrity check decodes it
    later and rejects it there.

    Failures say "Download failed" and keep ffmpeg's own words in the log:
    classify_error reads the message, and a stray "not found" from ffmpeg
    would pass for a removed video.
    """
    if path.suffix.lower() == ".m4a":
        return path
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(path),
            ],
            capture_output=True, text=True, timeout=60, env=runtime.child_env(),
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Download failed: could not inspect the downloaded audio") from exc
    # First line only, and nothing after a comma: ffprobe's output format
    # has shifted between versions, and "opus," once read as an unknown codec.
    codec = (probe.stdout.strip().splitlines() or [""])[0].split(",")[0].strip().lower()
    if probe.returncode != 0 or not codec:
        return path
    target = path.with_suffix(".m4a")
    partial = path.with_suffix(".m4a.tmp")
    if codec in M4A_COPYABLE_CODECS:
        codec_args = ["-c:a", "copy"]
    elif codec in M4A_LOSSLESS_CODECS or codec.startswith("pcm_"):
        codec_args = ["-c:a", "alac"]
    else:
        codec_args = ["-c:a", "aac", "-b:a", "256k"]
    # "-f mp4": the .m4a extension alone picks the ipod muxer, which refuses Opus.
    command = [
        "ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:a:0", "-vn",
        *codec_args, "-movflags", "+faststart", "-f", "mp4", str(partial),
    ]  # fmt: skip
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=REMUX_TIMEOUT, env=runtime.child_env()
        )
    except (OSError, subprocess.SubprocessError) as exc:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"Download failed: could not move {codec} audio into .m4a") from exc
    if done.returncode != 0 or not partial.is_file():
        partial.unlink(missing_ok=True)
        logger.warning(
            "ffmpeg could not move %s into .m4a: %s",
            path.name,
            done.stderr.strip()[-300:],
            extra={"task_id": "system"},
        )
        raise RuntimeError(f"Download failed: could not move {codec} audio into .m4a")
    partial.replace(target)
    path.unlink(missing_ok=True)
    return target


YTDLP_LEFTOVERS = {".part", ".ytdl", ".temp", ".tmp"}


# Когда служба в последний раз качала с YouTube (monotonic): фоновая починка
# (adder/repair.py) держит паузу и после чужих скачиваний.
LAST_DOWNLOAD = 0.0


def yt_download(url: str, vid: str) -> Path:
    global LAST_DOWNLOAD
    LAST_DOWNLOAD = time.monotonic()
    try:
        return _yt_download(url, vid)
    finally:
        LAST_DOWNLOAD = time.monotonic()


def _yt_download(url: str, vid: str) -> Path:
    command = [
        *ytdlp_base(),
        "-f",
        AUDIO_FORMAT,
        "-x",
        "--audio-format",
        "best",
        "--no-playlist",
        "-o",
        str(runtime.TMP_DIR / f"{vid}.%(ext)s"),
    ]
    # Сюда приходят и без check_downloadable («Клипы», замена по ссылке): предел
    # длины — ещё и у самого скачивания. «<=?» пропускает неизвестную длину.
    limit = config.MAX_DURATION_MINUTES * 60
    if limit:
        command += ["--match-filters", f"!is_live & duration<=?{limit}"]
    command.append(url)

    p = run_yt_dlp(command, timeout=600)
    if p.returncode != 0:
        raise YtDlpError(p.stderr)
    if limit and "does not pass filter" in p.stdout:
        raise RuntimeError(
            f"Unsupported video: live or longer than MAX_DURATION_MINUTES={limit // 60}"
        )
    target = runtime.TMP_DIR / f"{vid}.m4a"
    if not target.exists():
        # yt-dlp's own leftovers are never the result: a .part is an unfinished
        # download, .ytdl its resume state, .temp a half-written conversion.
        found = sorted(
            p
            for p in runtime.TMP_DIR.glob(f"{vid}.*")
            if p.is_file() and p.suffix not in YTDLP_LEFTOVERS
        )
        if not found:
            raise RuntimeError("yt-dlp finished but produced no audio file")
        target = ensure_m4a(found[0])
    return target


def image_format(data: bytes | None) -> str | None:
    """ "jpg" or "png" when the bytes really are that image, else None.

    A cover source can answer 200 with an HTML error page, and YouTube
    thumbnails are often WebP; either used to be embedded labelled as JPEG.
    """
    if not data:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    return None


def _download_image(url: str):
    try:
        img = requests.get(url, timeout=15)
    except Exception:
        return None, None
    fmt = image_format(img.content) if img.ok else None
    return (img.content, fmt) if fmt else (None, None)


def _itunes_match(results: list[dict], artist: str, title: str) -> dict | None:
    """The result that is this song, not merely the top hit for the words."""
    want_title = enrich.normalize(title)
    want_artist = enrich.normalize((enrich.split_artists(artist) or [artist])[0])
    for result in results:
        if enrich.normalize(result.get("trackName") or "") != want_title:
            continue
        listed = result.get("artistName") or ""
        names = {enrich.normalize(n) for n in [listed, *enrich.split_artists(listed)]}
        if want_artist and want_artist not in names:
            continue
        return result
    return None


def get_hd_cover(artist: str, title: str):
    """Возвращает (bytes, fmt) или (None, None)."""
    try:
        params: dict[str, str | int] = {"term": f"{artist} {title}", "limit": 5, "entity": "song"}
        r = requests.get("https://itunes.apple.com/search", params=params, timeout=10)
        if not r.ok:
            return None, None
        # The top hit alone gave obscure tracks someone else's artwork.
        match = _itunes_match(r.json().get("results") or [], artist, title)
        art = (match or {}).get("artworkUrl100", "")
        if art:
            return _download_image(art.replace("100x100bb", "3000x3000bb"))
    except Exception:
        pass
    return None, None


def fetch_cover_url(url: str):
    """Download album art from a known-good URL (Deezer gives us one per album)."""
    return _download_image(url)


def youtube_jpeg_thumbnail(url: str) -> str:
    """The JPEG rendition of a YouTube thumbnail URL that points at WebP.

    i.ytimg.com serves every thumbnail both ways: /vi_webp/ID/x.webp and
    /vi/ID/x.jpg. MP4 cover art can only be JPEG or PNG.
    """
    if "/vi_webp/" in url and url.endswith(".webp"):
        return url.replace("/vi_webp/", "/vi/")[: -len(".webp")] + ".jpg"
    return url


def fetch_cover(artist: str, title: str, thumb_url: str | None):
    data, fmt = get_hd_cover(artist, title)
    if data:
        return data, fmt
    if thumb_url:  # fallback: превью YouTube
        return _download_image(youtube_jpeg_thumbnail(thumb_url))
    return None, None


def file_sha256(filepath: Path, chunk_size: int = 1024 * 1024) -> str:
    """Return the SHA-256 digest of a file."""
    digest = hashlib.sha256()

    with filepath.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)

    return digest.hexdigest()


def find_duplicate_library_file(filepath: Path) -> Path | None:
    """Find an existing library M4A file with identical content.

    This is content-based duplicate detection. Filename differences,
    metadata differences, and directory differences do not matter.
    """
    if not filepath.exists():
        return None

    try:
        source_size = filepath.stat().st_size
    except OSError:
        return None

    source_hash = file_sha256(filepath)

    if not config.LIBRARY.exists():
        return None

    for candidate in library.audio_files(config.LIBRARY):
        try:
            if not candidate.is_file():
                continue

            if candidate == filepath:
                continue

            # Avoid hashing files with different sizes.
            if candidate.stat().st_size != source_size:
                continue

            if file_sha256(candidate) == source_hash:
                return candidate

        except (OSError, PermissionError) as exc:
            logger.warning(
                f"Could not inspect library file {candidate}: {exc}",
                extra={"task_id": "system"},
            )

    return None


# How far apart two recordings of one song may be and still count as the same.
SIMILAR_DURATION_SECONDS = 3.0


def audio_duration(path: Path) -> float | None:
    try:
        parsed = mutagen.File(path)
    except Exception:
        return None
    length = getattr(getattr(parsed, "info", None), "length", 0) or 0
    return float(length) or None


def find_similar_library_track(
    artists: list[str], title: str, duration: float | None
) -> str | None:
    """A library track that is probably the same song, or None.

    The content hash only catches byte-identical files; the same song from a
    second video (official clip, lyric video, a Topic upload) never matches it
    and used to land silently as "Song (1)". This compares what a listener
    would: the title and lead artist, folded by enrich.normalize, and the
    length within a few seconds when both are known. A version marker such as
    "(Live)" is part of the title, so a live take is not flagged.
    """
    want_title = enrich.normalize(title)
    want_artist = enrich.normalize(artists[0]) if artists else ""
    if not want_title:
        return None
    for row in library.library_index():
        if enrich.normalize(row.get("title") or "") != want_title:
            continue
        row_artists = [enrich.normalize(a) for a in enrich.split_artists(row.get("artist") or "")]
        row_artists.append(enrich.normalize(row.get("albumartist") or ""))
        if want_artist and want_artist not in row_artists:
            continue
        other = row.get("duration")
        if duration and other and abs(duration - other) > SIMILAR_DURATION_SECONDS:
            continue
        return row["path"]
    return None


def unique_path(base: Path) -> Path:
    p, n = base, 1
    while p.exists():
        p = base.with_name(f"{base.stem} ({n}){base.suffix}")
        n += 1
    return p


def check_disk_space() -> tuple[bool, int]:
    """Check if there's enough free disk space (Problem #30).

    Both ends of the move count: the temp directory the download lands in and
    the library it ends up in, which is often another disk. The smaller of
    the two is what decides.

    Returns:
        (has_space, free_mb)
    """
    free = []
    for path in (runtime.TMP_DIR, config.LIBRARY):
        # The library may not exist yet on a first run; its parent is the disk.
        while not path.exists() and path != path.parent:
            path = path.parent
        try:
            free.append(shutil.disk_usage(path).free // (1024 * 1024))
        except OSError as exc:
            logger.warning(
                "Could not check free space on %s: %s", path, exc, extra={"task_id": "system"}
            )
    if not free:
        return True, 0  # If we can't check, allow operation
    free_mb = min(free)
    return free_mb >= config.MIN_FREE_SPACE_MB, free_mb


def validate_m4a_integrity(filepath: Path) -> tuple[bool, str]:
    """Validate M4A file integrity (Problem #28).

    Returns:
        (is_valid, error_message)
    """
    if not filepath.exists():
        return False, "File does not exist"

    if filepath.stat().st_size == 0:
        return False, "File is empty"

    try:
        audio = MP4(filepath)
        # Check for audio stream
        if not audio.info or not hasattr(audio.info, "length") or audio.info.length <= 0:
            return False, "No valid audio stream found"
        return True, ""
    except Exception as e:
        return False, f"M4A validation failed: {str(e)[:100]}"


# ffmpeg complains about plenty of things that do not make a file unplayable:
# junk in the tags, a ragged VBR frame, a stray byte before the first header.
# Requiring silence would reject legitimate mp3s, so the test is the exit code
# plus this list -- the messages that mean the audio itself is broken.
FATAL_DECODE_PATTERNS = (
    "invalid data found",
    "moov atom not found",
    "error while decoding",
    "truncated",
    "could not find codec parameters",
    "end of file",
)


def decodes_cleanly(filepath: Path, timeout: float = 120) -> tuple[bool, str, float | None]:
    """Read the whole stream through ffmpeg and report how far it got.

    Parsing the header only proves the file starts like audio. This decodes it
    to the end, and returns the number of seconds that actually came out --
    which is the only way to see the failure that matters. A download cut off
    halfway keeps a perfectly good header: an mp3 truncated to a third still
    claims its original length, ffmpeg still exits 0, and it still says
    nothing. It just stops early. The caller compares the two numbers.
    """
    try:
        result = subprocess.run(
            [
                "nice",
                "-n",
                "10",
                "ffmpeg",
                "-v",
                "error",
                "-stats",
                "-i",
                str(filepath),
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=runtime.child_env(),
        )
    except subprocess.TimeoutExpired:
        return False, "ffmpeg timed out reading the file", None
    except FileNotFoundError:
        # No ffmpeg means no second opinion; the header check still ran.
        return True, "", None

    if result.returncode != 0:
        return False, f"ffmpeg refused the file: {result.stderr.strip()[-160:]}", None

    lowered = (result.stderr or "").lower()
    for pattern in FATAL_DECODE_PATTERNS:
        if pattern in lowered:
            return False, f"ffmpeg reported a fatal problem: {result.stderr.strip()[-160:]}", None

    decoded = None
    for match in re.finditer(r"time=(\d+):(\d\d):(\d\d(?:\.\d+)?)", result.stderr or ""):
        hours, minutes, seconds = match.groups()
        decoded = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return True, "", decoded


# How much shorter than advertised a file may decode before it is treated as
# cut off. A little slack for encoder padding and for the last partial frame;
# a third of the file missing is not slack.
TRUNCATION_TOLERANCE = 0.9


def validate_audio_integrity(filepath: Path, from_outside: bool = False) -> tuple[bool, str]:
    """Integrity check for any format the library accepts.

    An .m4a that yt-dlp produced moments earlier keeps the cheap header-only
    check. Anything that arrived from outside -- an upload, a replacement
    file, a track kept from the smart-shuffle cache -- has no such provenance
    and is decoded in full, .m4a included: a faststart file with its tail
    cut off passes the header check.
    """
    if not filepath.exists():
        return False, "File does not exist"
    if filepath.stat().st_size == 0:
        return False, "File is empty"

    if filepath.suffix.lower() == ".m4a" and not from_outside:
        return validate_m4a_integrity(filepath)

    try:
        parsed = mutagen.File(filepath)
    except Exception as exc:
        return False, f"Could not parse the file: {str(exc)[:100]}"
    if parsed is None:
        return False, "Not an audio file this library understands"
    declared = getattr(getattr(parsed, "info", None), "length", 0) or 0
    if declared <= 0:
        return False, "No valid audio stream found"

    ok, message, decoded = decodes_cleanly(filepath)
    if not ok:
        return False, message

    if decoded is not None and decoded < declared * TRUNCATION_TOLERANCE:
        return False, (
            f"File looks truncated: the header claims {declared:.1f}s "
            f"but only {decoded:.1f}s decode"
        )
    return True, ""


def cleanup_old_temp_files():
    """Clean up old temporary files on startup (Problem #29)."""
    if not runtime.TMP_DIR.exists():
        return

    current_time = time.time()
    cleaned = 0

    for f in runtime.TMP_DIR.glob("*"):
        if f.is_dir():
            continue  # tmp/import — отдельно, ниже
        try:
            # Don't delete files that are currently being processed
            mtime = f.stat().st_mtime
            age_seconds = current_time - mtime

            if age_seconds > runtime.TMP_TTL_SECONDS:
                f.unlink()
                cleaned += 1
                logger.info(f"Cleaned up old temp file: {f.name}", extra={"task_id": "system"})
        except OSError as e:
            logger.warning(
                f"Could not clean temp file {f.name}: {e}",
                extra={"task_id": "system"},
            )

    cleaned += _cleanup_stale_uploads(current_time)
    if cleaned > 0:
        logger.info(f"Cleaned {cleaned} old temp files", extra={"task_id": "system"})


FAILED_UPLOAD_TTL_SECONDS = 7 * 24 * 3600


def _cleanup_stale_uploads(now: float) -> int:
    """Загруженные файлы, которые уже никто не обработает.

    Файл кладётся в папку импорта ещё до проверки на дубликат, так что
    пропущенные загрузки и повторные «в фонотеку» оставляли его там навсегда.
    Убирается старше срока и только если его задача не ждёт очереди.
    """
    folder = runtime.TMP_DIR / IMPORT_DIR_NAME
    if not folder.is_dir():
        return 0
    try:
        waiting = {
            row["url"].removeprefix("file:")
            for row in db.db_query(
                "SELECT url FROM tasks WHERE url LIKE 'file:%' "
                "AND status IN ('queued', 'downloading', 'tagging')"
            )
        }
        # Упавшую загрузку (и замену — её сами не повторяют) повторяют
        # руками, и не обязательно в тот же день: её файл живёт неделю.
        failed = {
            row["url"].removeprefix("file:")
            for row in db.db_query(
                "SELECT url FROM tasks WHERE url LIKE 'file:%' AND status = 'error'"
            )
        }
    except Exception:  # noqa: BLE001 — без базы лучше ничего не трогать
        return 0
    removed = 0
    for path in folder.iterdir():
        digest = path.name.split(".", 1)[0]
        try:
            ttl = FAILED_UPLOAD_TTL_SECONDS if digest in failed else runtime.TMP_TTL_SECONDS
            if digest in waiting or now - path.stat().st_mtime <= ttl:
                continue
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


# Errors worth trying again. Everything else is treated as permanent, so a
# genuinely broken link is not retried three times before giving up.
RETRYABLE_ERRORS = {"network_error", "rate_limited", "download_error", "artwork_error"}

# Appended to a task's error when YouTube wants a signed-in session, since the
# fix is a setting of this service rather than anything wrong with the link.
AUTH_REQUIRED_HINT = "Set COOKIES_FROM_BROWSER in adder/.env (see README, Troubleshooting)."


def classify_error(message: str) -> str:
    """
    Bucket an exception message so the retry logic can decide what is worth
    another attempt.

    Order matters. Transient causes are matched before the generic ones,
    because yt-dlp and httpx messages routinely mention the URL and the word
    "download" while describing a timeout — matching those first would classify
    a temporary network failure as permanent and skip the retry entirely.
    """
    text = message.lower()

    # A tool missing on this machine, not a problem with the video. yt-dlp says
    # "ffprobe and ffmpeg not found", which must not read as a missing video.
    if "ffmpeg not found" in text or "ffprobe not found" in text:
        return "dependency_error"

    # YouTube throttling this client. "This content isn't available, try again
    # later" is how YouTube reports a rate-limited session, so it is matched
    # before the generic "unavailable" below.
    if "http error 429" in text or "too many requests" in text or "try again later" in text:
        return "rate_limited"

    if "timeout" in text or "timed out" in text or "network" in text:
        return "network_error"
    if "connection" in text or "unreachable" in text or "temporarily" in text:
        return "network_error"
    # Only as an HTTP status: a bare "503" also matches video IDs and URLs.
    if re.search(r"http error 5\d\d", text):
        return "network_error"

    # The OS's and this service's own wording, not any "space" or "disk":
    # "namespace" in a traceback used to read as a full disk.
    if "no space left" in text or "disk space" in text or "disk full" in text:
        return "filesystem_error"
    if "database" in text or "sqlite" in text:
        return "database_error"

    if "unsupported video" in text:
        return "unsupported_video"

    # Permanently wrong link, as opposed to one that merely failed to load.
    if "invalid url" in text or "unsupported url" in text or "malformed" in text:
        return "invalid_url"
    # YouTube wants a signed-in session: bot check, age gate, members-only.
    if "not a bot" in text or "sign in to confirm" in text or "members-only" in text:
        return "youtube_auth_required"
    if "not found" in text or "unavailable" in text or "private video" in text:
        return "youtube_not_found"

    if "artwork" in text or "cover" in text:
        return "artwork_error"
    if "metadata" in text:
        return "metadata_error"
    if "download" in text:
        return "download_error"

    return "unknown_error"


def classify_exception(exc: BaseException) -> str:
    """Класс ошибки по самому исключению; слова в тексте — только запасной путь.

    Тип и поля точнее подстрок: «network» в названии ролика не делает отказ
    YouTube сетевым сбоем. Смотрим само исключение, а не его причину
    (``__cause__``): обёртка «не вышло перепаковать» значит скачивание,
    что бы ни случилось внутри.
    """
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return "filesystem_error"
    if isinstance(exc, sqlite3.Error):
        return "database_error"
    if isinstance(exc, FileNotFoundError) and Path(str(exc.filename or "")).name in (
        "ffmpeg",
        "ffprobe",
    ):
        return "dependency_error"
    if isinstance(
        exc,
        (TimeoutError, subprocess.TimeoutExpired, ConnectionError, requests.RequestException),
    ):
        return "network_error"
    status = getattr(exc, "http_status", None)
    if status == 429:
        return "rate_limited"
    if status is not None and 500 <= status <= 599:
        return "network_error"
    return classify_error(str(exc))


def write_tags(path: Path, info, title: str, cover: bytes | None, cover_fmt: str | None) -> None:
    """Write artist, title, album, track number and cover, whatever the container.

    Each format keeps pictures somewhere different -- an MP4 atom, an ID3 APIC
    frame, a FLAC picture block, a base64 block in an Ogg comment -- so this is
    four small cases rather than one clever one.
    """
    suffix = path.suffix.lower()

    if suffix == ".m4a":
        audio = MP4(path)
        audio["\xa9nam"] = [title]
        audio["\xa9ART"] = info.artists
        audio["aART"] = [info.artists[0]]
        audio["\xa9alb"] = [info.album]
        if info.date:
            audio["\xa9day"] = [info.date]
        if info.track_number:
            audio["trkn"] = [(info.track_number, info.track_total)]
            # Deezer gives the disc a track is on, not how many the album has;
            # 0 means "unknown", where a fixed 1 made the second disc read "2/1".
            audio["disk"] = [(info.disc_number, 0)]
        if cover:
            fmt_const = MP4Cover.FORMAT_PNG if cover_fmt == "png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover, imageformat=fmt_const)]
        audio.save()
        return

    mime = "image/png" if cover_fmt == "png" else "image/jpeg"

    if suffix == ".mp3":
        from mutagen.id3 import APIC, TALB, TDRC, TIT2, TPE1, TPE2, TRCK
        from mutagen.mp3 import MP3

        mp3 = MP3(path)
        if mp3.tags is None:
            mp3.add_tags()
        tags = mp3.tags
        assert tags is not None  # add_tags() above guarantees it
        tags.setall("TIT2", [TIT2(encoding=3, text=[title])])
        tags.setall("TPE1", [TPE1(encoding=3, text=info.artists)])
        tags.setall("TPE2", [TPE2(encoding=3, text=[info.artists[0]])])
        tags.setall("TALB", [TALB(encoding=3, text=[info.album])])
        if info.date:
            tags.setall("TDRC", [TDRC(encoding=3, text=[info.date])])
        if info.track_number:
            numbering = f"{info.track_number}/{info.track_total}"
            tags.setall("TRCK", [TRCK(encoding=3, text=[numbering])])
        if cover:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover))
        mp3.save()
        return

    if suffix == ".flac":
        from mutagen.flac import FLAC, Picture

        flac = FLAC(path)
        flac["title"] = [title]
        flac["artist"] = info.artists
        flac["albumartist"] = [info.artists[0]]
        flac["album"] = [info.album]
        if info.date:
            flac["date"] = [info.date]
        if info.track_number:
            flac["tracknumber"] = [str(info.track_number)]
        if cover:
            picture = Picture()
            picture.type, picture.mime, picture.data = 3, mime, cover
            flac.clear_pictures()
            flac.add_picture(picture)
        flac.save()
        return

    # Ogg and Opus: text tags are plain comments, the cover is a base64 FLAC
    # picture block, which is the convention every player expects here.
    ogg = mutagen.File(path)
    if ogg is None:
        raise RuntimeError(f"Cannot tag {path.name}: unrecognised format")
    ogg["title"] = [title]
    ogg["artist"] = list(info.artists)
    ogg["albumartist"] = [info.artists[0]]
    ogg["album"] = [info.album]
    if info.date:
        ogg["date"] = [info.date]
    if info.track_number:
        ogg["tracknumber"] = [str(info.track_number)]
    if cover:
        import base64

        from mutagen.flac import Picture

        picture = Picture()
        picture.type, picture.mime, picture.data = 3, mime, cover
        ogg["metadata_block_picture"] = [base64.b64encode(picture.write()).decode("ascii")]
    ogg.save()


SOURCE_TAG = "SOURCE_URL"


def write_source(path: Path, url: str) -> None:
    """Record where a track came from inside the file itself.

    The link lived only in the task table, so losing adder.db lost the
    connection between a file and its video: no re-download, no "open on
    YouTube", no way to tell a re-submitted link was already here. A freeform
    tag travels with the file; other players ignore it.
    """
    suffix = path.suffix.lower()
    if suffix == ".m4a":
        from mutagen.mp4 import MP4FreeForm

        audio = MP4(path)
        audio[f"----:com.apple.iTunes:{SOURCE_TAG}"] = [MP4FreeForm(url.encode("utf-8"))]
        audio.save()
    elif suffix == ".mp3":
        from mutagen.id3 import TXXX
        from mutagen.mp3 import MP3

        mp3 = MP3(path)
        if mp3.tags is None:
            mp3.add_tags()
        assert mp3.tags is not None
        mp3.tags.setall(f"TXXX:{SOURCE_TAG}", [TXXX(encoding=3, desc=SOURCE_TAG, text=[url])])
        mp3.save()
    else:
        other = mutagen.File(path)
        if other is None:
            return
        other[SOURCE_TAG.lower()] = [url]
        other.save()


def edit_track(
    path: Path, title: str, artists: list[str], album: str, refetch_cover: bool = False
) -> str:
    """Correct a track's tags by hand. Returns what happened to the cover.

    YouTube metadata is often a little wrong and Deezer sometimes matches the
    wrong release; until now fixing that took a separate tag editor. The file
    stays where it is: albums are grouped by tags, not folders.

    The modification time is kept. The library reads it as "when this track
    arrived", and correcting a typo is not an arrival.
    """
    runtime.guard_real_library(config.LIBRARY, "edit tags")
    title, album = title.strip(), album.strip()
    artists = [a.strip() for a in artists if a and a.strip()]
    if not title or not artists:
        raise ValueError("Title and at least one artist are required")

    cover, fmt, cover_result = None, None, "kept"
    if refetch_cover:
        info = enrich.lookup(artists[0], title)
        if info and info.cover_url:
            cover, fmt = fetch_cover_url(info.cover_url)
        if not cover:
            cover, fmt = get_hd_cover(artists[0], title)
        cover_result = "updated" if cover else "not found"

    stat = path.stat()
    write_tags(path, enrich.TrackInfo(album=album or title, artists=artists), title, cover, fmt)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    library.invalidate_library_index()
    return cover_result


def verify_tags_written(path: Path) -> bool:
    """Read the title back out. A save that silently did nothing is a real failure mode."""
    try:
        return bool(library.read_tags(path).get("title"))
    except Exception:
        return False


@dataclass(frozen=True)
class TrackNames:
    """What a track should be called, once the source has been interrogated.

    ``fs_*`` are sanitised for the filesystem, ``meta_*`` keep the punctuation
    and version markers that belong in the tags. ``doubt``: why the names may
    be wrong (names_doubt), "" when nothing is in doubt.
    """

    fs_artist: str
    fs_title: str
    full_artist: str
    meta_title: str
    doubt: str = ""


@dataclass(frozen=True)
class Downloaded:
    temp_path: Path
    names: TrackNames
    thumbnail: str | None
    # Откуда звук на самом деле, если не из ссылки задачи: ссылку на клип
    # меняют на студийную запись (studio.for_link). В тег SOURCE_URL идёт она.
    source_url: str | None = None
    # Для adder.repair: ("queue", почему) — сразу в «Клипы» на починку;
    # ("probe", почему) — посмотреть текст и при словах про наркотики туда же.
    repair: tuple[str, str] | None = None


class AlreadyInLibrary(Exception):
    """Звук, который надо скачать, уже лежит в фонотеке (``path``)."""

    def __init__(self, path: str):
        super().__init__(path)
        self.path = path


STUDIO_SILENT = "YouTube Music не ответил — студийная не искалась"


def _studio_instead(
    tid: int, url: str, meta: dict, artist: str, title: str
) -> tuple[str, str] | str | None:
    """Ссылка на студийную запись вместо клипа и что было прислано («клип»,
    «чистая»), или None — качать присланное.

    Что сказать в карточке задачи, пишется сюда же: подмену видно, и видно,
    когда студийной не нашлось. Сбой YouTube Music — «качать как есть».
    """
    from . import studio

    try:
        choice = studio.for_link(
            meta.get("id") or "", meta.get("title") or "", artist, title, meta.get("duration")
        )
    except Exception as exc:  # noqa: BLE001 — подмена необязательна
        logger.info("Студийная версия не искалась: %s", exc, extra={"task_id": tid})
        # Ревью 20.12, п. 6: трек ложился без сверки и без следа — пусть ждёт
        # проверки текста в фоне, как студийная без сверки.
        db.task_update(tid, warning=STUDIO_SILENT + ", проверю позже")
        return STUDIO_SILENT
    if choice is None:
        return None
    db.task_update(tid, warning=choice.note)
    if choice.song is None or choice.song.url == url:
        return None
    logger.info(
        "Вместо %s качаю студийную запись %s (%s)",
        url,
        choice.song.url,
        choice.note,
        extra={"task_id": tid},
    )
    return choice.song.url, choice.sent


NO_LYRICS_YET = "студийная не сверена: синхронного текста пока нет"


def _keep_clip_if_censored(
    tid: int,
    url: str,
    sent: str,
    sent_meta: dict,
    studio_meta: dict,
    studio_file: Path,
    artist: str,
    title: str,
) -> tuple[Path | None, tuple[str, str] | None]:
    """Сверка студийной с клипом (решение владельца 19.11.2026: «студийная,
    но только после сверки»). Путь к звуку клипа — если брать его; None —
    студийная остаётся. Второе — что сказать починке (``Downloaded.repair``):
    не годятся ни клип, ни студийная или сверить не вышло.

    Сначала текст: если в нём нет слов про наркотики, сверять нечего — глушат
    именно их, а одно «тише» без слова ничего не доказывает. Так второй ролик
    качается только у таких песен, а не у каждой. Любой сбой сверки — студийная,
    как раньше, с пометкой «не сверено».
    """
    from . import censor

    if sent != "клип":
        # Чистая → 18+ той же записи: сверять не с чем, но «18+» тоже глушат.
        return None, ("probe", "студийная «18+» без сверки с клипом")
    unchecked = "Взята студийная версия вместо клипа (не сверена: {})"
    try:
        synced = censor.synced_lyrics(artist, title, studio_meta.get("duration"))
    except Exception as exc:  # noqa: BLE001 — текст необязателен
        logger.info("Текст для сверки не получен: %s", exc, extra={"task_id": tid})
        synced = None
    if synced is None:
        db.task_update(tid, warning=unchecked.format("каталог текстов не ответил"))
        return None, ("probe", "студийная не сверена: каталог текстов не ответил")
    if not synced:
        # Ревью 20.12, п. 6: предупреждение жило только в карточке загрузки —
        # теперь трек ждёт текста в «Настройках» и проверяется снова.
        db.task_update(
            tid, warning="Взята студийная версия вместо клипа (синхронного текста нет — не сверена)"
        )
        return None, ("probe", NO_LYRICS_YET)
    if not censor.drug_lines(synced):
        db.task_update(tid, warning="Взята студийная версия вместо клипа")
        return None, None
    if not censor.available():
        db.task_update(tid, warning=unchecked.format("нет numpy/scipy"))
        return None, None
    clip = None
    try:
        check_downloadable(sent_meta)
        clip = yt_download(url, f"{sent_meta.get('id') or 'clip'}_t{tid}")
        verdict = censor.judge(censor.compare(clip, studio_file), synced)
    except runtime.ShutdownRequested:
        # Задача вернётся в очередь и скачает всё заново.
        studio_file.unlink(missing_ok=True)
        if clip is not None:
            clip.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        if clip is not None:
            clip.unlink(missing_ok=True)
        if classify_exception(exc) == "rate_limited":
            studio_file.unlink(missing_ok=True)
            raise
        logger.warning("Сверка со студийной не удалась: %s", exc, extra={"task_id": tid})
        why = "клип не скачался" if clip is None else "сверка не удалась"
        db.task_update(tid, warning=unchecked.format(why))
        return None, ("queue", f"студийная не сверена ({why}), а в тексте слова про наркотики")
    db.task_update(tid, warning=verdict.why)
    logger.info("Сверка: %s", verdict.why, extra={"task_id": tid})
    # Не сверено или «проверь» — ни клипу, ни студийной верить нельзя: искать
    # другие источники (ответ владельца 19.11.2026).
    doubt = (
        ("queue", verdict.why)
        if ("не сверена" in verdict.why or "проверь" in verdict.why)
        else None
    )
    if verdict.take_studio:
        clip.unlink(missing_ok=True)
        return None, doubt
    studio_file.unlink(missing_ok=True)
    return clip, doubt


def stage_into_temp(source: Path, key: str) -> Path:
    """Move an already-obtained audio file into the processing directory.

    Nothing reaches the library from here; this only gets the bytes to the one
    place where tagging and duplicate checks are allowed to happen. The suffix
    is carried over: a downloaded track is always .m4a, an imported one keeps
    whatever it arrived as.
    """
    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower() or ".m4a"
    temp_path = runtime.TMP_DIR / f"{key}_processing{suffix}"
    shutil.move(str(source), str(temp_path))
    return temp_path


def download_to_temp(tid: int, url: str) -> Downloaded:
    """Fetch a link and leave a validated file in the temp directory.

    The head of the pipeline: everything that is specific to YouTube lives
    here, so a different source can supply its own head and still hand the
    result to ``ingest_temp_file``.
    """
    has_space, free_mb = check_disk_space()
    if not has_space:
        raise RuntimeError(
            f"Insufficient disk space: {free_mb}MB free, {config.MIN_FREE_SPACE_MB}MB required"
        )

    db.task_update(tid, status="downloading")
    url, opts = split_task_link(url)
    meta = yt_meta(url)
    fs_artist, fs_title, full_artist, meta_title = split_artist_title(meta)
    if "start" in opts:
        fs_artist, fs_title, full_artist, meta_title = _chapter_names(
            tid, opts, fs_artist, full_artist, meta_title
        )
    # Name the task now: «Загрузки» otherwise showed the bare link for the
    # whole download (iPhone test 24.10). Tagging may correct it later.
    db.task_update(tid, artist=full_artist, title=meta_title)

    if "start" in opts:
        return _download_chapter(tid, url, meta, opts, fs_artist, fs_title, full_artist, meta_title)

    # Клип → студийная запись той же песни (решение пользователя 05.11.2026).
    # До проверки длины: клип на 9 минут даёт трек на 3. Ссылку, которую при
    # замене выбрал человек («твоя ссылка»), не подменяем (разбор 19.11.2026).
    instead = None if opts.get("keep") else _studio_instead(tid, url, meta, full_artist, meta_title)
    studio_silent = instead == STUDIO_SILENT
    source_url, sent = instead if isinstance(instead, tuple) else (None, "")
    sent_meta = meta
    downloaded = None
    repair_hint: tuple[str, str] | None = None
    if source_url:
        existing = library.find_by_source(source_url)
        if existing:
            raise AlreadyInLibrary(existing)
        try:
            meta = yt_meta(source_url)
            check_downloadable(meta)
            # Своё имя у задачи: та же студийная может качаться и другой задачей.
            downloaded = yt_download(source_url, f"{meta['id']}_t{tid}")
        except runtime.ShutdownRequested:
            raise
        except Exception as exc:  # noqa: BLE001 — сбой подмены = качать присланное
            # Ограничение YouTube — не сбой подмены: присланное упрётся в него же.
            if classify_exception(exc) == "rate_limited":
                raise
            logger.warning(
                "Студийная %s не скачалась (%s), качаю присланное",
                source_url,
                exc,
                extra={"task_id": tid},
            )
            taken = "чистая версия" if sent == "чистая" else "звук клипа"
            db.task_update(tid, warning=f"Замена не скачалась — взята {taken}")
            source_url, meta, downloaded = None, sent_meta, None
        else:
            # Текст ищется по именам студийной: у клипа в названии «(Премьера клипа)».
            studio_names = split_artist_title(meta)
            clip, repair_hint = _keep_clip_if_censored(
                tid, url, sent, sent_meta, meta, downloaded, studio_names[2], studio_names[3]
            )
            if clip is not None:
                downloaded, source_url, meta = clip, None, sent_meta
            else:
                fs_artist, fs_title, full_artist, meta_title = studio_names
                db.task_update(tid, artist=full_artist, title=meta_title)
    if not source_url and repair_hint is None and _is_studio(sent_meta.get("id") or ""):
        # Студийная по ссылке — из поиска, «по артисту», «♥ В фонотеку», «моя
        # ссылка» при замене: клипа под рукой нет, сверять не с чем. Проверка
        # текста — потом, в фоне (ответ владельца 19.11.2026).
        repair_hint = ("probe", "студийная без сверки с клипом")
    elif not source_url and repair_hint is None and studio_silent:
        repair_hint = ("probe", STUDIO_SILENT)
    # Задача со своим выбором («моя ссылка») может идти одновременно с обычной
    # задачей той же ссылки — у неё свои временные файлы.
    own = f"{meta['id']}_t{tid}" if opts else meta["id"]
    if downloaded is None:
        check_downloadable(meta)
        downloaded = yt_download(url, own)
    if not downloaded.exists():
        raise RuntimeError("Downloaded file not found")

    is_valid, error_msg = validate_audio_integrity(downloaded)
    if not is_valid:
        # Not staged yet, so process() knows nothing to clean up: without this
        # a broken download sat in tmp/ until the 24-hour sweep.
        downloaded.unlink(missing_ok=True)
        raise RuntimeError(error_msg)

    return Downloaded(
        temp_path=stage_into_temp(downloaded, own),
        names=TrackNames(fs_artist, fs_title, full_artist, meta_title, names_doubt(meta)),
        thumbnail=meta.get("thumbnail"),
        source_url=source_url,
        repair=repair_hint,
    )


def _is_studio(video_id: str) -> bool:
    from . import studio

    try:
        return bool(video_id) and studio.kind(video_id) == studio.STUDIO
    except Exception:  # noqa: BLE001 — не узнали: не проверяем
        return False


_CHAPTER_NUMBER = re.compile(r"^\s*\d{1,2}[.)\s-]+")


def _chapter_names(
    tid: int, opts: dict, fs_artist: str, full_artist: str, meta_title: str
) -> tuple[str, str, str, str]:
    """Имена трека-главы. Название — главы, без номера («03. …»). Если это
    замена, исполнитель и папка — заменяемого трека (канал ролика бывает
    «… - Topic»), а совпало название — и имя файла его: замена ложится на тот
    же путь (скачанное на айфоне остаётся)."""
    title = _CHAPTER_NUMBER.sub("", opts.get("title") or "").strip() or meta_title
    fs_title = sanitize_filename(title)
    rows = db.db_query("SELECT replace_of FROM tasks WHERE id = ?", (tid,))
    old = (rows[0]["replace_of"] if rows else None) or ""
    if old:
        old_path = Path(old)
        row = library.row_for(old) or {}
        if len(old_path.parts) >= 2:
            fs_artist = old_path.parts[0]
        # В списке фонотеки соавторы склеены « • », а split_artists делит по
        # запятой: иначе в тег лёг бы один исполнитель «A • B».
        full_artist = (row.get("artist") or "").replace(" • ", ", ") or full_artist
        if enrich.normalize(row.get("title") or "") == enrich.normalize(title):
            title, fs_title = row.get("title") or title, old_path.stem
    return fs_artist, fs_title, full_artist, title


def _download_chapter(
    tid: int,
    url: str,
    meta: dict,
    opts: dict,
    fs_artist: str,
    fs_title: str,
    full_artist: str,
    title: str,
) -> Downloaded:
    """Скачать альбомный ролик и оставить одну главу ([start, end) из ``opts``).

    Временные файлы — свои у задачи: две замены из одного альбомного ролика
    (две главы) иначе писали бы в один и тот же <id>.m4a.
    """
    start, end = opts["start"], opts["end"]
    existing = library.find_by_source(f"{url}&t={int(start)}")
    if existing:
        raise AlreadyInLibrary(existing)
    check_downloadable({**meta, "duration": end - start})
    own = f"{meta['id']}_t{tid}"
    downloaded = yt_download(url, own)
    if not downloaded.exists():
        raise RuntimeError("Downloaded file not found")
    try:
        cut = cut_section(downloaded, start, end)
    except BaseException:
        downloaded.unlink(missing_ok=True)
        raise
    is_valid, error_msg = validate_audio_integrity(cut)
    if not is_valid:
        cut.unlink(missing_ok=True)
        raise RuntimeError(error_msg)
    return Downloaded(
        temp_path=stage_into_temp(cut, own),
        names=TrackNames(fs_artist, fs_title, full_artist, title, names_doubt(meta)),
        thumbnail=meta.get("thumbnail"),
        # Ссылка с отметкой времени: по ней видно, какая глава, и она же
        # отличает этот трек от других глав того же ролика.
        source_url=f"{url}&t={int(start)}",
    )


IMPORT_DIR_NAME = "import"


def import_dir() -> Path:
    """Where an uploaded file waits between the request and its turn in the queue."""
    path = runtime.TMP_DIR / IMPORT_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _copy_beside(source: Path, target: Path) -> Path:
    """Полная копия ``source`` в скрытый файл рядом с ``target``; вернуть его путь.

    ``.имя.<хвост>.part`` — расширения аудио нет, индекс его не берёт. Копия
    сброшена на диск (fsync). Не вышло — файл убирается, исходный цел. Если
    процесс убит посреди копии, огрызок остаётся: его убирает
    recover_library_leftovers при запуске.
    """
    part = target.with_name(f".{target.stem[:32]}.{secrets.token_hex(8)}.part")
    try:
        with open(source, "rb") as src, open(part, "xb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        shutil.copystat(source, part)
    except BaseException:
        with suppress(OSError):
            part.unlink()
        raise
    return part


def move_atomic(source: Path, target: Path) -> None:
    """Переложить ``source`` в ``target`` так, чтобы на ``target`` не было полфайла.

    Один диск — ``os.replace``, он атомарен. Между дисками shutil.move — это
    копирование и удаление: сбой посреди оставлял на итоговом имени огрызок, и
    индекс фонотеки видел его как трек. Здесь копия идёт в скрытый файл рядом
    (_copy_beside), потом ``os.replace``. Не вышло — временный файл убирается,
    исходный цел.
    """
    try:
        os.replace(source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    part = _copy_beside(source, target)
    try:
        os.replace(part, target)
    except BaseException:
        with suppress(OSError):
            part.unlink()
        raise
    # Исходник могли убрать за это время (уборка tmp): трек уже на месте.
    source.unlink(missing_ok=True)


# Хвост из write_atomic и _copy_beside: «.имя.<16 hex>.part».
_STALE_PART = re.compile(r"^\..+\.[0-9a-f]{16}\.part$")
STALE_PART_SECONDS = 24 * 3600
_HOLD_SUFFIX = ".replaced"


def recover_library_leftovers(now: float | None = None) -> dict[str, int]:
    """При запуске: прибрать за убитым процессом, не потеряв ни одного трека.

    * ``.имя.<хвост>.part`` старше суток — огрызок копии. Моложе — возможно, чья-то
      копия идёт прямо сейчас, не трогаем. Это временный файл: единственной
      копии трека в нём не бывает (исходник удаляется только после переименования).
    * ``.имя.m4a.replaced`` — старый трек, отложенный _take_its_place. Основного
      файла нет — процесс убит между двумя переименованиями: старый возвращается на
      место, трек не пропадает. Основной есть — замена удалась, а корзина не
      приняла: старый уходит в корзину, как должен был. Не вышло и это — лежит
      как лежал. Сам .replaced не удаляется никогда.

    Возвращает счётчики для журнала. Зовётся до рабочих потоков.
    """
    runtime.guard_real_library(config.LIBRARY, "clean up leftovers of a killed process")
    now = time.time() if now is None else now
    counts = {"parts_removed": 0, "restored": 0, "trashed": 0, "kept": 0}
    for folder, dirs, files in os.walk(config.LIBRARY):
        # Скрытые папки (.stfolder и подобные) — не наши.
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if not name.startswith("."):
                continue
            path = Path(folder) / name
            try:
                if _STALE_PART.match(name):
                    if now - path.lstat().st_mtime > STALE_PART_SECONDS:
                        path.unlink()
                        counts["parts_removed"] += 1
                elif name.endswith(_HOLD_SUFFIX) and len(name) > len(_HOLD_SUFFIX) + 1:
                    _settle_hold(path, counts)
            except OSError as exc:
                logger.warning("Остаток %s не разобран: %s", path, exc)
    if any(counts.values()):
        logger.info("Остатки прерванной записи в фонотеке: %s", counts)
    return counts


def _settle_hold(hold: Path, counts: dict[str, int]) -> None:
    target = hold.with_name(hold.name[1 : -len(_HOLD_SUFFIX)])
    with runtime.FILE_LOCK:
        if not os.path.lexists(target):
            os.replace(hold, target)
            counts["restored"] += 1
            logger.warning("Трек %s вернулся на место: процесс был прерван при замене", target.name)
            return
        try:
            library.move_to_trash(hold, target.relative_to(config.LIBRARY))
            counts["trashed"] += 1
        except Exception as exc:  # noqa: BLE001 — оставляем на месте, это данные
            counts["kept"] += 1
            logger.warning("Старая версия %s осталась как %s: %s", target.name, hold.name, exc)


def write_atomic(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` through a temporary file of its own.

    The temporary name is unique per writer: with one shared «.part» two
    writers of the same file truncated each other's copy, and the second
    rename failed because the first had already taken it. Not mkstemp: its
    0600 would travel with the upload into the library (copy2 keeps the mode),
    and a process of another user (a player or backup) could not read the track.
    """
    # Начало имени — только для глаз: полное имя + 27 байт хвоста не влезало
    # в 255 у обложки подборки с длинным кириллическим названием.
    name = target.with_name(f".{target.stem[:32]}.{secrets.token_hex(8)}.part")
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(name, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(name)
        raise


def stash_upload(data: bytes, original_name: str) -> tuple[str, Path]:
    """Save an uploaded file and return the source key it will be queued under.

    Tasks are keyed by URL and the column is unique, which is what makes
    resubmitting a link idempotent. A local file has no URL, so it gets a
    synthetic one built from its own content: uploading the same bytes twice is
    the same task, exactly as pasting the same link twice is.
    """
    suffix = Path(original_name).suffix.lower() or ".mp3"
    digest = hashlib.sha256(data).hexdigest()
    target = import_dir() / f"{digest}{suffix}"
    write_atomic(target, data)
    # Настоящее имя файла — рядом: сам файл назван по содержимому, и без этого
    # «Кино - Группа крови.mp3» без тегов ложился в фонотеку под хешем.
    target.with_name(f"{digest}{NAME_SUFFIX}").write_text(
        Path(original_name).name, encoding="utf-8"
    )
    return f"file:{digest}", target


NAME_SUFFIX = ".name"


def stashed_upload(source_key: str) -> Path | None:
    digest = source_key.removeprefix("file:")
    matches = sorted(
        path
        for path in import_dir().glob(f"{digest}.*")
        if path.suffix.lower() in library.AUDIO_SUFFIXES
    )
    return matches[0] if matches else None


def stashed_name(source_key: str) -> str | None:
    """Имя, под которым файл загрузили, если оно сохранилось."""
    digest = source_key.removeprefix("file:")
    try:
        return (import_dir() / f"{digest}{NAME_SUFFIX}").read_text(encoding="utf-8") or None
    except OSError:
        return None


def forget_upload(source_key: str) -> None:
    """Убрать загруженный файл и его имя — после того как задача закончилась."""
    digest = source_key.removeprefix("file:")
    for path in import_dir().glob(f"{digest}.*"):
        path.unlink(missing_ok=True)


def import_local_file(tid: int, source: Path, original_name: str) -> Downloaded:
    """Take a file the user dropped in and get it ready for the library half.

    The counterpart to download_to_temp: a different way of obtaining bytes,
    handing over the same thing. Names come from the file's own tags where it
    has them -- a file that arrives already tagged knows better than its
    filename does -- and from the filename where it does not.
    """
    has_space, free_mb = check_disk_space()
    if not has_space:
        raise RuntimeError(
            f"Insufficient disk space: {free_mb}MB free, {config.MIN_FREE_SPACE_MB}MB required"
        )

    # Имя файла — пока не прочли теги; у битого оно так и останется названием.
    db.task_update(tid, status="downloading", title=Path(original_name).stem)

    is_valid, error_msg = validate_audio_integrity(source, from_outside=True)
    if not is_valid:
        raise RuntimeError(error_msg)

    try:
        tags = library.read_tags(source)
    except Exception:
        tags = {}

    artist = (tags.get("artist") or "").strip()
    title = (tags.get("title") or "").strip()
    # read_tags falls back to the file stem so the panel always has something
    # to show. Here that fallback is in the way: a stem is not a title, and
    # treating it as one would leave "Кино - Группа крови" as the track name
    # with no artist ever split out of it.
    if title == source.stem or title == Path(original_name).stem:
        title = ""
    if not artist or not title:
        # "Artist - Title.mp3" is the one filename convention worth reading.
        stem = Path(original_name).stem
        if dash := ARTIST_TITLE_DASH.search(stem):
            guessed_artist, guessed_title = stem[: dash.start()], stem[dash.end() :]
        else:
            guessed_artist, guessed_title = artist or "Unknown Artist", stem
        artist = artist or guessed_artist.strip()
        title = title or guessed_title.strip()

    names = TrackNames(
        fs_artist=sanitize_filename(artist),
        fs_title=sanitize_filename(clean_title(title, for_filename=True)),
        full_artist=artist,
        meta_title=clean_title(title, for_filename=False),
    )
    key = file_sha256(source)[:16]
    # Копия, а не перенос: загруженный файл остаётся в папке импорта, пока
    # задача не закончится. Перенос терял его при перезапуске посреди
    # обработки и при повторной попытке — задача возвращалась, а файла нет.
    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)
    staged = runtime.TMP_DIR / f"{key}_processing{source.suffix.lower() or '.m4a'}"
    shutil.copy2(source, staged)
    return Downloaded(temp_path=staged, names=names, thumbnail=None)


def _replace_of(tid: int) -> str | None:
    """The library path a task replaces, if it is a replacement."""
    rows = db.db_query("SELECT replace_of FROM tasks WHERE id = ?", (tid,))
    return (rows[0]["replace_of"] if rows else None) or None


# Что замена берёт у старого файла. Ссылка на источник, ReplayGain и звук —
# свои, от новой версии.
_KEPT_ATOMS = (
    "\xa9nam",
    "\xa9ART",
    "aART",
    "\xa9alb",
    "trkn",
    "disk",
    "\xa9day",
    "\xa9gen",
    "covr",
)


_BRACKETS = re.compile(r"[(\[]([^)\]]*)[)\]]")


def _fold_title(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е")).split())


# Пометки другой версии: появилась в новом имени — песня уже не та же
# («Song» → «Song (Live)»), и старое имя её бы спрятало.
_VERSION_WORDS = re.compile(
    r"\b(?:live|acoustic|remix|sped|slowed|instrumental|karaoke|cover|demo|version|"
    r"акустик\w*|ремикс\w*|минус\w*|караоке|кавер\w*|демо|версия|лайв|концерт\w*)\b"
)


def _same_song(old_title: str, new_title: str, old_artist: str) -> bool:
    """Новое имя — то же, что старое, только с мусором YouTube вокруг.

    «Cristoforo Colombo» → «Cristoforo Colombo (English Subtitles)» или
    «FRIENDLY THUG 52 NGG - Cristoforo Colombo» — та же песня. А «Как делишки
    (acoustic)» → «Как делишки» — уже другая версия: пометка старого имени
    пропала, и старое имя было бы враньём (рецензия 20.12).
    """
    old_parts = {_fold_title(p) for p in _BRACKETS.findall(old_title)} - {""}
    new_parts = {_fold_title(p) for p in _BRACKETS.findall(new_title)}
    old_base = _fold_title(_BRACKETS.sub(" ", old_title))
    new_base = _fold_title(_BRACKETS.sub(" ", new_title))
    if not old_base or not old_parts <= new_parts:
        return False
    if any(_VERSION_WORDS.search(p) for p in new_parts - old_parts):
        return False
    artists = {_fold_title(old_artist)} | {
        _fold_title(a) for a in re.split(r",|&| feat\.? | ft\.? ", old_artist, flags=re.I)
    }
    return new_base == old_base or any(a and new_base == f"{a} {old_base}" for a in artists)


def _keep_old_names(old_rel: str, new: Path) -> Path | None:
    """Переписать в ``new`` теги старого трека; вернуть, куда класть новый файл.

    Только MP4 → MP4: у других контейнеров теги другие, и замена идёт по-старому,
    со своими именами. Старого файла нет или новая версия — другая песня по
    имени (``_same_song``) — тоже по-старому.
    """
    try:
        old = library.library_track(old_rel)
    except HTTPException:
        return None
    if not old.is_file() or old.suffix.lower() != ".m4a" or new.suffix.lower() != ".m4a":
        return None
    try:
        before = MP4(old)
        after = MP4(new)
        kept: Any = before.tags or {}
        new_tags: Any = after.tags or {}
        old_title = "".join(kept.get("\xa9nam") or [])
        new_title = "".join(new_tags.get("\xa9nam") or [])
        old_artist = "".join(kept.get("\xa9ART") or [])
        if not old_title or not _same_song(old_title, new_title, old_artist):
            return None
        for atom in _KEPT_ATOMS:
            if atom in kept:
                after[atom] = kept[atom]
        after.save()
    except Exception as exc:  # noqa: BLE001 — не вышло: замена со своими именами
        logger.warning("Теги старого трека не перенесены: %s", exc)
        return None
    # Путь — от config.LIBRARY, а не разрешённый: дальше от него берут
    # relative_to(config.LIBRARY), и фонотека по ссылке иначе падала (рецензия).
    return config.LIBRARY / old.relative_to(config.LIBRARY.resolve())


def _names_the_same_file(rel_path: str, target: Path) -> bool:
    """Whether ``target`` is the very file ``rel_path`` names (and it exists)."""
    try:
        return library.library_track(rel_path) == target.resolve()
    except HTTPException:
        return False


def _same_disk(file: Path, folder: Path) -> bool:
    """Переименование файла в папку не копирует (один диск)."""
    return os.stat(file).st_dev == os.stat(folder).st_dev


def _swap_in(staged: Path, target: Path, hold: Path) -> None:
    """``target`` отходит в ``hold``, ``staged`` встаёт на его место; сбой — всё как было."""
    os.replace(target, hold)
    try:
        os.replace(staged, target)
    except BaseException:
        os.replace(hold, target)
        raise


def _drop_copy(staged: Path, original: Path) -> None:
    """Убрать копию рядом с треком; сам скачанный файл не трогать."""
    if staged is not original:
        with suppress(OSError):
            staged.unlink()


def _take_its_place(temp_path: Path, target: Path, tid: int) -> None:
    """Put a replacement where the track it replaces is, under the same name.

    The caller holds runtime.FILE_LOCK. The old file steps aside under a
    hidden name first, so a failed move puts it back as it was; only then
    does it go to the trash, as a deletion would send it.
    """
    runtime.guard_real_library(config.LIBRARY, "replace a track in place")
    relative = target.relative_to(config.LIBRARY)
    hold = target.with_name(f".{target.name}.replaced")
    # Копия между дисками — первой и долгой: пока она идёт, старый файл лежит на
    # своём месте. Убитый тут процесс оставляет только огрызок .part, а трек
    # цел. Потом два быстрых переименования подряд.
    staged = temp_path if _same_disk(temp_path, target.parent) else _copy_beside(temp_path, target)
    if os.path.lexists(hold):
        # Прошлую старую версию корзина не приняла, и она ждёт здесь: второе
        # переименование стёрло бы её. Не берёт и сейчас — замены нет, всё цело.
        # Самого трека при этом нет — в .replaced единственная живая копия: на место.
        try:
            if os.path.lexists(target):
                library.move_to_trash(hold, relative)
            else:
                os.replace(hold, target)
        except BaseException:
            _drop_copy(staged, temp_path)
            raise
    try:
        _swap_in(staged, target, hold)
    except OSError as exc:
        if exc.errno != errno.EXDEV or staged is not temp_path:
            _drop_copy(staged, temp_path)
            raise
        # Номер диска один, а переименовать нельзя (bind-mount, overlayfs).
        # Старый файл уже вернулся на место — копируем рядом и повторяем.
        staged = _copy_beside(temp_path, target)
        try:
            _swap_in(staged, target, hold)
        except BaseException:
            _drop_copy(staged, temp_path)
            raise
    except BaseException:
        _drop_copy(staged, temp_path)
        raise
    if staged is not temp_path:
        with suppress(OSError):  # трек уже на месте; остаток уберёт уборка tmp
            temp_path.unlink()
    try:
        library.move_to_trash(hold, relative)
    except Exception as exc:  # noqa: BLE001 — новая версия уже на месте
        logger.warning(
            "Старая версия %s не ушла в корзину (лежит как %s): %s",
            relative,
            hold.name,
            exc,
            extra={"task_id": tid},
        )
    logger.info("Замена на месте: %s", relative, extra={"task_id": tid})


def _apply_replacement(tid: int, new_path: str) -> bool:
    """Поставить свежескачанный трек на место того, который он заменяет.

    Заменяем не байты файла, а ссылку: новый трек проходит обычный конвейер со
    своими тегами и своим именем, а потом занимает место старого во всех
    подборках. Перезапись байтов сохранила бы путь, но развела бы имя файла с
    содержимым — и расширение могло не совпасть. Совпали имя и расширение —
    новый файл уже лёг на место старого (_take_its_place), и здесь делать
    нечего.

    Старый файл уезжает в корзину, а не стирается: «загрузилась не та версия» —
    это ровно тот случай, когда через день выясняется, что та.
    """
    rows = db.db_query("SELECT replace_of FROM tasks WHERE id = ?", (tid,))
    old_path = (rows[0]["replace_of"] if rows else None) or ""
    if not old_path or old_path == new_path:
        return False
    return swap_into(old_path, new_path, tid)


def swap_into(old_path: str, new_path: str, tid: int | None = None) -> bool:
    """Трек ``new_path`` встаёт на место ``old_path`` во всех подборках, старый —
    в корзину, прослушивания и текст — к новому. False — старый оставлен
    (какую-то подборку не вышло переписать); тогда, если есть задача, в ней
    предупреждение."""
    from . import playlists

    log = {"task_id": tid if tid is not None else "system"}

    # Индекс фонотеки живёт минуту: удалённый за это время файл он ещё
    # отдаёт, и подборки встали бы на пустое место, а старый трек — в корзину.
    if not (config.LIBRARY / new_path).is_file():
        logger.warning("Замена: %s не на месте, %s оставлен", new_path, old_path, extra=log)
        if tid is not None:
            db.task_update(tid, warning=f"Старая версия оставлена: нет файла {new_path}")
        return False

    moved = playlists.swap_everywhere(old_path, new_path)
    # Подборку, которую не вышло переписать, нельзя оставить со строкой на
    # файл в корзине: тогда старая версия остаётся на месте, а человек видит,
    # какие подборки проверить.
    left = playlists.still_pointing_at(old_path)
    if left:
        logger.warning(
            "Замена: %s оставлен — на него всё ещё ссылаются %s",
            old_path,
            ", ".join(left),
            extra=log,
        )
        if tid is not None:
            db.task_update(
                tid,
                warning=f"Старая версия оставлена: не обновились подборки {', '.join(left)}",
            )
        return False
    try:
        # Тот же путь, что и у обычного удаления: файл уезжает в корзину, а
        # пустые папки за ним подчищаются.
        library.delete_track(old_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось убрать заменённый файл %s: %s", old_path, exc, extra=log)
    else:
        # Прослушивания и текст — туда же, куда подборки.
        library.carry_history(old_path, new_path)
    library.remember_swap(old_path, new_path)
    logger.info(
        "Замена: %s → %s, подборок затронуто %d",
        old_path,
        new_path,
        moved,
        extra=log,
    )
    check_by_ear(new_path)
    return True


def check_by_ear(rel: str) -> None:
    """Новую запись — сразу на слух: слышно ли слово, которое глушат (п. 29).

    Только просьба и запуск службы: модель в процессе службы не живёт.
    """
    from . import ear

    try:
        ear.ask(rel)
    except Exception as exc:  # noqa: BLE001 — замена уже сделана
        logger.warning("Проверка на слух не заказана: %s", exc)
        return
    if not config.EAR_UNIT:
        return
    try:
        subprocess.run(
            ["systemctl", "--user", "start", "--no-block", config.EAR_UNIT],
            timeout=10,
            capture_output=True,
            check=False,
            env=runtime.child_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Проверка на слух не запущена: %s", exc)


def replace_with_existing(tid: int, existing: str, own_link: bool = False) -> None:
    """Замена, звук которой уже лежит в фонотеке: старый трек уступает место ``existing``.

    Так бывает, когда ссылку уже качали («Как делишки», 05.11.2026: замена
    акустической версии обычной, которая уже была в фонотеке, отвечала 409) или
    когда клип подменён студийной записью, а она уже есть. Ничего не делает,
    если задача — не замена или заменяет сама себя. ``own_link`` — трек нашёлся
    по самой ссылке задачи, а не по студийной записи вместо клипа.
    """
    old_path = _replace_of(tid)
    if not old_path:
        return
    if old_path == existing and own_link:
        # Ссылка задачи уже в тегах заменяемого трека, а /api/replace такую не
        # принимает: файл поменяла сама эта задача, и службу перезапустили до
        # конца. Доделать, а не говорить «менять нечего».
        from . import repair

        with suppress(Exception):
            after_swap_in_place(existing)
            db.task_update(tid, replace_outcome=1)
        repair.after_replacement(existing, existing)
        return
    if old_path == existing:
        # Клип подменён студийной, а она и есть заменяемый трек: менять нечего.
        with suppress(Exception):
            db.task_update(
                tid, replace_outcome=0, warning="Это и есть заменяемый трек — менять нечего"
            )
        return
    try:
        replaced = _apply_replacement(tid, existing)
    except Exception as exc:  # noqa: BLE001 — как best_effort в ingest_temp_file
        logger.warning("Замена на %s не удалась: %s", existing, exc, extra={"task_id": tid})
        with suppress(Exception):
            db.task_update(
                tid,
                replace_outcome=0,
                warning="Трек уже был в фонотеке, но старый не заменён: см. журнал",
            )
        return
    if replaced:
        from . import repair

        repair.after_replacement(old_path, existing)
    with suppress(Exception):
        if replaced:
            db.task_update(
                tid,
                replace_outcome=1,
                result_path=existing,
                warning=f"Уже был в фонотеке — встал на место старого: {existing}",
            )
        else:
            # Почему — swap_into уже написал в предупреждении.
            db.task_update(tid, replace_outcome=0)


def already_had(path: str) -> str:
    """Готово, но нового трека нет: без этих слов «готово» выглядело потерей
    (в фонотеке он под студийным названием, а не под названием ролика)."""
    return f"Уже был в фонотеке: «{Path(path).stem}»"


def _task_source(tid: int) -> str | None:
    """The link a task was queued for, if it is a web link (uploads are not)."""
    rows = db.db_query("SELECT url FROM tasks WHERE id = ?", (tid,))
    url = rows[0]["url"] if rows else None
    return task_source(url) if url and url.startswith(("http://", "https://")) else None


def ingest_temp_file(
    tid: int,
    temp_path: Path,
    names: TrackNames,
    thumbnail: str | None,
    source_url: str | None = None,
) -> str:
    """Tag a staged file and move it into the library, or discard it as a duplicate.

    The tail of the pipeline, and the only path by which anything reaches the
    library. Returns "stored" or "duplicate"; raises on anything that should
    fail the task.
    """
    db.task_update(tid, status="tagging", artist=names.full_artist, title=names.meta_title)

    # YouTube gives us a title and an uploader; Deezer gives us the album,
    # the track number and the real list of artists. Without this the track
    # lands in a nameless bucket with no position, which is what made every
    # album in the library read "Singles" in the first place.
    hint = db.db_query("SELECT album_hint FROM tasks WHERE id = ?", (tid,))
    album_id = hint[0]["album_hint"] if hint else None
    info, source = enrich.describe(names.full_artist, names.meta_title, album_id)
    if names.doubt and source == "fallback":
        # Nobody vouched for those names: they come from the video alone, and
        # Deezer and MusicBrainz did not know the track (iPhone test 24.10:
        # the channel «Настольгия Жива» as the artist). A later, weightier
        # warning may replace this one.
        db.task_update(tid, warning=f"{names.doubt}: проверь теги («⋯» → «Изменить теги…»)")
    logger.info(
        "Metadata for %r by %r: album=%r track=%s source=%s",
        names.meta_title,
        names.full_artist,
        info.album,
        info.track_number,
        source,
    )

    cover, fmt = None, None
    if info.cover_url:
        cover, fmt = fetch_cover_url(info.cover_url)
    if not cover:
        cover, fmt = fetch_cover(names.fs_artist, names.fs_title, thumbnail)

    # Folder layout is left alone on purpose: albums are grouped by tags,
    # not by directory, so moving files would buy nothing. The folder
    # itself is created under the lock right before the move: deleting the
    # artist's last track meanwhile removes it.
    target_dir = config.LIBRARY / names.fs_artist / "Singles"
    # An imported file keeps its own container; nothing is re-encoded to make
    # the folder uniform, because that would cost quality for tidiness.
    base_target = target_dir / f"{names.fs_title}{temp_path.suffix.lower()}"

    write_tags(temp_path, info, names.meta_title, cover, fmt)
    # Not "source": that name already holds where the metadata came from.
    source_url = source_url or _task_source(tid)
    if source_url:
        write_source(temp_path, source_url)
    # Loudness, so a shuffle does not jump between quiet and loud uploads. A
    # failed measurement only means no ReplayGain tag, never a failed task.
    try:
        loudness.apply(temp_path)
    except Exception as exc:
        logger.warning("ReplayGain not written: %s", exc, extra={"task_id": tid})

    # Замена по ссылке: имя, исполнитель, альбом и обложка — от старого трека,
    # и путь тот же. Имя с YouTube («SAVE DAT ( песни 2024)», «2033 (English
    # Subtitles)») теряло текст песни: каталог по нему не находит (ревью 20.12).
    replace_of = _replace_of(tid)
    kept = _keep_old_names(replace_of, temp_path) if replace_of else None
    if kept is not None:
        base_target = kept
        target_dir = kept.parent  # пустую папку канала не создавать

    if not verify_tags_written(temp_path):
        raise RuntimeError("Metadata write failed verification")

    is_valid, error_msg = validate_audio_integrity(temp_path)
    if not is_valid:
        raise RuntimeError(f"Final validation failed: {error_msg}")

    # Outside the lock: the library index may read every file's tags, and a
    # race here costs at most a missed warning, never a wrong file.
    similar = find_similar_library_track(info.artists, names.meta_title, audio_duration(temp_path))
    # «Похоже на уже имеющийся» про трек, который эта задача и заменяет, —
    # не предупреждение, а суть замены.
    if similar is not None and similar == replace_of:
        similar = None

    # Content-based duplicate detection must happen while holding the same
    # lock as the final move. This prevents concurrent workers from both
    # accepting identical audio.
    with runtime.FILE_LOCK:
        target_dir.mkdir(parents=True, exist_ok=True)
        duplicate = find_duplicate_library_file(temp_path)

        if duplicate is not None:
            logger.info(
                f"Duplicate content detected; keeping existing file "
                f"{duplicate} and discarding temporary file {temp_path}",
                extra={"task_id": tid},
            )
            temp_path.unlink()
            twin = str(duplicate.relative_to(config.LIBRARY))
            # Путь близнеца — результат задачи: без него готовая задача без
            # пути навсегда отказывала той же ссылке, даже когда близнеца
            # удалили (см. api_import._can_requeue).
            with suppress(Exception):
                db.task_update(tid, result_path=twin, warning=already_had(twin))
        elif replace_of is not None and _names_the_same_file(replace_of, base_target):
            # Замена с тем же именем и расширением — на место старой: путь не
            # меняется ни у подборок, ни у очереди на телефоне, ни у
            # скачанного. Раньше — «… (1)» рядом.
            twin = None
            final_target = base_target
            _take_its_place(temp_path, base_target, tid)
        else:
            # Same filename + different content is allowed.
            # Preserve the existing collision-safe naming behavior.
            twin = None
            final_target = unique_path(base_target)
            move_atomic(temp_path, final_target)

    if twin is not None:
        # Замена звуком, который уже лежит в фонотеке: старый трек уступает
        # место близнецу. Раньше задача кончалась «готово», а старый трек
        # оставался в подборках — замена молча не происходила.
        replace_with_existing(tid, twin)
        return "duplicate"

    # Файл уже в фонотеке. Всё, что дальше, — довесок: упавший шаг только
    # пишется в журнал. Ошибка задачи здесь значила бы повтор и второй файл
    # рядом с первым, а старый трек замены так и остался бы в подборках.
    def best_effort(what: str, step: Callable[[], object]) -> bool:
        try:
            step()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Stored %s, but %s failed: %s", final_target, what, exc, extra={"task_id": tid}
            )
            return False
        return True

    # a new track must show up in search now
    best_effort("the index refresh", library.invalidate_library_index)

    # Measure it now rather than waiting for the next full pass, so a track
    # added today can be placed by tempo tonight. It runs in its own bounded
    # scope, not in this process.
    from . import analysis

    best_effort("the analysis", lambda: analysis.analyse_track(str(final_target)))

    # Миниатюры строки и плитки — сразу: первый показ трека их не ждёт.
    from . import thumbs

    best_effort("the thumbnails", lambda: thumbs.prepare(final_target))

    # Куда лёг файл — нужно для замены трека: подмену нельзя искать по артисту
    # и названию, иначе в корзину уедет не тот. От того же config.LIBRARY, из
    # которого путь собран: против resolve() одной стороны это падало, когда
    # LIBRARY_PATH — ссылка или относительный путь.
    relative = str(final_target.relative_to(config.LIBRARY))
    best_effort("saving the path", lambda: db.task_update(tid, result_path=relative))
    if similar:
        # Kept on purpose: it may be a better recording, and which one to keep
        # is the listener's call. The panel shows this next to the task.
        logger.warning(
            "Stored %s, but the library already has a similar track: %s",
            relative,
            similar,
            extra={"task_id": tid},
        )
        best_effort(
            "the similar-track warning",
            lambda: db.task_update(
                tid, warning=f"Похоже на уже имеющийся трек: {similar}", similar_to=similar
            ),
        )
    if replace_of is not None:
        outcome = {"replaced": False}

        def replace() -> None:
            # Тот же путь — файл уже лёг на место старого (_take_its_place).
            outcome["replaced"] = relative == replace_of or _apply_replacement(tid, relative)

        if relative == replace_of:
            # Путь прежний, а длина другая: #EXTINF в подборках — новый.
            from . import playlists

            best_effort("the playlist lengths", lambda: playlists.refresh_lengths(relative))

        if not best_effort("the replacement", replace):
            # Видно в панели: иначе «готово» читалось бы как «заменено».
            best_effort(
                "the replacement warning",
                lambda: db.task_update(
                    tid, warning="Трек добавлен, но старый не заменён — см. журнал"
                ),
            )
        best_effort(
            "the replacement outcome",
            lambda: db.task_update(tid, replace_outcome=int(outcome["replaced"])),
        )
        if outcome["replaced"]:
            from . import repair

            if relative == replace_of:
                best_effort("the in-place mark", lambda: after_swap_in_place(relative))
            repair.after_replacement(replace_of, relative)

    # Текст — сразу, чтобы он был уже при первом включении. В своём потоке:
    # на промахе это несколько запросов к чужому каталогу, и ждать их незачем
    # ни очереди скачиваний, ни остановке службы. Не вышло — трек подберёт
    # обход фонотеки.
    best_effort(
        "the lyrics lookup",
        threading.Thread(
            target=_lyrics_for_new_track, args=(relative,), name="lyrics-new", daemon=True
        ).start,
    )
    return "stored"


def after_swap_in_place(relative: str) -> None:
    """Новый звук лёг под прежним путём, мимо swap_into: проверить его на слух
    (рецензия 21.12), а телефону — перекачать без общего предела."""
    check_by_ear(relative)
    db.db_exec(
        "INSERT OR REPLACE INTO replaced_in_place(path, at) VALUES (?, ?)",
        (relative, time.time()),
    )


def _lyrics_for_new_track(relative: str) -> None:
    from . import lyrics

    try:
        lyrics.for_track(relative)
    except Exception as exc:  # noqa: BLE001 — текст не стоит упавшего потока
        logger.info("Текст для нового трека не получен: %s", exc)
