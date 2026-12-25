"""Добивает обложки для всех треков без covr-тега: iTunes -> Deezer -> видео.

Поиск обложки — тот же, что у службы при добавлении трека (ingest.get_hd_cover
и Deezer через enrich), а не своя копия: копия уже разошлась с оригиналом и не
проверяла ни совпадение песни, ни то, что пришла действительно картинка.

Запуск из корня репозитория:

    .venv/bin/python -m adder.fix_covers
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from mutagen.mp4 import MP4, MP4Cover

# Run as "python adder/fix_covers.py", sys.path[0] is adder/ itself, where
# adder/queue.py would shadow the standard library's queue. Point it at the
# repository root instead, which is what "python -m adder.fix_covers" gets.
if not __package__:
    sys.path[0] = str(Path(__file__).resolve().parent.parent)

from adder import config, enrich, ingest, runtime  # noqa: E402


def find_cover(artist: str, title: str):
    """(bytes, fmt) or None: iTunes first, then the album cover Deezer knows."""
    data, fmt = ingest.get_hd_cover(artist, title)
    if data:
        return data, fmt
    info = enrich.lookup(artist, title)
    if info and info.cover_url:
        data, fmt = ingest.fetch_cover_url(info.cover_url)
        if data:
            return data, fmt
    return None


_VIDEO_ID = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/)([\w-]{11})(?![\w-])")
# The player shows square covers; a video's picture is wide, with the cover in
# the middle and bars or a blur at the sides.
# hqdefault is 4:3 with black bars above and below the wide picture: the square
# is cut from the picture between them.
SQUARES = {
    "maxresdefault": r"crop=min(iw\,ih):min(iw\,ih)",
    "hqdefault": "crop=ih*3/4:ih*3/4",
}


def video_cover(audio: MP4) -> tuple[bytes, str] | None:
    """The middle square of the picture of the video the track came from.

    Small artists are in neither catalogue (14 of 14 on 2026-12-21), while the
    video they were added from nearly always shows the cover."""
    source = ""
    tags: dict = dict(audio.tags or {})
    for key, value in tags.items():
        if key.lower() == f"----:com.apple.itunes:{ingest.SOURCE_TAG}".lower() and value:
            source = bytes(value[0]).decode("utf-8", "replace")
    found = _VIDEO_ID.search(source)
    if not found:
        return None
    for name, square_of in SQUARES.items():
        data, fmt = ingest.fetch_cover_url(f"https://i.ytimg.com/vi/{found[1]}/{name}.jpg")
        square = as_jpeg(data, square_of) if data and fmt else None
        if square:
            return square, "jpg"
    return None


def as_jpeg(data: bytes, picture: str = "null") -> bytes | None:
    """The same picture as a real JPEG (ffmpeg), or None if it cannot be read.

    ``picture`` is an ffmpeg video filter: "null" keeps the picture as it is."""
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                # Only image demuxers: the bytes come from a file's tags, and
                # format probing could pick one that fetches URLs or reads files.
                "-f",
                "image2pipe",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-vf",
                picture,
                "-q:v",
                "2",
                "-f",
                "mjpeg",
                "pipe:1",
            ],
            input=data,
            capture_output=True,
            timeout=60,
            env=runtime.child_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = result.stdout
    return out if result.returncode == 0 and ingest.image_format(out) == "jpg" else None


def backfill(library: Path, delay: float, sleep=time.sleep) -> tuple[int, int]:
    """Add covers to every M4A without one. Returns (added, not found).

    A cover that is not really a JPEG or PNG counts as none: before 2026-09-24
    the service embedded YouTube's WebP thumbnails labelled JPEG, which the
    browser shows but ffmpeg and phone players may not. For those a
    real cover is looked up first; failing that the same picture is re-encoded.
    """
    files = sorted(library.rglob("*.m4a"))
    missing: list[tuple[Path, MP4, bytes | None]] = []
    broken = 0
    for f in files:
        try:
            audio = MP4(f)
        except Exception:
            continue
        covers = audio.get("covr")
        if not covers:
            missing.append((f, audio, None))
        elif ingest.image_format(bytes(covers[0])) is None:
            missing.append((f, audio, bytes(covers[0])))
            broken += 1

    print(f"Всего файлов: {len(files)} | без обложек: {len(missing) - broken} | битых: {broken}")
    ok = miss = 0
    for i, (f, audio, old) in enumerate(missing, 1):
        artist = (audio.get("\xa9ART") or [f.parent.parent.name])[0]
        title = (audio.get("\xa9nam") or [f.stem])[0]

        try:
            found = _give_cover(f, audio, old, artist, title)
        except Exception as exc:  # noqa: BLE001 — один файл (удалён, занят, битый) не рвёт обход
            print(f"[{i}/{len(missing)}] СБОЙ {artist} - {title}: {exc}")
            found = False
        if found:
            ok += 1
            print(f"[{i}/{len(missing)}] OK   {artist} - {title}")
        else:
            miss += 1
            print(f"[{i}/{len(missing)}] MISS {artist} - {title}")
        # Защита от rate-limit iTunes. Из службы sleep — это
        # shutdown_event.wait, и True значит «служба останавливается».
        if sleep(delay):
            break

    print(f"\nГотово: обложек добавлено {ok}, не найдено {miss}")
    return ok, miss


def _give_cover(f: Path, audio: MP4, old: bytes | None, artist: str, title: str) -> bool:
    cover = find_cover(artist, title)
    if not cover and old:
        converted = as_jpeg(old)
        cover = (converted, "jpg") if converted else None
    if not cover:
        cover = video_cover(audio)
    if not cover:
        return False
    data, fmt = cover
    fmt_c = MP4Cover.FORMAT_PNG if fmt == "png" else MP4Cover.FORMAT_JPEG
    # Reloaded right before saving (a tool may have swapped the file since the
    # scan), and the mtime put back: the library reads it as the track's
    # "added" date, and a new cover is not a new track.
    fresh = MP4(f)
    stamp = f.stat()
    fresh["covr"] = [MP4Cover(data, imageformat=fmt_c)]
    fresh.save()
    os.utime(f, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    return True


def main():
    backfill(config.LIBRARY, config.DELAY_BETWEEN_TRACKS)


if __name__ == "__main__":
    main()
