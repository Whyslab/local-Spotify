#!/usr/bin/env python3
"""Library tracks against F_ckCensor's uncensored copies: find the muted ones.

F_ckCensor (github.com/S4YN3X/F_ckCensor) patches the Yandex Music client; its
data (github.com/fcensor-data) is ~2100 uncensored MP3s of Russian rap keyed by
Yandex track ID, plus ~540 uncensored synced lyrics. The Yandex API answers 451
from here, so the names come from the data repo's README table instead.

For each library track whose artist, title and length match an entry, this
downloads the uncensored copy and compares the two with ``adder.censor`` (the
same quarter-second voice/bass comparison studio_audit uses). A voice muted in
the file and present in the uncensored copy makes it "censored". Nothing is
replaced during the check: the report has a "yours, then theirs" clip of every
place found, and ``--apply`` swaps only what the owner has listened to (or all
"censored" minus ``--skip``). The swap is upgrade_audio's: tags, cover, path and
the "added" date stay, the old file goes to BACKUP first. The MP3 is encoded to
AAC 256k, because the path -- and with it playlists and history -- ends in .m4a.

Lyrics: where the data has an uncensored LRC and the library's cached text has
asterisks (or there is none), ``--apply-lyrics`` stores it as a text chosen by
hand, which the LRCLIB backfill never overwrites. Only when the file is the
same recording within a second: synced lines from another cut would run off.

    .venv/bin/python scripts/fcensor_audit.py --limit 5     # a first taste
    .venv/bin/python scripts/fcensor_audit.py               # the whole library
    .venv/bin/python scripts/fcensor_audit.py --apply --skip "A/Singles/x.m4a"
    .venv/bin/python scripts/fcensor_audit.py --apply-lyrics
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import upgrade_audio as ua  # noqa: E402  (the swap)

from adder import censor, config, library, lyrics  # noqa: E402

logger = logging.getLogger("fcensor_audit")

DATA = Path.home() / ".local" / "share" / "local-Spotify" / "fcensor-audit"
STATE = DATA / "state.json"
BACKUP = DATA / "backup"
WORK = DATA / "work"
KEEP = DATA / "keep"  # uncensored copies waiting for --apply
CLIPS = DATA / "clips"
LRC = DATA / "lyrics"
CACHE = DATA / "source"
REPORT = DATA / "report.html"
LOCK = DATA / "lock"

LIST_URL = (
    "https://raw.githubusercontent.com/fcensor-data/FkCensorData/refs/heads/main/list_v2.json"
)
README_URL = "https://raw.githubusercontent.com/fcensor-data/FkCensorData/refs/heads/main/README.md"
# Every address comes from someone else's JSON: only this owner's raw files.
ALLOWED = "https://raw.githubusercontent.com/fcensor-data/"
CACHE_HOURS = 24
TIMEOUT = 60
MAX_BYTES = 40 * 1024 * 1024
PAUSE_SECONDS = 0.5
AGENT = "local-Spotify fcensor_audit (personal music library)"

LENGTH_SLACK = 5.0  # seconds between the file and the entry's known length
MANY_OTHER_SECONDS = 3.0
MOST_MUTES = 25
LYRICS_LAG = 1.0  # synced lines are moved over only within this offset
CLIP_PAD = 2.5
CLIPS_PER_TRACK = 3
AAC_BITRATE = "256k"
# A clean edit is often cut together anew: a few tens of milliseconds gone here
# and there («BADMAN (БЕЗ МАТА)»: the offset steps from 0.26 to 0.52 s), so one
# offset for the whole song finds it "another mix". Chunks aligned one by one
# tell that apart from a really different recording.
CHUNK_SECONDS = 4.0
CHUNK_STEP = 5.0
CHUNK_SEARCH = 1.5  # seconds each chunk may move against its neighbour's offset
CHUNK_SAME = 0.75
EDITED_SHARE = 0.7  # this share of chunks alike: the same song, edited
LOCAL_RATE = 8000
# Groups whose uncensored copy is kept for --apply (the last three only with --only).
KEPT_GROUPS = ("censored", "censored-edit", "listen", "edited")

GROUPS = {
    "censored": (
        "replace",
        "Заменить: у вас заглушено, и на этом месте в тексте мат или наркотики",
    ),
    "censored-edit": (
        "keep",
        "Похоже на цензуру, но трек перемонтирован — послушать, заменить через --only",
    ),
    "listen": ("keep", "Послушать: у вас тише или иначе, но текст этого не подтверждает"),
    "theirs-muted": ("keep", "Оставить: в их копии тише, ваш файл лучше"),
    "edited": ("keep", "Послушать: тот же трек, но перемонтирован (так часто делают «без мата»)"),
    "other-mix": ("keep", "Другое сведение или версия — автоматика не решает"),
    "other-length": ("keep", "Другая длина — другая версия, не сравнивалось"),
    "marked": ("keep", "В названии пометка цензуры, а чистой копии в базе нет"),
    "same": ("keep", "Совпадает с чистой копией — у вас без цензуры"),
    "failed": ("keep", "Не проверен (сбой)"),
}

# A title that says it is the censored cut, or hides a word under asterisks.
_MARKED = re.compile(r"без\s+мата|\bclean\b|censored|\w\*+\w", re.IGNORECASE)
# Tails that are the uploader's, not the song's: «(БЕЗ МАТА)», «(Альбом «X», 2022)»,
# «( , 2021)», «(1)», «(English Subtitles)», «FlexStarMusic - Audio».
_TAILS = re.compile(
    r"\s*[(\[](?:[^)\]]*\b(?:без\s+мата|без\s+цензуры|uncensored|explicit|clean|альбом|album"
    r"|subtitles|remaster(?:ed)?)\b[^)\]]*|\s*,?\s*\d{4}\s*|\d)[)\]]"
    r"|\s+flexstarmusic.*$|\s+-\s+audio$|\s+без\s+мата$",
    re.IGNORECASE,
)
_PROD = re.compile(r"\s+(?:\(|\[)?prod\.?\s+by\b.*$", re.IGNORECASE)
_ROW = re.compile(
    r"^\|[^|]*\|\s*\[(?P<title>.+?)\]\(https://music\.yandex\.ru/track/(?P<id>\d+)\)\s*"
    r"\|(?P<artists>.*)\|\s*$"
)
_ARTIST = re.compile(r"\[(.+?)\]\(https://music\.yandex\.ru/artist/")


@dataclass
class Entry:
    id: str
    title: str
    artists: list[str]
    seconds: float | None
    audio: str | None
    lyrics: str | None
    words: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.words = title_words(self.title)


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


def safe_url(raw: str) -> str | None:
    """``raw.githubusercontent.com/fcensor-data/...`` from their JSON, as a full
    address -- or None when it points anywhere else. A query is allowed only
    as their cache-buster ``?v=<digits>``; escapes and fragments never."""
    url = raw if raw.startswith("https://") else "https://" + raw.lstrip("/")
    address, _, query = url.partition("?")
    if query and not re.fullmatch(r"v=\d+", query):
        return None
    if not address.startswith(ALLOWED) or ".." in address:
        return None
    if any(c in url for c in " \t\r\n\\%#"):
        return None
    return url


class _SameOwnerRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if safe_url(newurl) != newurl:
            raise ValueError(f"redirect to a foreign address: {newurl[:80]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameOwnerRedirects)


def fetch(url: str, target: Path) -> Path:
    if safe_url(url) != url:
        raise ValueError(f"not an allowed address: {url[:80]}")
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    with _OPENER.open(request, timeout=TIMEOUT) as response, partial.open("wb") as out:
        got = 0
        while chunk := response.read(1 << 16):
            got += len(chunk)
            if got > MAX_BYTES:
                raise ValueError("larger than any song")
            out.write(chunk)
    partial.replace(target)
    return target


def fetch_cached(url: str, name: str, refresh: bool) -> Path:
    target = CACHE / name
    fresh = target.is_file() and time.time() - target.stat().st_mtime < CACHE_HOURS * 3600
    if refresh or not fresh:
        try:
            fetch(url, target)
        except OSError as exc:
            if not target.is_file():
                raise
            logger.warning("%s: using the copy from before (%s)", name, exc)
    return target


def parse_readme(text: str) -> dict[str, tuple[str, list[str]]]:
    """Yandex track ID -> (title, artists) from the README's track table."""
    names: dict[str, tuple[str, list[str]]] = {}
    tracks = text.split("## Подменяемые альбомы")[0]
    for line in tracks.splitlines():
        found = _ROW.match(line)
        if not found:
            continue
        title = html.unescape(found["title"]).replace("\\*", "*").replace("\\", "")
        artists = [html.unescape(a).replace("\\", "") for a in _ARTIST.findall(found["artists"])]
        names[found["id"]] = (title, artists)
    return names


def load_entries(listing: dict, names: dict[str, tuple[str, list[str]]]) -> dict[str, Entry]:
    entries: dict[str, Entry] = {}
    source = (listing.get("sources") or [{}])[0]
    for storage in source.get("tracksStorages") or []:
        template = str(storage.get("urlTemplate") or "")
        for item in storage.get("trackIds") or []:
            track_id = str(item.get("id") if isinstance(item, dict) else item)
            if track_id not in names or not track_id.isdigit():
                continue  # restored tracks with made-up IDs have no name to match
            ms = item.get("durationMs") if isinstance(item, dict) else None
            title, artists = names[track_id]
            entries[track_id] = Entry(
                track_id,
                title,
                artists,
                ms / 1000 if isinstance(ms, (int, float)) else None,
                safe_url(template.replace("%%", track_id)) if "%%" in template else None,
                None,
            )
    for track_id, extra in (source.get("tracks") or {}).items():
        raw = ((extra or {}).get("__fckCensor") or {}).get("lyrics")
        if not raw or track_id not in names:
            continue
        url = safe_url(str(raw))
        if track_id in entries:
            entries[track_id].lyrics = url
        else:
            title, artists = names[track_id]
            entries[track_id] = Entry(track_id, title, artists, None, None, url)
    return entries


# ---------------------------------------------------------------------------
# Matching names
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower().replace("ё", "е")
    return text.replace("&lt;", "<").replace("&amp;", "&").replace("−", "-")


def bare_title(title: str) -> str:
    value = lyrics._JUNK.sub("", lyrics.clean_title(_norm(title)))
    for _ in range(3):
        value = _TAILS.sub("", value)
    return _PROD.sub("", value).strip()


def title_words(title: str) -> list[str]:
    """Words in Latin letters, «*» kept inside a word: «С*кси» stays one word."""
    words = re.findall(r"[\w*]+", bare_title(title))
    return [w.translate(lyrics._LATIN) for w in words if w.strip("*")]


def _word_fits(ours: str, theirs: str) -> bool:
    if "*" not in theirs:
        return ours == theirs
    # «по*уй», «бл**ь»: each run of asterisks stands for one to four letters.
    parts = [re.escape(part) for part in re.split(r"\*+", theirs)]
    pattern = ".{1,4}".join(parts)
    return re.fullmatch(pattern, ours) is not None


def _variants(ours: str, artist: str) -> list[list[str]]:
    return [title_words(v) for v in dict.fromkeys(lyrics.title_variants(ours, artist) + [ours])]


def _fits(variants: list[list[str]], wanted: list[str]) -> bool:
    return bool(wanted) and any(
        len(mine) == len(wanted) and all(map(_word_fits, mine, wanted)) for mine in variants
    )


def same_title(ours: str, theirs: str, artist: str = "") -> bool:
    return _fits(_variants(ours, artist), title_words(theirs))


def find_entry(entries: list[Entry], artist: str, title: str, seconds: float | None) -> list[Entry]:
    """Entries for this track, the closest in length first."""
    variants = _variants(title, artist)
    found = [
        e
        for e in entries
        if _fits(variants, e.words) and lyrics._same_artist(artist, " ".join(e.artists))
    ]

    def distance(e: Entry) -> float:
        return abs(e.seconds - seconds) if e.seconds and seconds else LENGTH_SLACK / 2

    return sorted(found, key=distance)


def is_marked(path: Path, title: str) -> bool:
    return bool(_MARKED.search(title) or _MARKED.search(path.stem))


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def verdict(compared: dict) -> tuple[str, str]:
    """(group, why) for a file against an uncensored copy of the same song.

    In ``compared["spots"]`` "file" is muted in the library file and "studio"
    in the second recording -- here the uncensored copy.
    """
    spots = compared["spots"]
    muted_file = [s for s in spots if s[2] == "file"]
    muted_theirs = [s for s in spots if s[2] == "studio"]
    other = sum(end - start for start, end, kind in spots if kind == "other")
    if compared["overall"] < censor.SAME_MIX or len(muted_file) + len(muted_theirs) > MOST_MUTES:
        return "other-mix", f"сходство {compared['overall']:.2f} — другое сведение"
    if muted_file and not muted_theirs:
        return "muted", "у вас тише: " + places(muted_file)
    if muted_theirs and not muted_file:
        return "theirs-muted", "в их копии тише: " + places(muted_theirs)
    if muted_file and muted_theirs:
        return "listen", "голос отличается: у вас тише в " + places(muted_file)
    if other >= MANY_OTHER_SECONDS:
        return "listen", f"отличается в {len(spots)} местах ({clock(other)})"
    return "same", ""


def clock(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def places(spots: list, limit: int = 6) -> str:
    shown = ", ".join(clock(s[0]) for s in spots[:limit])
    return shown + (f" и ещё {len(spots) - limit}" if len(spots) > limit else "")


def _cached_text(cached: dict) -> str:
    plain = cached.get("plain") or ""
    return plain or " ".join(x.get("line") or "" for x in cached.get("synced") or [])


def censored_text(rel_path: str) -> bool:
    """The cached lyrics hide words under asterisks, or there are none.

    «Текст убран» is the owner's decision and stays; so does a text chosen by
    hand, unless it is starred itself."""
    try:
        cached = json.loads(lyrics._key(rel_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if cached.get("removed"):
        return False
    if not cached.get("found") and not cached.get("chosen"):
        return True
    return bool(re.search(r"\w\*+\w|\*{2,}", _cached_text(cached)))


def cached_synced(rel_path: str) -> tuple[list[dict], bool]:
    """(synced lines, timed to the release). LRCLIB's lines are timed to the
    released recording -- like the uncensored copy -- and only a text pasted
    by hand follows the file itself."""
    try:
        cached = json.loads(lyrics._key(rel_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], True
    if cached.get("removed"):
        return [], True
    return list(cached.get("synced") or []), cached.get("via") != "manual"


def words_at(spots: list, synced: list[dict], lag_at) -> list[str]:
    """For each muted place, the swear or drug word on its line ('' if none).

    ``lag_at(t)``: the offset of the text's recording at the file's ``t``."""
    found = []
    for start, end, _kind in spots:
        lag = lag_at(start)
        found.append(censor.word_in_lines(synced, start - lag, end - lag, censor.hits) or "")
    return found


# ---------------------------------------------------------------------------
# One track
# ---------------------------------------------------------------------------


def _clip_name(relative: str, at: float) -> str:
    return hashlib.sha1(f"{relative}@{at}".encode()).hexdigest()[:16] + ".mp3"


def local_alignment(path: Path, theirs: Path) -> list[tuple[float, float, float]]:
    """(time in the file, offset of theirs, correlation) for every chunk."""
    import numpy as np

    a = censor.decode_mono(path, LOCAL_RATE).astype(np.float64)
    b = censor.decode_mono(theirs, LOCAL_RATE).astype(np.float64)
    size, search = int(CHUNK_SECONDS * LOCAL_RATE), int(CHUNK_SEARCH * LOCAL_RATE)
    found = []
    for start in range(0, len(a) - size, int(CHUNK_STEP * LOCAL_RATE)):
        x = a[start : start + size]
        lo, hi = max(0, start - search), min(len(b), start + size + search)
        y = b[lo:hi]
        if len(y) < size or not x.any():
            continue
        n = 1 << int(np.ceil(np.log2(len(x) + len(y))))
        dots = np.fft.irfft(np.fft.rfft(y, n) * np.conj(np.fft.rfft(x, n)), n)[: len(y) - size + 1]
        sums = np.concatenate([[0.0], np.cumsum(y * y)])
        energy = (sums[size:] - sums[:-size])[: len(dots)]
        corr = dots / np.sqrt(energy * np.dot(x, x) + 1e-12)
        best = int(np.argmax(corr))
        # Offset as censor.compare has it: the file's t is theirs' t - lag.
        found.append((start / LOCAL_RATE, (start - (lo + best)) / LOCAL_RATE, float(corr[best])))
    return found


def warp(
    theirs: Path, chunks: list[tuple[float, float, float]], target: Path, seconds: float
) -> Path:
    """Their recording laid onto the file's timeline, chunk by chunk.

    Each CHUNK_STEP stretch of the file takes theirs at the offset its chunk
    found (a chunk that matched nothing borrows its neighbour's), so that
    censor.compare, which knows one offset only, compares like with like.
    """
    import numpy as np

    rate = censor.RATE
    b = censor.decode_mono(theirs, rate)
    good = [c for c in chunks if c[2] >= CHUNK_SAME] or chunks
    pieces = []
    step = int(CHUNK_STEP * rate)
    total = int(seconds * rate)
    for index, (start, _lag, _corr) in enumerate(chunks):
        lag = min(good, key=lambda c: (abs(c[0] - start), -c[2]))[1]
        # The last chunk runs on to the end of the file.
        length = step if index < len(chunks) - 1 else max(step, total - int(start * rate))
        begin = int(round((start - lag) * rate))
        piece = b[max(0, begin) : max(0, begin + length)]
        if begin < 0:
            piece = np.concatenate([np.zeros(min(-begin, length), np.float32), piece])
        pieces.append(np.pad(piece, (0, max(0, length - len(piece))))[:length])
    sound = np.concatenate(pieces).astype(np.float32) if pieces else np.zeros(0, np.float32)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(rate), "-ac", "1", "-i", "-",
         str(target)],
        input=sound.tobytes(), check=True, capture_output=True, timeout=120,
    )  # fmt: skip
    return target


def make_clips(
    relative: str, path: Path, theirs: Path, places_: list[tuple[float, float, float]]
) -> list[str]:
    """«yours, a beat of silence, theirs» around each (start, end, offset)."""
    names = []
    for start, end, lag in places_[:CLIPS_PER_TRACK]:
        at = max(0.0, start - CLIP_PAD, lag)  # theirs starts at at - lag: not before 0
        length = end - start + 2 * CLIP_PAD
        name = _clip_name(relative, start)
        CLIPS.mkdir(parents=True, exist_ok=True)
        graph = (
            "[0:a]aformat=sample_rates=44100:channel_layouts=stereo,loudnorm[a];"
            "[1:a]aformat=sample_rates=44100:channel_layouts=stereo,loudnorm[b];"
            "[2:a]acopy[s];[a][s][b]concat=n=3:v=0:a=1[o]"
        )
        done = subprocess.run(
            ["ffmpeg", "-v", "error", "-y",
             "-ss", f"{at:.2f}", "-t", f"{length:.2f}", "-i", str(path),
             "-ss", f"{at - lag:.2f}", "-t", f"{length:.2f}", "-i", str(theirs),
             "-f", "lavfi", "-t", "0.6", "-i", "anullsrc=r=44100:cl=stereo",
             "-filter_complex", graph, "-map", "[o]", "-b:a", "160k", str(CLIPS / name)],
            capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
        )  # fmt: skip
        if done.returncode == 0:
            names.append(name)
    return names


def _hear_first(spots: list, lag_at) -> list[tuple[float, float, float]]:
    """Muted places first, then the rest: the clips are the evidence."""
    ordered = sorted(spots, key=lambda s: (s[2] == "other", s[0]))
    return [(s, e, lag_at(s)) for s, e, _kind in ordered]


def audit_one(relative: str, path: Path, tags: dict, entry: Entry) -> dict:
    stamp = list(ua._stamp(path.stat()))
    base: dict = {
        "id": entry.id,
        "their_title": f"{', '.join(entry.artists)} — {entry.title}",
        "stamp": stamp,
    }
    seconds = tags.get("duration")
    if entry.seconds and seconds and abs(entry.seconds - seconds) > LENGTH_SLACK:
        return {**base, "group": "other-length",
                "why": f"у вас {clock(seconds)}, у них {clock(entry.seconds)}"}  # fmt: skip
    if entry.audio is None:
        return {**base, "group": "failed", "why": "у записи нет адреса звука"}
    WORK.mkdir(parents=True, exist_ok=True)
    # Their synced lyrics (timed to their recording) first, the library's cache
    # (timed to the file) otherwise: the word on a muted line is the proof.
    synced: list[dict] = []
    text_is_theirs = False
    if entry.lyrics:
        try:
            lrc = fetch(entry.lyrics, LRC / f"{entry.id}.lrc").read_text("utf-8", "replace")
            synced, text_is_theirs = lyrics.parse_synced(lrc), True
        except Exception as exc:
            logger.warning("  their lyrics not fetched: %s", exc)
    if not synced:
        synced, text_is_theirs = cached_synced(relative)
    theirs = fetch(entry.audio, WORK / f"{entry.id}.mp3")
    warped = WORK / f"{entry.id}.warped.wav"
    edited = False
    try:
        compared = censor.compare(path, theirs)
        if not compared["studio_seconds"]:
            return {**base, "group": "failed", "why": "их файл не читается"}
        group, why = verdict(compared)
        # Lengths alike in name only (no durationMs): another cut, not a mute.
        file_len, their_len = compared["file_seconds"], compared["studio_seconds"]
        if abs(file_len - their_len) > LENGTH_SLACK:
            group, why = "other-length", f"у вас {clock(file_len)}, у них {clock(their_len)}"
        lag = compared.get("lag", 0.0)
        alike: list[tuple[float, float, float]] = []  # set for an edit: offsets by chunk
        clip_offset = 0.0  # what is left of the lag once an edit is laid onto the file

        def lag_at(t: float) -> float:
            return min(alike, key=lambda c: abs(c[0] - t))[1] if alike else lag

        def clip_lag(t: float) -> float:
            return lag_at(t) + clip_offset if alike else lag

        if group == "other-mix":
            chunks = local_alignment(path, theirs)
            similar = [c for c in chunks if c[2] >= CHUNK_SAME]
            if chunks and len(similar) >= EDITED_SHARE * len(chunks):
                edited, alike = True, similar
                lags = [c[1] for c in alike]
                shift = f"перемонтирован (сдвиг {min(lags):+.2f}…{max(lags):+.2f} с)"
                laid = warp(theirs, chunks, warped, file_len)
                compared = {**censor.compare(path, laid), "edited": True}
                group, why = verdict(compared)
                group, why = ("edited" if group != "muted" else "muted"), f"{shift}; {why}"
                clip_offset = compared.get("lag", 0.0)
        if group == "muted":
            muted = [s for s in compared["spots"] if s[2] == "file"]
            if not synced:
                # As the service does: LRCLIB, by the length of the uncensored
                # recording (the text is timed to the release). Paced inside.
                try:
                    synced = censor.synced_lyrics(tags["artist"], tags["title"], their_len) or []
                    text_is_theirs = True
                except Exception as exc:
                    logger.warning("  LRCLIB: %s", exc)
            text_lag = lag_at if text_is_theirs else (lambda _t: 0.0)
            words = words_at(muted, synced, text_lag) if synced else [""] * len(muted)
            proven = [(s, w) for s, w in zip(muted, words, strict=True) if w]
            if proven:
                shown = ", ".join(f"«{w}» {clock(s[0])}" for s, w in proven[:4])
                group = "censored-edit" if edited else "censored"
                why = f"{why}; текст подтверждает {len(proven)} из {len(muted)}: {shown}"
            else:
                group = "listen"
                why += "; " + ("в тексте на этих местах мата нет" if synced else "текста нет")
        clips = (
            # From their file itself: the warped copy is 16 kHz mono, for comparing
            # only -- cut from it, a good recording sounded like a telephone.
            make_clips(relative, path, theirs, _hear_first(compared["spots"], clip_lag))
            if group in KEPT_GROUPS
            else []
        )
        KEEP.mkdir(parents=True, exist_ok=True)
        kept = KEEP / f"{entry.id}.mp3"
        if group in KEPT_GROUPS:
            shutil.copy2(theirs, kept)
    finally:
        theirs.unlink(missing_ok=True)
        warped.unlink(missing_ok=True)
    result = {**base, "group": group, "why": why, "compared": compared, "clips": clips}
    # Synced lines fit only the same cut, in step within a second.
    if entry.lyrics and not edited and group in ("same", "censored", "theirs-muted"):
        result["lyrics_url"] = entry.lyrics
        result["lyrics_fit"] = abs(compared.get("lag", 0.0)) <= LYRICS_LAG
    return result


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def take_lock():
    import fcntl

    DATA.mkdir(parents=True, exist_ok=True)
    handle = LOCK.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def load_source(refresh: bool) -> list[Entry]:
    listing = json.loads(fetch_cached(LIST_URL, "list_v2.json", refresh).read_text("utf-8"))
    names = parse_readme(fetch_cached(README_URL, "README.md", refresh).read_text("utf-8"))
    entries = list(load_entries(listing, names).values())
    with_audio = sum(1 for e in entries if e.audio)
    with_lyrics = sum(1 for e in entries if e.lyrics)
    logger.info("F_ckCensor: %d named, %d with audio, %d with lyrics", len(entries), with_audio,
                with_lyrics)  # fmt: skip
    return entries


def audit(root: Path, state: dict, entries: list[Entry], args: argparse.Namespace) -> int:
    done = 0
    for path in sorted(root.rglob("*.m4a")):
        relative = str(path.relative_to(root))
        if args.only and relative != args.only:
            continue
        previous = state.get(relative, {})
        # "marked" is asked again every run: the list may have the song by now.
        checked = (
            previous.get("group") not in (None, "failed", "marked")
            and not previous.get("lyrics_retry")
            and not args.again
        )
        if checked and previous.get("stamp") == list(ua._stamp(path.stat())):
            continue
        try:
            tags = library.read_tags(path)
        except Exception as exc:
            logger.warning("%s: unreadable for now (%s)", relative, exc)
            continue
        artist, title = tags["artist"], tags["title"]
        matches = find_entry(entries, artist, title, tags.get("duration"))
        if not matches:
            if previous.get("group") == "marked":
                state.pop(relative)
            if is_marked(path, title):
                state[relative] = {"group": "marked", "why": "пометка в названии",
                                   "stamp": list(ua._stamp(path.stat()))}  # fmt: skip
            continue
        if args.limit is not None and done >= args.limit:
            break
        done += 1
        logger.info("%s  <->  %s", relative, matches[0].id)
        entry: dict
        try:
            entry = audit_one(relative, path, tags, matches[0])
        except Exception as exc:
            logger.warning("  failed: %s", exc)
            entry = {"group": "failed", "why": str(exc)[:200], "id": matches[0].id}
        entry["artist"], entry["title"] = artist, title
        entry["marked"] = is_marked(path, title)
        if entry.get("lyrics_url") and entry.get("lyrics_fit") and censored_text(relative):
            if (LRC / f"{entry['id']}.lrc").is_file():
                entry["lyrics_ready"] = True
            else:
                entry["lyrics_retry"] = True  # asked again on the next run
        state[relative] = entry
        logger.info("  -> %s %s", entry["group"], entry.get("why", ""))
        ua.save_state(state, STATE)
        time.sleep(PAUSE_SECONDS)
    ua.save_state(state, STATE)
    return 0


def to_m4a(source: Path, target: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-map", "0:a:0", "-c:a", "aac",
         "-b:a", AAC_BITRATE, "-movflags", "+faststart", str(target)],
        check=True, capture_output=True, timeout=600, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    return target


def decided_to_keep(database: Path) -> set[str]:
    """«Оставить мою» in the player (adder/uncensored.py) holds here too."""
    if not database.exists():
        return set()
    con = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'uncensored_decisions'"
        ).fetchone():
            return set()  # an older database: nobody has decided anything yet
        rows = con.execute("SELECT path FROM uncensored_decisions WHERE decision = 'kept'")
        return {path for (path,) in rows}
    finally:
        con.close()


def apply(root: Path, state: dict, args: argparse.Namespace) -> int:
    """Swap every "censored" verdict, except the ones named with --skip.

    A track named with --only is the owner's decision after listening and is
    swapped whatever its group, as long as its uncensored copy was kept."""
    ua.BACKUP = BACKUP
    skip = set(args.skip or [])
    if not args.only:
        skip |= decided_to_keep(args.db)
    changed = 0
    for relative, entry in sorted(state.items()):
        group = entry.get("group")
        if relative in skip or not entry.get("id"):
            continue
        if args.only:
            if relative != args.only or group not in KEPT_GROUPS:
                continue
        elif group != "censored":
            continue
        path, kept = root / relative, KEEP / f"{entry['id']}.mp3"
        if not path.is_file() or not kept.is_file():
            logger.warning("%s: file or uncensored copy is gone, skipped", relative)
            continue
        if list(ua._stamp(path.stat())) != entry.get("stamp"):
            logger.warning("%s: changed since the check, skipped (run it again)", relative)
            continue
        WORK.mkdir(parents=True, exist_ok=True)
        staged = WORK / f"{entry['id']}.m4a"
        try:
            to_m4a(kept, staged)
            ua.swap(path, staged, f"https://music.yandex.ru/track/{entry['id']}", root, args.db,
                    same_recording=False)  # fmt: skip
        except Exception as exc:
            logger.warning("%s: not swapped (%s)", relative, exc)
            staged.unlink(missing_ok=True)
            continue
        entry["group_before"], entry["group"] = group, "replaced"
        entry["stamp"] = list(ua._stamp(path.stat()))
        state[relative] = entry
        ua.save_state(state, STATE)
        changed += 1
        logger.info("%s: swapped (%s)", relative, entry.get("why", ""))
    # One copy may serve two files (a song in an album and in singles): only
    # copies nothing waiting needs any more go.
    needed = {e.get("id") for e in state.values() if e.get("group") in KEPT_GROUPS}
    for kept in KEEP.glob("*.mp3") if KEEP.is_dir() else []:
        if kept.stem not in needed:
            kept.unlink(missing_ok=True)
    logger.info("Swapped %d", changed)
    return 0


def apply_lyrics(state: dict, args: argparse.Namespace) -> int:
    skip = set(args.skip or [])
    stored = 0
    for relative, entry in sorted(state.items()):
        if not entry.get("lyrics_ready") or entry.get("lyrics_done") or relative in skip:
            continue
        if args.only and relative != args.only:
            continue
        source = LRC / f"{entry['id']}.lrc"
        if not source.is_file() or not censored_text(relative):
            continue
        row = {"title": entry.get("title", ""), "artist": entry.get("artist", "")}
        result = lyrics._result({"syncedLyrics": source.read_text("utf-8", "replace")}, row,
                                "fcensor")  # fmt: skip
        if not result["found"]:
            continue
        result["chosen"] = True
        result["via"] = "fcensor"
        lyrics._store(relative, result)
        entry["lyrics_done"] = True
        state[relative] = entry
        stored += 1
        logger.info("%s: lyrics stored", relative)
    ua.save_state(state, STATE)
    logger.info("Lyrics stored %d", stored)
    return 0


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def report(state: dict) -> str:
    groups: dict[str, list[tuple[str, dict]]] = {}
    for relative, entry in sorted(state.items(), key=lambda kv: kv[0].lower()):
        groups.setdefault(entry.get("group", "failed"), []).append((relative, entry))
    rows = [
        "<p>Чистые копии — из базы F_ckCensor. В отрывке сначала ваш файл, "
        "пауза, потом их копия. Если у них слово есть, а у вас тишина или звук "
        "— это цензура.</p>"
    ]
    for group in [*GROUPS, "replaced"]:
        items = groups.get(group, [])
        if not items:
            continue
        action, title = GROUPS.get(group, ("done", "Уже заменено"))
        rows.append(f'<h2 class="{action}">{html.escape(title)} — {len(items)}</h2>')
        if group == "same":
            rows.append("<details><summary>список</summary><ul>")
            rows += [f"<li>{html.escape(r)}</li>" for r, _ in items]
            rows.append("</ul></details>")
            continue
        rows.append("<table><tr><th>Трек</th><th>Что</th><th>Послушать</th></tr>")
        for relative, entry in items:
            why = entry.get("why", "")
            if entry.get("marked"):
                why += " · в названии пометка цензуры"
            if entry.get("lyrics_ready") and not entry.get("lyrics_done"):
                why += " · есть чистый текст"
            audio = "".join(
                f'<audio controls preload="none" src="clips/{html.escape(n)}"></audio>'
                for n in entry.get("clips", [])
            )
            link = ""
            if entry.get("id"):
                url = f"https://music.yandex.ru/track/{entry['id']}"
                theirs = html.escape(entry.get("their_title", ""))
                link = f'<br><small><a href="{url}">{theirs}</a></small>'
            rows.append(
                f"<tr><td>{html.escape(relative)}{link}</td><td>{html.escape(why)}</td>"
                f"<td>{audio}</td></tr>"
            )
        rows.append("</table>")
    lyrics_ready = [
        r for r, e in state.items() if e.get("lyrics_ready") and not e.get("lyrics_done")
    ]
    rows.append(f"<h2>Чистые тексты к записи (--apply-lyrics) — {len(lyrics_ready)}</h2>")
    rows.append(
        "<ul>" + "".join(f"<li>{html.escape(r)}</li>" for r in sorted(lyrics_ready)) + "</ul>"
    )
    return "\n".join(rows)


def counts(state: dict) -> dict[str, int]:
    found: dict[str, int] = {}
    for entry in state.values():
        found[entry.get("group", "?")] = found.get(entry.get("group", "?"), 0) + 1
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--library", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=ua.REPO / "adder" / "adder.db")
    parser.add_argument("--limit", type=int, default=None, help="stop after this many matches")
    parser.add_argument("--only", default=None, help="one track, by library-relative path")
    parser.add_argument("--again", action="store_true", help="check already checked tracks again")
    parser.add_argument("--refresh", action="store_true", help="download the list even if fresh")
    parser.add_argument("--report", action="store_true", help="only write report.html")
    parser.add_argument("--apply", action="store_true", help="swap every 'censored' verdict")
    parser.add_argument("--apply-lyrics", action="store_true", help="store the uncensored lyrics")
    parser.add_argument("--skip", action="append", help="a path --apply leaves alone")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    lock = take_lock()
    if lock is None:
        logger.error("Another run is going on (%s); this one stops.", LOCK)
        return 3
    root = args.library or config.LIBRARY
    WORK.mkdir(parents=True, exist_ok=True)
    for stale in WORK.glob("*"):
        stale.unlink(missing_ok=True)
    state = ua.load_state(STATE)
    code = 0
    if args.apply:
        code = apply(root, state, args)
    elif args.apply_lyrics:
        code = apply_lyrics(state, args)
    elif not args.report:
        code = audit(root, state, load_source(args.refresh), args)
    REPORT.write_text(
        '<!doctype html><meta charset="utf-8"><title>Цензура: сверка с F_ckCensor</title>\n'
        + report(state),
        encoding="utf-8",
    )
    logger.info("Totals: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts(state).items())))
    logger.info("Report: %s", REPORT)
    return code


if __name__ == "__main__":
    sys.exit(main())
