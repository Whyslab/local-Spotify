"""Треки не из фонотеки — для умного перемешивания «как в Spotify».

Умное перемешивание раньше подмешивало только своё: треки фонотеки, которых
нет в подборке. Просили другого — чтобы в очереди звучало и то, чего в
фонотеке нет вовсе, но что подходит. Решения, принятые 22.09.2026:

* **Доля — примерно один трек из трёх.** Как у Spotify: своё узнаётся, новое
  заметно.
* **Скачанное лежит во временном кэше**, а не в фонотеке. Живёт 30 дней после
  последнего прослушивания и удаляется само. Понравилось — кнопка «в фонотеку»
  отправляет файл обычным путём импорта, с тегами и обложкой.
  Иначе фонотека росла бы сама, и ненужное пришлось бы вычищать руками.

Что подходит, решает Deezer: похожие артисты и их популярные треки (см.
``similar``). Версию на YouTube выбирает длительность из Deezer: клип со
вставками, концерт и кавер на пять секунд не попадают, а автовыбор без этой
проверки однажды уже набил фонотеку концертниками.

Скачивание идёт в фоне, заранее: плеер просит следующие два трека, пока
играет текущий. Трек, который не успел или не смог скачаться, плеер
пропускает — очередь не встаёт.

Путь такого трека в очереди — ``outside:<ключ>``. Ключ — 16 шестнадцатеричных
знаков, и ничего другого после приставки не принимается: путь приходит из
сети, и превратить его в файл вне кэша должно быть нельзя.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import random
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

import httpx

from . import config, db, ingest, runtime, similar, taste

logger = logging.getLogger(__name__)

PREFIX = "outside:"
# Сколько подмешивать в умное перемешивание и радио — выключатель
# «Подмешивать новое» (разбор 19.11.2026). Одна настройка на всё: и на новое
# (чего нет в фонотеке), и на своё со стороны, когда перемешивают подборку.
# По умолчанию выключено: за две недели из 107 подкачанных чужих треков в
# фонотеку не взяли ни одного, а треть очереди чужого делала умное
# неслушабельным. «Треть» — как было до выключателя.
MIX_SHARES = {"off": 0.0, "few": 1 / 6, "on": 1 / 3}
MIX_DEFAULT = "off"
_MIX_KEY = "outside_mix"


def mix_level() -> str:
    """Выбранное «Подмешивать новое»: off, few или on."""
    try:
        rows = db.db_query("SELECT value FROM settings WHERE key = ?", (_MIX_KEY,))
    except sqlite3.Error:
        return MIX_DEFAULT
    value = rows[0]["value"] if rows else MIX_DEFAULT
    return value if value in MIX_SHARES else MIX_DEFAULT


def set_mix_level(level: str) -> None:
    if level not in MIX_SHARES:
        raise ValueError(level)
    db.db_exec("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (_MIX_KEY, level))


def ban(key: str) -> None:
    """«Не предлагать»: этот трек больше не подмешивается."""
    meta = read_meta(key) or {}
    db.db_exec(
        "INSERT OR REPLACE INTO outside_banned(key, artist, title, at) VALUES(?, ?, ?, ?)",
        (key, meta.get("artist") or "", meta.get("title") or "", time.time()),
    )


def banned() -> set[str]:
    try:
        return {row["key"] for row in db.db_query("SELECT key FROM outside_banned")}
    except sqlite3.Error:
        return set()


def mix_share() -> float:
    """Доля очереди, отданная треками не из подборки (и не из фонотеки)."""
    return MIX_SHARES[mix_level()]


KEEP_SECONDS = 30 * 24 * 3600
# Неудача запоминается на неделю: ролик с проверкой возраста завтра не
# станет доступнее, а дёргать YouTube на каждом перемешивании незачем.
FAILED_SECONDS = 7 * 24 * 3600
# Кандидат, которого так и не попросили скачать, через неделю забывается.
# Не раньше: очередь, открытая на телефоне, может ждать своего часа днями, а
# забытый кандидат скачать уже нельзя — плеер его только пропустит.
WANTED_SECONDS = 7 * 24 * 3600

# Насколько длительность ролика может разойтись с Deezer. Тишина в начале и
# конце даёт секунду-две; клип со вставкой или концерт — десятки.
DURATION_TOLERANCE = 5
SEARCH_RESULTS = 8

# Сколько артистов очереди спрашивать о похожих и сколько похожих брать у
# каждого. Ответы кэшируются навсегда, так что дорого только в первый раз.
SEED_LIMIT = 12
NEIGHBOURS_PER_SEED = 6
# Сколько секунд перемешивание готово ждать Deezer. Что не успело, досчитается
# в фоне и попадёт в кэш — к следующему разу.
CANDIDATE_BUDGET = 3.0
# Ночной прогрев кэша (warm_cache): сколько минут можно спрашивать Deezer.
# Юнит music-shelves: 30 мин на всё; экспорт ~1 мин, граф артистов — до 12 и
# ещё минуты на последнем артисте. Шесть минут оставляют запас (рецензия 25.11).
WARM_BUDGET = 6 * 60
# Подряд столько неотвеченных — Deezer лежит или квота кончилась: хватит.
WARM_FAILURES = 5

_KEY = re.compile(r"^[0-9a-f]{16}$")

# Популярных на артиста: десять (раньше пять — и умное предлагало одни и те же).
TOP_LIMIT = 10
TOP_KIND = similar.top_kind(TOP_LIMIT)

# «Каждый раз свежие» (решение 02.12.2026) — что из нового не предлагать:
# показанное за SHOWN_REST дней; пропущенное в первые 30 с или убранное из
# очереди — SKIPPED_REST дней; дослушанное — DONE_REST дней, потом может вернуться.
SHOWN_REST = 4 * 86400
SKIPPED_REST = 60 * 86400
DONE_REST = 7 * 86400

# Слова, которые выдают не ту версию. Проверяются по названию ролика, но
# только если их нет в названии самого трека: «Live Forever» — не концерт.
_UNWANTED = re.compile(
    r"\b(live|concert|концерт|karaoke|караоке|cover|кавер|react|reacts|reaction|reacting|реакция"
    r"|remix|ремикс|sped up|speed up|slowed|nightcore|8d|instrumental|минус"
    r"|bass boosted|разбор|tutorial|how to play|mashup|мэшап)\b"
)


def _dir() -> Path:
    return runtime.OUTSIDE_DIR


def key_for(artist: str, title: str) -> str:
    who = similar.primary(artist).strip().lower()
    what = (title or "").strip().lower()
    return hashlib.sha1(f"{who}|{what}".encode()).hexdigest()[:16]


def track_key(path: str) -> str | None:
    """Ключ из пути очереди, или None, если это не трек со стороны."""
    if not path or not path.startswith(PREFIX):
        return None
    key = path[len(PREFIX) :]
    return key if _KEY.fullmatch(key) else None


def is_outside(path: str) -> bool:
    return bool(path) and path.startswith(PREFIX)


# ---------------------------------------------------------------------------
# Кэш на диске: <ключ>.json — что это и в каком состоянии, <ключ>.m4a — звук
# ---------------------------------------------------------------------------

_META_LOCK = threading.Lock()


def _meta_path(key: str) -> Path:
    return _dir() / f"{key}.json"


def _audio_path(key: str) -> Path:
    return _dir() / f"{key}.m4a"


def read_meta(key: str) -> dict | None:
    try:
        return json.loads(_meta_path(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_meta(key: str, meta: dict) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    target = _meta_path(key)
    # Своё имя на процесс и поток: ночной скрипт подборки пишет те же файлы,
    # что и служба, а замок _META_LOCK — только внутри процесса.
    temporary = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)


def _update_meta(key: str, **fields) -> dict:
    with _META_LOCK:
        meta = read_meta(key) or {}
        meta.update(fields)
        _write_meta(key, meta)
        return meta


def remember(found: list[dict]) -> None:
    """Записать кандидатов, чтобы их можно было попросить скачать.

    Уже известных не трогает: скачанный трек не должен снова стать «нужным»,
    а неудачный — попытаться ещё раз раньше срока.
    """
    now = time.time()
    with _META_LOCK:
        for item in found:
            if read_meta(item["key"]) is not None:
                continue
            _write_meta(
                item["key"],
                {
                    "artist": item["artist"],
                    "title": item["title"],
                    "duration": item.get("duration"),
                    "album": item.get("album") or "",
                    "cover": item.get("cover") or "",
                    "status": "wanted",
                    "at": now,
                },
            )


def status(key: str) -> str:
    """wanted | pending | ready | failed | unknown."""
    meta = read_meta(key)
    if meta is None:
        return "unknown"
    state = meta.get("status") or "wanted"
    if state == "ready" and not _audio_path(key).is_file():
        return "wanted"
    if state != "ready" and key in _pending:
        return "pending"
    return state


def audio_file(key: str) -> Path | None:
    """Файл готового трека. Отмечает, что его слушают, — не чаще раза в час,
    чтобы перемотка не переписывала метаданные на каждый запрос."""
    path = _audio_path(key)
    meta = read_meta(key)
    if meta is None or meta.get("status") != "ready" or not path.is_file():
        return None
    if time.time() - (meta.get("used") or 0) > 3600:
        _update_meta(key, used=time.time())
    return path


def cleanup(now: float | None = None) -> int:
    """Убрать отслужившее. Возвращает, сколько записей удалено."""
    now = time.time() if now is None else now
    folder = _dir()
    if not folder.is_dir():
        return 0
    removed = 0
    with _META_LOCK:
        for meta_path in folder.glob("*.json"):
            key = meta_path.stem
            meta = read_meta(key)
            if meta is None:
                meta_path.unlink(missing_ok=True)
                _audio_path(key).unlink(missing_ok=True)
                removed += 1
                continue
            state = meta.get("status")
            if state == "ready":
                seen = max(meta.get("used") or 0, meta.get("fetched") or 0, meta.get("at") or 0)
                age = now - seen
                limit = KEEP_SECONDS
            elif state == "failed":
                age, limit = now - (meta.get("failed_at") or meta.get("at") or 0), FAILED_SECONDS
            else:
                age, limit = now - (meta.get("at") or 0), WANTED_SECONDS
            if age > limit and key not in _pending:
                meta_path.unlink(missing_ok=True)
                _audio_path(key).unlink(missing_ok=True)
                removed += 1
        # Звук без описания и недокачанные остатки — мусор после сбоя. Только
        # файлы с именем-ключом: «<ключ>.dl.m4a» — это скачивание, которое идёт
        # прямо сейчас, и его стережёт проверка возраста ниже.
        for audio in folder.glob("*.m4a"):
            if _KEY.fullmatch(audio.stem) and not _meta_path(audio.stem).exists():
                audio.unlink(missing_ok=True)
                removed += 1
        for partial in folder.glob("*.dl.*"):
            if now - partial.stat().st_mtime > 3600:
                partial.unlink(missing_ok=True)
    return removed


_last_cleanup = 0.0


def cleanup_now_and_then() -> None:
    global _last_cleanup
    if time.time() - _last_cleanup < 3600:
        return
    _last_cleanup = time.time()
    try:
        removed = cleanup()
        if removed:
            logger.info("Кэш треков со стороны: убрано %d", removed)
    except OSError as exc:
        logger.warning("Кэш треков со стороны не почистился: %s", exc)


# ---------------------------------------------------------------------------
# Что подходит: похожие артисты и их популярные треки
# ---------------------------------------------------------------------------


def _similar_cache() -> Path:
    return runtime.PROJECT / "similar-cache"


def _library_key(artist: str, title: str) -> tuple[str, str]:
    """По чему трек считается «тем же». Без гостей в названии: в фонотеке
    «На чиле (feat. Егор Крид, …)», у Deezer «На чиле» — это одна песня."""
    bare = " ".join(_norm(core_title(title)).split())
    return " ".join(_norm(similar.primary(artist)).split()), bare


def library_keys(rows: list[dict]) -> set[tuple[str, str]]:
    return {_library_key(row.get("artist") or "", row.get("title") or "") for row in rows}


def _gather(names: list[str], ask, budget_end: float) -> dict[str, list]:
    """Спросить про каждое имя параллельно, но не дольше, чем осталось."""
    if not names:
        return {}
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="deezer")
    futures = {pool.submit(ask, name): name for name in names}
    wait(futures, timeout=max(budget_end - time.monotonic(), 0))
    # Не ждём опоздавших. Начатые доделают своё и оставят ответ в кэше, ещё не
    # начатые отменяются: иначе очередь из сотни имён переживала бы остановку
    # службы и задерживала её.
    pool.shutdown(wait=False, cancel_futures=True)
    answers = {}
    for future, name in futures.items():
        # Отменённое — тоже «done», но спрашивать у него исключение нельзя.
        if future.done() and not future.cancelled() and future.exception() is None:
            answers[name] = future.result() or []
    return answers


def warm_cache(rows: list[dict], budget: float = WARM_BUDGET) -> dict:
    """Ночью — заранее спросить Deezer про артистов фонотеки и их соседей.

    Умное перемешивание с подмешиванием нового ждало Deezer до 6 с на каждое
    нажатие (24.11.2026: 162 запроса за одно перемешивание): кэш похожих
    наполнялся только тем, что успело ответить днём. Здесь — сначала похожие
    для каждого артиста фонотеки (чаще встречающиеся — первыми), потом
    популярные треки его и соседей, сколько успеем за ``budget`` секунд. Что
    уже в кэше, не переспрашивается.
    """
    end = time.monotonic() + budget
    cache = _similar_cache()
    counts: dict[str, int] = {}
    shown: dict[str, str] = {}
    for row in rows:
        name = similar.primary(row.get("artist") or "")
        if len(name) < 2:
            continue
        counts[name.lower()] = counts.get(name.lower(), 0) + 1
        shown.setdefault(name.lower(), name)
    order = sorted(counts, key=lambda k: (-counts[k], k))
    queue: list[tuple[str, str]] = [(shown[k], "") for k in order]
    seen: set[tuple[str, str]] = set()
    asked = failed = streak = 0
    complete = True
    i = 0
    while i < len(queue):
        name, kind = queue[i]
        i += 1
        if (name.lower(), kind) in seen:
            continue
        seen.add((name.lower(), kind))
        known = similar.cached(name, cache, kind)
        if not known and time.monotonic() > end:
            complete = False
            break
        if kind == "":
            neighbours = similar.similar_artists(name, cache)
            queue.append((name, TOP_KIND))
            queue.extend((other, TOP_KIND) for other in neighbours[:NEIGHBOURS_PER_SEED])
        elif not known:
            similar.top_tracks(name, cache, limit=TOP_LIMIT)
        if known:
            continue
        asked += 1
        if similar.cached(name, cache, kind):
            streak = 0
        else:
            failed += 1
            streak += 1
            if streak >= WARM_FAILURES:
                complete = False
                break
    return {"asked": asked, "failed": failed, "complete": complete}


def _tops(name: str, cache: Path) -> list[dict]:
    """Десять популярных, а пока их нет в кэше (ночь не прошла, Deezer молчит) — пять."""
    return similar.top_tracks(name, cache, limit=TOP_LIMIT) or similar.top_tracks(
        name, cache, limit=5
    )


def mark_shown(keys: list[str], now: float | None = None) -> None:
    """Эти новые попали в очередь (показаны человеку)."""
    now = time.time() if now is None else now
    for key in keys:
        db.db_exec(
            "INSERT INTO outside_shown(key, first_at, last_at, times) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(key) DO UPDATE SET last_at = excluded.last_at, times = times + 1",
            (key, now, now),
        )


def freshness(now: float | None = None) -> tuple[set[str], dict[str, tuple[int, float]]]:
    """Что из нового сейчас не предлагать и что уже показывали: (ключи, {ключ: (раз, когда)})."""
    now = time.time() if now is None else now
    shown = {
        row["key"]: (int(row["times"]), float(row["last_at"]))
        for row in db.db_query("SELECT key, times, last_at FROM outside_shown")
    }
    rest = {key for key, (_, last) in shown.items() if now - last < SHOWN_REST}
    for row in db.db_query(
        "SELECT key, played_seconds, duration, skipped, heard_at, played_at FROM outside_plays"
    ):
        when = row.get("heard_at")
        if when is None:
            try:
                when = datetime.fromisoformat(str(row["played_at"])).timestamp()
            except (TypeError, ValueError):
                continue
        weight = taste.play_weight(
            row.get("played_seconds"), row.get("duration"), bool(row.get("skipped"))
        )
        age = now - float(when)
        skipped_lately = weight == taste.EARLY_SKIP and age < SKIPPED_REST
        if skipped_lately or (weight == taste.FINISHED and age < DONE_REST):
            rest.add(row["key"])
    for row in db.db_query(
        "SELECT path FROM queue_removals WHERE path LIKE ? AND at >= ?",
        (PREFIX + "%", now - SKIPPED_REST),
    ):
        key = track_key(row["path"])
        if key:
            rest.add(key)
    return rest, shown


def _staleness(shown: dict[str, tuple[int, float]], key: str) -> tuple[int, float]:
    """Ключ сортировки: чем чаще и позже показан, тем меньше (см. candidates)."""
    times, last = shown.get(key, (0, 0.0))
    return (-times, -last)


def candidates(
    seed_artists: list[str],
    have: set[tuple[str, str]],
    want: int,
    budget: float = CANDIDATE_BUDGET,
    skip: set[str] | None = None,
    fresh: bool = False,
) -> list[dict]:
    """Треки, которых нет в фонотеке, но которые подходят к этим артистам.

    Сами артисты очереди тоже в деле: недостающий хит того, кого слушаешь, —
    ровно то, что подмешивает Spotify. Каждый кандидат помнит, к кому он
    подобран (``seed``), — по этому его и ставят рядом с нужным треком.

    ``skip`` — ключи, которых не предлагать. Отсекаются до ``want``: иначе
    уже предложенное занимало бы места, и новых доставалось бы меньше. К ним
    всегда добавляются отмеченные «Не предлагать» (``banned``).

    ``fresh`` — умное и радио: каждый раз свежее (см. ``freshness``):
    недавно показанное и пропущенное не предлагается, а из остального первым
    идёт ни разу не показанное.
    """
    budget_end = time.monotonic() + budget
    cache = _similar_cache()
    # «Не предлагать» — навсегда, для умного и для радио.
    skip = (skip or set()) | banned()
    shown: dict[str, tuple[int, float]] = {}
    if fresh:
        resting, shown = freshness()
        skip |= resting

    seeds: list[str] = []
    for artist in seed_artists:
        name = similar.primary(artist)
        if len(name) >= 2 and name.lower() not in {s.lower() for s in seeds}:
            seeds.append(name)
        if len(seeds) >= SEED_LIMIT:
            break
    if not seeds or want <= 0:
        return []

    neighbours = _gather(
        seeds, lambda name: similar.similar_artists(name, cache)[:NEIGHBOURS_PER_SEED], budget_end
    )

    askers: dict[str, list[str]] = {}
    for seed in seeds:
        for name in [seed, *neighbours.get(seed, [])]:
            askers.setdefault(name, [])
            if seed not in askers[name]:
                askers[name].append(seed)
    tops = _gather(list(askers), lambda name: _tops(name, cache), budget_end)

    per_seed: dict[str, list[dict]] = {seed: [] for seed in seeds}
    seen: set[str] = set()
    for name, rows in tops.items():
        for row in rows:
            artist, title = row.get("artist") or "", row.get("title") or ""
            if not artist or not title or _library_key(artist, title) in have:
                continue
            key = key_for(artist, title)
            # Не нашедшийся на YouTube неделю не предлагается: иначе в каждой
            # очереди были бы места, заранее обречённые на пропуск.
            if key in seen or (skip and key in skip) or status(key) == "failed":
                continue
            seen.add(key)
            item = {
                "key": key,
                "artist": artist,
                "title": title,
                "duration": row.get("duration"),
                "album": row.get("album") or "",
                "cover": row.get("cover") or "",
                "seed": askers[name][0],
            }
            per_seed[item["seed"]].append(item)

    # По кругу между артистами очереди: иначе все находки достались бы
    # первому из них.
    rng = random.Random()
    for items in per_seed.values():
        rng.shuffle(items)
        if shown:
            # Берут с конца (pop): ни разу не показанное — в конец, давно
            # показанное — перед ним, показанное много раз — в начало.
            items.sort(key=lambda item: _staleness(shown, item["key"]))
    # Одна песня — одной версией: 19.11.2026 на живой копии три чужих были
    # «archangel» в разных «slowed». Один трек на чужого артиста — уже в
    # очередях умного и радио (one_per_artist), не здесь: подборке недели
    # нужно 25 чужих.
    ordered: list[dict] = []
    songs: set[tuple[str, str]] = set()
    while len(ordered) < want and any(per_seed.values()):
        for seed in seeds:
            while per_seed[seed]:
                item = per_seed[seed].pop()
                song = (_norm(similar.primary(item["artist"])).strip(), song_key(item["title"]))
                if song in songs:
                    continue
                songs.add(song)
                ordered.append(item)
                break
            if len(ordered) >= want:
                break
    return ordered


_VERSION_WORDS = re.compile(
    r"\b(ultra|super|slowed|reverb|sped|speed|up|nightcore|remix|ремикс|version|edit|"
    r"extended|radio|remastered|remaster|bass|boosted|8d|tiktok)\b"
)


def one_per_artist(found: list[dict]) -> list[dict]:
    """Один чужой артист — один трек на очередь (умное, радио).

    19.11.2026 на живой копии из десяти чужих шесть были DJ Anemia. Подборке
    недели это не нужно: там чужое и есть вся подборка.
    """
    seen: set[str] = set()
    out = []
    for item in found:
        who = {_norm(a).strip() for a in (item.get("artist") or "").split("•")} - {""}
        if who & seen:
            continue
        seen |= who
        out.append(item)
    return out


def song_key(title: str) -> str:
    """Название песни без версии: «archangel (Ultra Slowed)» — «archangel».

    Только скобки и тире-приписки: «Up» в самом названии («Wake Up») не
    трогается, если он не в скобках и не после тире.
    """
    base = core_title(title).lower()
    tail = re.split(r"\s[-–—]\s|[(\[]", base, maxsplit=1)
    head = tail[0]
    extra = base[len(head) :]
    extra = _VERSION_WORDS.sub(" ", _norm(extra))
    return " ".join((_norm(head) + " " + extra).split())


def entry(item: dict) -> dict:
    """Строка очереди для трека со стороны — в том же виде, что и своя."""
    return {
        "path": PREFIX + item["key"],
        "artist": item["artist"],
        "title": item["title"],
        "duration": item.get("duration"),
        "tempo": None,
        "external": True,
        "outside": True,
    }


def weave(
    local: list[dict],
    found: list[dict],
    count: int,
    seed: int | None = None,
    slots: set[int] | None = None,
    language: Callable[[dict], str | None] | None = None,
) -> list[dict]:
    """Вплести ``count`` треков со стороны в готовую очередь своих.

    Первым всегда играет своё, два чужих подряд не встают. Место распределяется
    равномерно по всей очереди, а трек на него берётся тот, что подобран к
    артисту перед ним, — так новое звучит рядом с тем, на что похоже.

    ``slots`` — после каких своих (номера в ``local``) можно вставить чужое:
    новое умное отдаёт стыки своих блоков, чтобы чужое не рвало блок.
    ``language`` — язык трека (свой — из записи, чужой — по названию): чужое
    встаёт только за своим того же языка, русское и иностранное в одном
    месте не мешаются (решение 19.11.2026). Без них — как раньше, где угодно.
    """
    rng = random.Random(seed)
    pool = list(found)
    places = [i for i in range(len(local)) if slots is None or i in slots]
    count = min(count, len(pool), len(places))
    out: list[dict] = []
    left = count
    for position, item in enumerate(local):
        out.append(item)
        if slots is not None and position not in slots:
            continue
        remaining = sum(1 for i in places if i >= position)
        if left <= 0 or rng.random() >= left / remaining:
            continue
        if language is not None:
            tongue = language(item)
            pool_here = [c for c in pool if tongue is None or language(c) in (None, tongue)]
        else:
            pool_here = pool
        if not pool_here:
            continue
        before = similar.primary(item.get("artist") or "").lower()
        other = [c for c in pool_here if similar.primary(c["artist"]).lower() != before]
        fits = [c for c in other if c["seed"].lower() == before] or other or pool_here
        chosen = fits[0]
        pool.remove(chosen)
        out.append(entry(chosen))
        left -= 1
    return out


# ---------------------------------------------------------------------------
# Выбор версии на YouTube
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    text = (text or "").lower().replace("ё", "е")
    return re.sub(r"[^\w\s]", " ", text)


def _words(text: str) -> set[str]:
    return set(_norm(text).split())


# Deezer пишет русские названия то кириллицей, то латиницей («Vozrast»), а
# YouTube — как загрузил автор («Возраст»). Сравниваем латиницей.
_LATIN = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh",
        "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
        "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
        "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y",
        "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
)  # fmt: skip


def _latin_words(text: str) -> set[str]:
    return set(_norm(text).translate(_LATIN).split())


_CREDITS = re.compile(r"\s*[(\[](?:feat|ft|prod|with|при уч)\b[^)\]]*[)\]]", re.IGNORECASE)


def core_title(title: str) -> str:
    """Название без приписок: «Vozrast (feat. Artur Kreem) (Prod. Babyboi)» —
    это «Vozrast». В названиях роликов гостей и битмейкеров пишут как попало
    или не пишут вовсе, и сравнивать по ним — терять верные ролики."""
    bare = _CREDITS.sub("", title or "")
    bare = re.split(r"\s(?:feat|ft)\.?\s", bare, maxsplit=1, flags=re.IGNORECASE)[0]
    return bare.strip() or (title or "")


def choose_video(
    entries: list[dict], artist: str, title: str, duration: float | None
) -> dict | None:
    """Лучший ролик из выдачи поиска, или None, если подходящего нет.

    Без совпадения по длительности ролик не берётся вовсе: лучше пропустить
    трек, чем сыграть вместо него концерт.
    """
    wanted_title = _latin_words(core_title(title))
    topic = _norm(f"{similar.primary(artist)} - topic").strip()
    best, best_score = None, None
    for item in entries or []:
        length = item.get("duration")
        name = item.get("title") or ""
        channel = _norm(item.get("channel") or item.get("uploader") or "").strip()
        if not length or not item.get("id"):
            continue
        if duration:
            if abs(length - duration) > DURATION_TOLERANCE:
                continue
        elif length > 600:
            continue
        text = _norm(name)
        bad = {m.group(0) for m in _UNWANTED.finditer(text)}
        # Словами, а не подстрокой: «live» сидит внутри «Alive».
        if any(not set(word.split()) <= _words(title) for word in bad):
            continue
        is_topic = channel == topic
        if not is_topic and not wanted_title <= _latin_words(name):
            continue
        if not duration and not is_topic and "audio" not in text:
            # Без длительности верим только официальному звуку.
            continue
        score = (3 if is_topic else 0) + (1 if "audio" in text else 0)
        if duration:
            score -= abs(length - duration) / DURATION_TOLERANCE
        if best_score is None or score > best_score:
            best, best_score = item, score
    return best


def find_video(artist: str, title: str, duration: float | None) -> dict | None:
    """Ролик для трека: сначала студийная запись YouTube Music, потом поиск.

    Студийная запись — без звуков клипа и с матом, если есть версия «18+»
    (см. studio). Её длина сверяется с каталогом так же строго. Обычный поиск
    YouTube — только если YouTube Music её не знает или не ответил; его сбой
    поднимается дальше, как раньше.
    """
    from . import studio

    song = studio.find(artist, title, duration, tolerance=DURATION_TOLERANCE if duration else None)
    if song is not None and (duration or song.duration is None or song.duration <= 600):
        return {"id": song.video_id, "title": song.title, "duration": song.duration}
    entries = _search(f"{similar.primary(artist)} - {title}")
    return choose_video(entries, artist, title, duration)


# ---------------------------------------------------------------------------
# Скачивание в фоне
# ---------------------------------------------------------------------------

_jobs: queue.Queue = queue.Queue()
_pending: set[str] = set()
_pending_lock = threading.Lock()
_worker: threading.Thread | None = None
_fetching = ""  # что качается прямо сейчас

# Сколько треков со стороны можно скачать за час. Радио и подборка недели
# просят скачивать сами, без человека у кнопки, и без потолка за ночь
# набежали бы сотни вызовов YouTube — а за ними блокировка (429), которая
# остановит и обычное добавление. Час радио — это около шести треков со
# стороны и по два заранее; двадцать оставляют запас на пропуски.
FETCHES_PER_HOUR = 20
# Когда начинались скачивания последнего часа (monotonic). Поток скачивания
# один, поэтому без замка.
_fetch_times: deque[float] = deque()
# Как часто проверять, не кончились ли свои задачи пользователя.
USER_WAIT_STEP = 1.0
# Ключи, которые попросил человек кнопкой «В фонотеку», — мимо потолка, но
# со своим: кнопку можно нажимать и в цикле, а YouTube за это закроет всё.
_asked_by_hand: set[str] = set()
KEEPS_PER_HOUR = 10
_keep_times: deque[float] = deque()


def _hour_has_room(times: deque[float] | None = None, limit: int | None = None) -> bool:
    times = _fetch_times if times is None else times
    limit = FETCHES_PER_HOUR if limit is None else limit
    now = time.monotonic()
    while times and now - times[0] > 3600:
        times.popleft()
    return len(times) < limit


def hour_is_full() -> bool:
    """Предел часа выбран: просьба плеера сейчас ничего не скачает."""
    now = time.monotonic()  # очередь меняет только поток скачивания — здесь копия
    return sum(now - began <= 3600 for began in list(_fetch_times)) >= FETCHES_PER_HOUR


def player_status(key: str) -> str:
    """Для плеера: ``later`` — ждёт, но место в этом часе кончилось."""
    state = status(key)
    waits = state in ("wanted", "pending") and key not in _asked_by_hand and key != _fetching
    return "later" if waits and hour_is_full() else state


def _wait_for_users_downloads() -> None:
    """Своё — первым. Пока очередь добавления занята (``PROCESSING_URLS`` —
    и ждущие, и идущие задачи), трек со стороны ждёт: он не должен отнимать
    у человека ни YouTube, ни сеть."""
    while runtime.PROCESSING_URLS and not runtime.shutdown_event.is_set():
        runtime.shutdown_event.wait(USER_WAIT_STEP)


def request(keys: list[str], keep: bool = False) -> dict[str, str]:
    """Попросить скачать. Возвращает состояние каждого ключа после просьбы.

    ``keep`` — человек нажал «В фонотеку»: такое скачивание часового потолка
    не ждёт, его просили руками, а не радио само.
    """
    global _worker
    answer = {}
    for key in keys:
        if not _KEY.fullmatch(key or ""):
            continue
        state = status(key)
        if state in ("wanted", "pending"):
            with _pending_lock:
                if key not in _pending:
                    _pending.add(key)
                    _jobs.put(key)
                # Только поставленному в очередь: метку снимает конец его
                # скачивания, а неудачный или готовый ключ держал бы её вечно.
                if keep:
                    _asked_by_hand.add(key)
            state = "pending"
        answer[key] = state
    with _pending_lock:
        if _pending and (_worker is None or not _worker.is_alive()):
            _worker = threading.Thread(target=_work, name="outside-fetch", daemon=True)
            _worker.start()
    return answer


def _work() -> None:
    global _worker, _fetching
    try:
        while not runtime.shutdown_event.is_set():
            try:
                key = _jobs.get(timeout=1)
            except queue.Empty:
                with _pending_lock:
                    if not _pending:
                        # Под замком и до выхода: request() увидит None и
                        # запустит новый поток, а не решит, что этот работает.
                        _worker = None
                        cleanup_now_and_then()
                        return
                continue
            try:
                _wait_for_users_downloads()
                if runtime.shutdown_event.is_set():
                    return
                by_hand = key in _asked_by_hand
                times, limit = (
                    (_keep_times, KEEPS_PER_HOUR) if by_hand else (_fetch_times, FETCHES_PER_HOUR)
                )
                if not _hour_has_room(times, limit):
                    # Остаётся «wanted»: плеер этот трек пропустит, а просьба,
                    # пришедшая, когда час освободится, поставит его заново.
                    logger.info("Трек со стороны %s отложен: за час уже %d", key, limit)
                    continue
                times.append(time.monotonic())
                _fetching = key
                fetch(key)
            except runtime.ShutdownRequested:
                return
            except Exception as exc:  # noqa: BLE001 — одна неудача не должна глушить остальные
                logger.info("Трек со стороны %s не скачался: %s", key, exc)
                kind = ingest.classify_exception(exc)
                if kind in ("rate_limited", "network_error"):
                    # Проходит само. Неделя «failed» значила бы, что трек не
                    # скачается и тогда, когда YouTube уже снова отвечает;
                    # остаётся «wanted», и следующая просьба плеера поставит
                    # его заново. После 429 тормозим все вызовы yt-dlp, как
                    # очередь загрузок: второй вызов только продлил бы запрет.
                    if kind == "rate_limited":
                        runtime.pause_youtube(config.RATE_LIMIT_BACKOFF)
                    continue
                try:
                    _update_meta(
                        key, status="failed", failed_at=time.time(), reason=str(exc)[-300:]
                    )
                except OSError as write_error:
                    logger.warning("Не записал неудачу %s: %s", key, write_error)
            finally:
                _fetching = ""
                with _pending_lock:
                    _pending.discard(key)
                    _asked_by_hand.discard(key)
    finally:
        # Как бы ни кончился цикл — даже исключением, — следующий request()
        # должен знать, что потока нет, и запустить новый.
        with _pending_lock:
            if _worker is threading.current_thread():
                _worker = None


def _search(query: str) -> list[dict]:
    done = ingest.run_yt_dlp(
        [*ingest.ytdlp_base(), "--flat-playlist", "-J", f"ytsearch{SEARCH_RESULTS}:{query}"],
        timeout=60,
    )
    if done.returncode != 0:
        raise ingest.YtDlpError(done.stderr)
    return (json.loads(done.stdout) or {}).get("entries") or []


def _download(video_id: str, key: str) -> Path:
    folder = _dir()
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.glob(f"{key}.dl.*"):
        stale.unlink(missing_ok=True)
    done = ingest.run_yt_dlp(
        [
            *ingest.ytdlp_base(),
            "-f",
            ingest.AUDIO_FORMAT,
            "-x",
            "--audio-format",
            "best",
            "--no-playlist",
            "-o",
            str(folder / f"{key}.dl.%(ext)s"),
            f"https://www.youtube.com/watch?v={video_id}",
        ],
        timeout=300,
    )
    if done.returncode != 0:
        raise ingest.YtDlpError(done.stderr)
    produced = folder / f"{key}.dl.m4a"
    if not produced.is_file():
        found = sorted(folder.glob(f"{key}.dl.*"))
        if not found:
            raise RuntimeError("файл не найден после скачивания")
        produced = ingest.ensure_m4a(found[0])
    return produced


def _tag(path: Path, meta: dict) -> None:
    """Теги и обложка — чтобы плеер показал трек как свой, а кнопка «в
    фонотеку» отдала импорту уже подписанный файл."""
    from mutagen.mp4 import MP4, MP4Cover

    audio = MP4(path)
    audio["\xa9nam"] = [meta["title"]]
    audio["\xa9ART"] = [meta["artist"]]
    if meta.get("album"):
        audio["\xa9alb"] = [meta["album"]]
    if meta.get("cover"):
        try:
            got = httpx.get(meta["cover"], timeout=10)
            # Only a real JPEG or PNG: a WebP or a 200 error page labelled JPEG
            # would go on into the library with "в фонотеку".
            kind = ingest.image_format(got.content) if got.is_success else None
            if kind:
                fmt = MP4Cover.FORMAT_PNG if kind == "png" else MP4Cover.FORMAT_JPEG
                audio["covr"] = [MP4Cover(got.content, imageformat=fmt)]
            elif got.is_success:
                logger.info("Обложка для %s — не JPEG и не PNG, не вшита", meta["title"])
        except httpx.HTTPError as exc:
            logger.info("Обложка для %s не скачалась: %s", meta["title"], exc)
    audio.save()


def fetch(key: str) -> None:
    meta = read_meta(key)
    if meta is None:
        return
    if meta.get("status") == "ready" and _audio_path(key).is_file():
        return
    has_space, free_mb = ingest.check_disk_space()
    if not has_space:
        raise RuntimeError(f"мало места на диске: {free_mb} МБ")

    video = find_video(meta["artist"], meta["title"], meta.get("duration"))
    if video is None:
        raise RuntimeError("на YouTube нет версии той же длины")

    produced = _download(video["id"], key)
    try:
        valid, problem = ingest.validate_audio_integrity(produced)
        if not valid:
            raise RuntimeError(problem)
        _tag(produced, meta)
        produced.replace(_audio_path(key))
    finally:
        produced.unlink(missing_ok=True)
    now = time.time()
    _update_meta(key, status="ready", fetched=now, used=now, video=video["id"])
    logger.info("Трек со стороны готов: %s — %s", meta["artist"], meta["title"])
