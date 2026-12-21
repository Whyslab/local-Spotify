"""Бегущие строки для текстов без времени (ревью 20.12.2026, п. 28).

У ~400 треков каталог знает только слова. Модель распознавания слушает трек
(scripts/time_lyrics.py, ночью) и говорит, какое слово когда прозвучало; здесь
услышанное накладывается на настоящий текст: берётся только время, слова
остаются из текста. Не расслышанные строки между расслышанными получают время
по длине. Расслышано мало — текст остаётся как был, без времени.

Пороги подобраны 21.12 на 21 треке с известным временем (поэтому в жизни будет
хуже): прошли 11, у них типичная ошибка строки 0,1–0,8 с, дальше 3 с — не
больше 3 % строк трека.
"""

from __future__ import annotations

import difflib
import functools
import itertools
import json
import re
import statistics
import time

from . import library, lyrics

LINES_MIN = 0.65  # доля строк, где расслышана хотя бы треть слов
WORDS_MIN = 0.5  # доля расслышанных слов
GAP_MAX = 12  # строк подряд без времени
LINE_HEARD = 0.34
FEWEST_LINES = 6
# Правила сменились — отказанные по старым переслушать.
VERSION = 1

_FUZZY = 0.65  # похожесть, с которой слова считаются одним («чё» и «чо»)
_SKIP_TEXT = -0.12
_SKIP_HEARD = -0.06
_WORD_SECONDS = 0.28  # сколько в среднем занимает слово до первого расслышанного
_LINE_SECONDS = 3.0  # строка до первой расслышанной, если соседей не сравнить
_STEP = 0.05  # строки не встают в один миг

# (слово, начало, конец)
Heard = list[tuple[str, float, float]]


def text_lines(plain: str) -> list[str]:
    """Строки, которые поют: без пустых и без пометок «[Припев]»."""
    lines = (line.strip() for line in plain.splitlines())
    return [line for line in lines if _tokens(re.sub(r"\[[^\]]*\]", " ", line))]


def language(plain: str) -> str:
    low = plain.lower()
    if len(re.findall("[іїєґ]", low)) > len(re.findall("[ыэъё]", low)):
        return "uk"
    return "ru" if len(re.findall("[а-я]", low)) >= len(re.findall("[a-z]", low)) else "en"


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower().replace("ё", "е"))


@functools.lru_cache(200_000)
def _alike(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if min(len(a), len(b)) < 3:
        return 0.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return ratio if ratio >= _FUZZY else 0.0


def _matched(lines: list[str], heard: Heard) -> dict[int, list[tuple[int, float]]]:
    """Строка → [(номер слова в ней, когда прозвучало)]: лучшее наложение двух
    последовательностей слов без перестановок (Нидлман — Вунш)."""
    text = [(i, k, w) for i, line in enumerate(lines) for k, w in enumerate(_tokens(line))]
    said = [(t, start) for word, start, _end in heard for t in _tokens(word)]
    width = len(said)
    row = [j * _SKIP_HEARD for j in range(width + 1)]
    back = [bytearray([2]) * (width + 1)]
    for i in range(1, len(text) + 1):
        now = [i * _SKIP_TEXT] + [0.0] * width
        step = bytearray([1]) * (width + 1)
        word = text[i - 1][2]
        for j in range(1, width + 1):
            best, how = row[j] + _SKIP_TEXT, 1
            if now[j - 1] + _SKIP_HEARD > best:
                best, how = now[j - 1] + _SKIP_HEARD, 2
            alike = _alike(word, said[j - 1][0])
            if alike and row[j - 1] + alike >= best:
                best, how = row[j - 1] + alike, 3
            now[j], step[j] = best, how
        row = now
        back.append(step)
    out: dict[int, list[tuple[int, float]]] = {}
    i, j = len(text), width
    while i and j:
        how = back[i][j]
        if how == 3:
            out.setdefault(text[i - 1][0], []).append((text[i - 1][1], said[j - 1][1]))
        i -= how != 2
        j -= how != 1
    return {line: sorted(words) for line, words in out.items()}


def fit(lines: list[str], heard: Heard, duration: float) -> tuple[list[dict], dict]:
    """(строки со временем, насколько расслышано); мало — строк нет."""
    counts = [len(_tokens(line)) for line in lines]
    got = _matched(lines, heard)
    at: list[float | None] = [None] * len(lines)
    for i, words in got.items():
        if len(words) / counts[i] >= LINE_HEARD:
            first, when = words[0]
            at[i] = when - _WORD_SECONDS * first
    gap = run = 0
    for when_ in at:
        run = run + 1 if when_ is None else 0
        gap = max(gap, run)
    known = [i for i, when_ in enumerate(at) if when_ is not None]
    quality = {
        "lines": round(len(known) / len(lines), 2) if lines else 0.0,
        "words": round(sum(map(len, got.values())) / max(1, sum(counts)), 2),
        "gap": gap,
        # Начало голоса нужно переходу «как диджей» (lyrics.first_voice).
        "first": bool(known) and known[0] == 0,
    }
    if (
        len(lines) < FEWEST_LINES
        or quality["lines"] < LINES_MIN
        or quality["words"] < WORDS_MIN
        or gap > GAP_MAX
    ):
        return [], quality
    # Сколько обычно длится строка в этой песне — для краёв, где соседа нет.
    steps = [
        (float(at[b] or 0) - float(at[a] or 0)) / (b - a)
        for a, b in itertools.pairwise(known)
        if float(at[b] or 0) > float(at[a] or 0)
    ]
    usual = statistics.median(steps) if steps else _LINE_SECONDS
    out = [0.0] * len(lines)
    for i in range(len(lines)):
        mine = at[i]
        if mine is None:
            before = max((k for k in known if k < i), default=None)
            after = min((k for k in known if k > i), default=None)
            if before is None:
                assert after is not None  # known не пуст: LINES_MIN
                mine = float(at[after] or 0) - usual * (after - i)
            elif after is None:
                mine = float(at[before] or 0) + usual * (i - before)
            else:
                share = sum(counts[before:i]) / sum(counts[before:after])
                a, b = float(at[before] or 0), float(at[after] or 0)
                mine = a + (b - a) * share
        out[i] = mine
    # Порядок строк — из текста, и всё внутри трека, с обеих сторон.
    low = 0.0
    for i, when in enumerate(out):
        out[i] = low = max(when, low)
        low += _STEP
    high = max(duration - _STEP, 0.0)
    for i in range(len(out) - 1, -1, -1):
        out[i] = high = max(min(out[i], high), 0.0)
        high -= _STEP
    return [{"at": round(t, 2), "line": line} for t, line in zip(out, lines, strict=True)], quality


def _cached(rel: str) -> dict | None:
    try:
        cached = json.loads(lyrics._key(rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cached if isinstance(cached, dict) else None


def due() -> list[dict]:
    """Треки с текстом без времени, которые ещё не слушали; свежие — первыми."""
    jobs = []
    for row in library.library_index():
        cached = _cached(row["path"])
        if not cached or not cached.get("found") or cached.get("synced"):
            continue
        plain = str(cached.get("plain") or "")
        if (cached.get("timing") or {}).get("v") == VERSION or not row.get("duration"):
            continue
        if len(text_lines(plain)) < FEWEST_LINES:
            continue
        jobs.append(
            {
                "path": row["path"],
                "plain": plain,
                "language": language(plain),
                "duration": float(row["duration"]),
                "added": row.get("added") or 0,
            }
        )
    return sorted(jobs, key=lambda job: -job["added"])


def begin(job: dict) -> None:
    """Отметить «слушаем»: не дослушали — второй раз не начинать."""
    _note(job, {"v": VERSION, "at": time.time(), "ok": False, "unfinished": True}, [])


def _note(job: dict, timing: dict, synced: list[dict]) -> bool:
    with lyrics._store_lock:
        cached = _cached(job["path"])
        if not cached or cached.get("synced") or cached.get("plain") != job["plain"]:
            return False
        cached["timing"] = timing
        if synced:
            cached["synced"] = synced
            # Время — этого файла, а не записи из каталога (ear.synced_for сверяет).
            cached["matched"] = {**(cached.get("matched") or {}), "duration": job["duration"]}
        lyrics._write(job["path"], cached)
    return True


def apply(job: dict, heard: Heard) -> dict | None:
    """Записать время строк (или «расслышано мало»). None — пока слушали, текст
    сменился или у него появилось своё время: чужое не трогаем."""
    synced, quality = fit(text_lines(job["plain"]), heard, job["duration"])
    timing = {"v": VERSION, "at": time.time(), "ok": bool(synced), **quality}
    return timing if _note(job, timing, synced) else None
