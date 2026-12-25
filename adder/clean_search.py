"""Где ещё искать запись без цензуры и как взять из неё одно слово (25.12.2026).

YouTube Music знает песню студийной, клипом и парой загрузок — и часто все они
заглушены одинаково. Чистая тогда живёт в старых перезаливах YouTube и на
SoundCloud, под чужим названием и чуть ускоренная (опыт 24.12: 48 песен). Здесь
её ищут широко: лишнее отсеет сравнение звука (``splice.speed`` — та же ли это
запись), а не название.

SoundCloud отдаёт 128 кбит/с со срезанным верхом, поэтому целиком такие версии
на место файла не идут — из них берётся только слово.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import analysis, config, ingest, runtime

logger = logging.getLogger(__name__)

NEAR_SECONDS = 8.0  # длина версии против нашей; ускоренная короче — см. NEAR_SHARE
NEAR_SHARE = 0.045
YOUTUBE_MAX = 3
SOUNDCLOUD_MAX = 4
SPLICE_TIMEOUT = 600
LONGEST = 10 * 60  # с: длиннее — счёт слова не влезает в отведённую память

# Не та песня или нарочно другая: замедленная, минус, кавер, реакция.
_OTHER = re.compile(
    r"slowed|reverb|nightcore|sped|speed ?up|ускорен|замедлен|без мата|минус|instrumental"
    r"|инструментал|karaoke|караоке|cover|кавер|\blive\b|концерт|\b8d\b|bass ?boost|реакц|reaction"
    r"|разбор|\bclean\b|censored|ремикс|remix|mashup|мэшап|tik ?tok|snippet|сниппет|type beat"
    r"|guitar|на гитаре|1 ?час|1 ?hour|tutorial|как сделать|parody|пароди",
    re.IGNORECASE,
)
_CYRILLIC = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
_SOUNDS = "a.b.v.g.d.e.e.zh.z.i.y.k.l.m.n.o.p.r.s.t.u.f.h.ts.ch.sh.sch..y..e.yu.ya"
_LATIN = str.maketrans(dict(zip(_CYRILLIC, _SOUNDS.split("."), strict=True)))


@dataclass(frozen=True)
class Version:
    """Как studio.Found, но адрес — любой."""

    video_id: str
    title: str
    duration: float | None
    kind: str  # "upload" | "soundcloud"
    url: str
    explicit: bool = False


def _words(text: str) -> list[str]:
    return re.sub(r"[^\w]+", " ", text.lower().replace("ё", "е")).split()


def _core(title: str) -> str:
    """Название без скобок, продюсера и гостей."""
    bare = re.sub(r"\(.*?\)|\[.*?\]", " ", title)
    return re.split(r"\b(?:prod|feat|ft)\b", bare, flags=re.IGNORECASE)[0].strip() or title


def same_name(found: str, wanted: str) -> bool:
    """Название — про ту же песню: все слова на месте (с опечаткой) или то же латиницей."""
    want, have = _words(_core(wanted)), _words(found)
    if not want or not have:
        return False

    def close(a: str, b: str, limit: float) -> bool:
        return difflib.SequenceMatcher(None, a, b).ratio() > limit

    if all(any(close(word, other, 0.8) for other in have) for word in want):
        return True
    latin = " ".join(want).translate(_LATIN)
    size = len(want)
    return any(
        close(latin, " ".join(have[i : i + size]).translate(_LATIN), 0.8)
        for i in range(len(have) - size + 1)
    )


def _search(prefix: str, query: str, count: int) -> list[dict] | None:
    """Строки выдачи yt-dlp; None — поиск не ответил."""
    done = ingest.run_yt_dlp(
        [*ingest.ytdlp_base(), "-J", "--flat-playlist", f"{prefix}{count}:{query}"], timeout=90
    )
    if done.returncode != 0:
        logger.info("Поиск %s «%s»: %s", prefix, query, ingest.ytdlp_error(done.stderr))
        return None
    try:
        return [e for e in json.loads(done.stdout or "{}").get("entries") or [] if e]
    except ValueError:
        return None


def versions(artist: str, title: str, seconds: float, have: set[str]) -> list[Version] | None:
    """Чем ещё может быть чистая запись: сперва SoundCloud (не тратит предел
    YouTube), внутри — ближние по длине. None — не ответил ни один поиск."""
    first = artist.split("•")[0].split(",")[0].strip()
    name = _core(title)
    everyone = artist.replace("•", " ").replace(",", " ")
    asked = [
        ("soundcloud", "scsearch", f"{first} {name}", 15),
        ("upload", "ytsearch", f"{everyone} {name}", 15),
        ("upload", "ytsearch", f"{first} {name} без цензуры", 10),
    ]
    if everyone.strip() != first:  # перезаливают и под именем гостя
        asked.insert(1, ("soundcloud", "scsearch", f"{everyone} {name}", 10))
    slack = max(NEAR_SECONDS, seconds * NEAR_SHARE)
    found: dict[str, Version] = {}
    answered = False
    for kind, prefix, query, count in asked:
        entries = _search(prefix, query, count)
        if entries is None:
            continue
        answered = True
        for entry in entries:
            key, label = str(entry.get("id") or ""), str(entry.get("title") or "")
            length = entry.get("duration")
            # id идёт в имя файла, адрес — в yt-dlp: оба только ожидаемого вида.
            if not re.fullmatch(r"[\w-]{1,24}", key) or key in have or key in found:
                continue
            if not isinstance(length, int | float) or abs(length - seconds) > slack:
                continue
            if _OTHER.search(label) and not _OTHER.search(title):
                continue
            if not same_name(label, title):
                continue
            if kind == "soundcloud":
                url = str(entry.get("webpage_url") or entry.get("url") or "")
                if not re.match(r"https://(?:api(?:-v2)?\.)?soundcloud\.com/", url):
                    continue
            else:
                url = f"https://www.youtube.com/watch?v={key}"
            found[key] = Version(key, label, float(length), kind, url)
    if not answered:
        return None
    ordered = sorted(found.values(), key=lambda v: abs((v.duration or 0) - seconds))
    return [v for v in ordered if v.kind == "soundcloud"][:SOUNDCLOUD_MAX] + [
        v for v in ordered if v.kind == "upload"
    ][:YOUTUBE_MAX]


def splice(file: Path, clean: Path, out: Path, words: list, lines: list) -> dict:
    """``splice.rescue`` отдельным процессом с пределом памяти:
    {"places", "slope", "grade"} или {"why": почему не вышло}."""
    job = {"file": str(file), "clean": str(clean), "out": str(out), "words": words, "lines": lines}
    try:
        done = subprocess.run(
            analysis.bounded([sys.executable, "-m", "adder.splice"]),
            input=json.dumps(job, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=SPLICE_TIMEOUT,
            cwd=runtime.PROJECT.parent,
            env=runtime.child_env(),
        )
        answer = json.loads(done.stdout.strip().splitlines()[-1])
    except subprocess.TimeoutExpired:
        answer = {"why": "считал слишком долго"}
    except (OSError, ValueError, IndexError) as exc:
        logger.warning("Вставка слова: %s", exc)
        answer = {"why": "счёт не удался"}
    if "places" not in answer:
        out.unlink(missing_ok=True)
    return answer


def fits(seconds: float) -> bool:
    limit = config.MAX_DURATION_MINUTES * 60
    return 40 <= seconds <= min(LONGEST, limit or LONGEST)
