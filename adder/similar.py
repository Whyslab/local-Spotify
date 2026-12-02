"""Похожие артисты — чтобы в очередь попадало то, о чём не думал.

Источник — Deezer. Ни ключа, ни регистрации, и, что решало всё, **он знает
эту фонотеку**: на пробе 12.09.2026 по «FRIENDLY THUG 52 NGG» (6 643
слушателя) он назвал ALBLAK 52, Big Baby Tape, Pharaoh, Oxxxymiron, Face
и OBLADAET. Для нишевого русского рэпа это точное попадание, а именно из
него фонотека в основном и состоит.

Запасной источник — ListenBrainz, он тоже знает этих артистов, но требует
сперва найти идентификатор в MusicBrainz, а тот пускает не чаще раза
в секунду. Здесь он не используется; если Deezer однажды закроется,
переключаться туда.

Ответ кладётся на диск навсегда: соседство артистов меняется годами,
а не днями, и спрашивать одно и то же при каждом перемешивании незачем.
Промах тоже запоминается — на месяц.

Отсюда же берутся популярные треки артиста (`top_tracks`): одного имени мало,
чтобы что-то предложить человеку, — ему нужен трек, который можно поискать.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

SEARCH = "https://api.deezer.com/search/artist"
RELATED = "https://api.deezer.com/artist/{id}/related"
TOP = "https://api.deezer.com/artist/{id}/top"
# Код ошибки Deezer «DataException: no data».
NO_DATA = 800
TIMEOUT = 8
MISS_TTL = 30 * 24 * 3600


class _Unreachable(Exception):
    """Deezer не ответил. Отличать это от «не знает такого» приходится потому,
    что промах можно запомнить, а обрыв связи запоминать нельзя: завтра тот же
    артист найдётся."""


class _NoData(_Unreachable):
    """Deezer ответил «нет данных» (код 800) — про этот номер, а не про связь.

    Наследник ``_Unreachable``: кто не различает, тот и дальше считает это
    сбоем. Различают новые релизы: удалённый у Deezer артист не должен
    обрывать ночной проход на себе каждую ночь."""


def _slot(cache_dir: Path, name: str, kind: str = "") -> Path:
    """Файл кэша. Про одного артиста спрашивают о разном, и у каждого вопроса
    свой файл: иначе похожие и топ-треки затирали бы друг друга. Похожие
    остаются без приставки — их кэш уже лежит на диске и переспрашивать незачем.
    """
    digest = hashlib.sha1(f"{kind}{name.strip().lower()}".encode()).hexdigest()
    return cache_dir / f"{digest}.json"


def _recall(slot: Path, field: str) -> list | None:
    """Что лежит в кэше. None значит «нечего взять, надо спрашивать»."""
    if not slot.exists():
        return None
    try:
        cached = json.loads(slot.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    saved = cached.get(field) or []
    if saved or (time.time() - cached.get("at", 0)) < MISS_TTL:
        return list(saved)
    return None


def _remember(slot: Path, cache_dir: Path, name: str, field: str, value: list) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        slot.write_text(
            json.dumps({"artist": name, field: value, "at": time.time()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("Deezer: не смог записать кэш: %s", exc)


def primary(artist: str) -> str:
    """Первый артист строки: в тегах фиты склеены через «•»."""
    return (artist or "").split("•")[0].split(" feat")[0].strip()


# Deezer пускает около 50 запросов за 5 секунд. Умное перемешивание спрашивает
# про десятки артистов сразу, поэтому запросы из всех потоков идут не чаще
# этого интервала — иначе квота кончается посреди подбора.
MIN_INTERVAL = 0.15
_pace_lock = threading.Lock()
_last_request = 0.0


def _get(client: httpx.Client, url: str, params: dict) -> list:
    """`data` ответа Deezer. Любой сбой — `_Unreachable`, а не пустой список.

    Превышение квоты Deezer отдаёт с кодом 200: внутри `{"error": {...}}` и
    никакого `data`. Прочитанное как «ничего нет», оно попадало в кэш на месяц
    — у двух десятков артистов пропали треки после одного перемешивания.
    """
    global _last_request
    with _pace_lock:
        wait = _last_request + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
    response = client.get(url, params=params)
    if not response.is_success:
        raise _Unreachable(f"ответ {response.status_code}")
    try:
        body = response.json() or {}
    except ValueError as exc:
        raise _Unreachable("ответ не JSON") from exc
    if "error" in body:
        error = body["error"]
        if isinstance(error, dict) and error.get("code") == NO_DATA:
            raise _NoData(f"ошибка Deezer: {error}")
        raise _Unreachable(f"ошибка Deezer: {error}")
    return body.get("data") or []


# Кого Deezer нашёл по имени — в памяти: про одного артиста спрашивают и
# похожих, и популярные треки, и каждый вопрос начинался с того же поиска
# (24.11.2026: 81 поиск из 162 запросов одного перемешивания). Неделю: имя у
# Deezer само не переедет, а служба живёт дольше.
FOUND_TTL = 7 * 24 * 3600
FOUND_MAX = 5000
_found: dict[str, tuple[float, dict | None]] = {}
_found_lock = threading.Lock()


def _find_artist(client: httpx.Client, name: str) -> dict | None:
    """Артист Deezer по имени. None — «не знает такого», иначе `_Unreachable`."""
    key = name.strip().lower()
    with _found_lock:
        known = _found.get(key)
    if known is not None and time.time() - known[0] < FOUND_TTL:
        return known[1]
    artist = _search_artist(client, name)
    with _found_lock:
        if len(_found) >= FOUND_MAX:
            _found.clear()
        _found[key] = (time.time(), artist)
    return artist


def _search_artist(client: httpx.Client, name: str) -> dict | None:
    candidates = _get(client, SEARCH, {"q": name, "limit": 5})
    if not candidates:
        return None

    # Поиск по строке иногда попадает не в того: на «PHARAOH» нашёлся
    # однофамилец без похожих. Точное совпадение имени надёжнее
    # первого места в выдаче, а из тёзок берём того, у кого больше слушателей.
    exact = [c for c in candidates if c.get("name", "").lower() == name.lower()]
    if exact:
        return max(exact, key=lambda c: c.get("nb_fan") or 0)
    return candidates[0]


def _ask(name: str, limit: int) -> list[str] | None:
    """Спросить Deezer. None значит «не дозвонились», [] — «не знает»."""
    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            artist = _find_artist(client, name)
            if artist is None:
                return []

            related = _get(client, RELATED.format(id=artist["id"]), {"limit": limit})
            return [row["name"] for row in related]
    except (_Unreachable, httpx.HTTPError) as exc:
        logger.info("похожие для %s: %s", name, exc)
        return None


def _ask_top(name: str, limit: int) -> list[dict] | None:
    """То же про популярные треки. None — «не дозвонились», [] — «не знает»."""
    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            artist = _find_artist(client, name)
            if artist is None:
                return []

            tracks = []
            for row in _get(client, TOP.format(id=artist["id"]), {"limit": limit}):
                title = (row.get("title") or "").strip()
                if not title:
                    continue
                # Имя артиста берём из трека, а не из найденного артиста:
                # у совместного трека в топе стоит тот, кто его выпустил.
                who = ((row.get("artist") or {}).get("name") or artist.get("name") or "").strip()
                album = row.get("album") or {}
                tracks.append(
                    {
                        "artist": who,
                        "title": title,
                        # Длительность — то, по чему на YouTube отличают
                        # студийную запись от клипа со вставками и концертника.
                        "duration": row.get("duration") or None,
                        "album": (album.get("title") or "").strip(),
                        "cover": album.get("cover_big") or album.get("cover_medium") or "",
                    }
                )
            return tracks
    except (_Unreachable, httpx.HTTPError) as exc:
        logger.info("топ-треки для %s: %s", name, exc)
        return None


# Сбой связи про артиста помнится несколько минут, в памяти: в кэш его
# класть нельзя (завтра ответят), но и главная не должна на каждом заходе
# ждать лежащий Deezer по 8 с на артиста (рецензия 24.11.2026).
DOWN_SECONDS = 300
_down: dict[tuple[str, str], float] = {}
_down_lock = threading.Lock()


def _recently_down(kind: str, name: str) -> bool:
    with _down_lock:
        at = _down.get((kind, name.lower()))
    return at is not None and time.monotonic() - at < DOWN_SECONDS


def _note_down(kind: str, name: str) -> None:
    with _down_lock:
        if len(_down) > 2000:
            _down.clear()
        _down[(kind, name.lower())] = time.monotonic()


def similar_artists(artist: str, cache_dir: Path, limit: int = 12) -> list[str]:
    """Кого Deezer считает похожим. Пустой список — значит не знает."""
    name = primary(artist)
    if len(name) < 2:
        return []

    slot = _slot(cache_dir, name)
    cached = _recall(slot, "names")
    if cached is not None:
        return cached
    if _recently_down("", name):
        return []

    names = _ask(name, limit)
    if names is None:
        # Сеть молчит. Не запоминаем: это не про этого артиста.
        _note_down("", name)
        return []

    _remember(slot, cache_dir, name, "names", names)
    return names


def _ask_picture(name: str) -> list[str] | None:
    """Фото артиста. None — «не дозвонились», [] — «фото нет», иначе [адрес].

    Только при совпадении имени: для похожих сойдёт и первый в выдаче, а в
    шапке чужое лицо хуже, чем никакого. Латиницей («Монеточка» —
    «Monetochka») — только если точной записи с релизами в выдаче нет. У
    артиста без фото Deezer отдаёт заглушку с пустым идентификатором.
    """
    # Здесь, а не наверху: outside сам импортирует similar.
    from .outside import _latin_words

    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            candidates = _get(client, SEARCH, {"q": name, "limit": 5})
    except (_Unreachable, httpx.HTTPError) as exc:
        logger.info("фото %s: %s", name, exc)
        return None

    def picture(candidate: dict) -> str:
        url = candidate.get("picture_xl") or candidate.get("picture_big") or ""
        return "" if "/artist//" in url else url

    # Точное имя главнее латиницы — но не пустышка без релизов: «Алина
    # Орлова» кириллицей у Deezer пуста (ни фото, ни альбомов), а её песни —
    # под «Alina Orlova». Точная запись с релизами и без фото — значит, фото
    # нет: чужое лицо от тёзки-латиницы хуже, чем никакого.
    exact = [
        c
        for c in candidates
        if (c.get("name") or "").strip().lower() == name.lower() and c.get("nb_album")
    ]
    latin = _latin_words(name)
    same = exact or [c for c in candidates if latin and _latin_words(c.get("name") or "") == latin]
    if not same:
        return []
    url = picture(max(same, key=lambda c: c.get("nb_fan") or 0))
    return [url] if url else []


def artist_picture(artist: str, cache_dir: Path) -> str:
    """Адрес фото артиста в Deezer (1000×1000) или "" — фото нет.

    Кэш тот же, что у похожих: фото меняется редко, а спрашивают его на
    каждое открытие страницы артиста. Промах помнится месяц.
    """
    name = primary(artist)
    if len(name) < 2:
        return ""

    slot = _slot(cache_dir, name, kind="pic:")
    cached = _recall(slot, "picture")
    if cached is not None:
        return cached[0] if cached else ""

    found = _ask_picture(name)
    if found is None:
        return ""

    _remember(slot, cache_dir, name, "picture", found)
    return found[0] if found else ""


def cached(artist: str, cache_dir: Path, kind: str = "") -> bool:
    """Есть ли ответ в кэше: ``kind`` "" — похожие, "top2:"/"top10:" — популярные треки."""
    name = primary(artist)
    field = "tracks" if kind.startswith("top") else "names"
    return len(name) >= 2 and _recall(_slot(cache_dir, name, kind=kind), field) is not None


def top_kind(limit: int) -> str:
    """Ключ кэша популярных: до пяти — «top2:» (как было), больше — «top10:»."""
    return "top2:" if limit <= 5 else "top10:"


def top_tracks(artist: str, cache_dir: Path, limit: int = 5) -> list[dict]:
    """Популярные треки артиста: `[{"artist", "title", "duration", "album", "cover"}]`.

    Нужны, чтобы у похожего артиста было что предложить по имени: имени мало,
    человек ищет трек. Кэш такой же вечный, как у похожих: чарт артиста живёт
    неделями, а спрашивают его на каждое открытие очереди.
    """
    name = primary(artist)
    if len(name) < 2:
        return []

    # «top2:», а не «top:»: в старом кэше нет длительностей, а без них
    # умное перемешивание не может выбрать версию на YouTube. «top10:» —
    # десять, для нового в умном (каждый раз свежее, 02.12.2026): из пяти
    # на артиста предлагались одни и те же.
    kind = top_kind(limit)
    slot = _slot(cache_dir, name, kind=kind)
    cached = _recall(slot, "tracks")
    if cached is not None:
        return cached
    if _recently_down(kind, name):
        return []

    tracks = _ask_top(name, limit)
    if tracks is None:
        _note_down(kind, name)
        return []

    _remember(slot, cache_dir, name, "tracks", tracks)
    return tracks
