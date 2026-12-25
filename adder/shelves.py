"""Полки главной страницы — и они же файлами подборок.

Полки («В машину», «Разогнаться», «На работу», «Поярче», «Может понравиться»)
считаются на лету из `audio_features` и индекса фонотеки. Вне панели их
нет: внешний плеер видит только файлы фонотеки, а подборка там — это файл
`.m3u`. Поэтому те же полки раз в сутки (если включено, см. `EXPORT_KEY`)
записываются в файлы, и тогда их можно слушать без панели. Так было для
Amperfy, пока он был.

Полки считаются в одном месте. `discover` живёт здесь, а `adder.api_home` берёт её
отсюда: будь две реализации, главная и подборки со временем разошлись бы, и
«Может понравиться» на телефоне показывало бы не то, что на ноутбуке.

Здесь же `external` — находки, которых в фонотеке нет. Подборкой она не
становится (играть нечего, файлов нет), но начинается с тех же любимых
артистов, что и `discover`, и делить с ней этот отбор проще, чем повторять.
"""

from __future__ import annotations

import datetime
import logging
import random
import sqlite3
from collections import Counter

from . import db, library, moods, playlists, releases, runtime, similar

logger = logging.getLogger(__name__)

# Приставка отличает выгруженную полку от своей подборки: она сортируется
# первой и видно сразу, что файл пересобирается сам и правки в нём не живут.
PREFIX = "★ "

DISCOVER_NAME = "Может понравиться"

# Столько же, сколько требует moods.pick: меньше восьми треков — это не
# подборка. Такую полку не пишем вовсе, и вчерашний файл остаётся на месте:
# вчерашняя подборка лучше пустой.
MIN_TRACKS = 8

# Полки меняются раз в сутки (с 01.10.2026; раньше перемешивались одинаково
# каждый день). Сутки полок начинаются в 04:00 — до ночной выгрузки в 04:30,
# чтобы файлы для телефона и главная в панели совпадали весь день.
SHELF_DAY_STARTS_AT = datetime.timedelta(hours=4)


def shelf_seed(now: datetime.datetime | None = None) -> int:
    """Зерно перемешивания полок на сегодня: номер «суток полок»."""
    moment = (now or datetime.datetime.now()) - SHELF_DAY_STARTS_AT
    return moment.date().toordinal()


# Кого считать любимцами: слушали за столько дней, не пропуская.
LISTEN_DAYS = 28


def favourite_artists(rows: list[dict], top: int) -> list[str]:
    """Кого слушали за ``LISTEN_DAYS`` дней, без пропусков; мало журнала —
    добираем самыми собранными артистами фонотеки.

    До 14.10.2026 здесь был только состав фонотеки: журнал тогда был
    в четыре десятка проверочных включений. Теперь в нём сотни настоящих
    прослушиваний, и «Может понравиться» идёт от того, что слушают, а не от
    того, чего больше на полке.
    """
    by_path = {row["path"]: row for row in rows if row.get("path")}
    try:
        plays = db.db_query(
            "SELECT path FROM plays WHERE skipped = 0 "
            "AND played_at >= datetime('now', 'localtime', ?)",
            (f"-{LISTEN_DAYS} days",),
        )
    except sqlite3.Error as exc:
        # Журнала не прочесть — полки всё равно нужны: по составу фонотеки.
        logger.warning("Любимые артисты: журнал не прочитан (%s)", exc)
        plays = []
    # По ключу без регистра: в фонотеке есть и «LIZER/», и «Lizer/», и это один
    # артист, а не два места из шести.
    heard: Counter[str] = Counter()
    spelled: dict[str, str] = {}
    for play in plays:
        name = similar.primary((by_path.get(play["path"]) or {}).get("artist") or "").strip()
        if len(name) >= 2:
            heard[releases._key(name)] += 1
            spelled.setdefault(releases._key(name), name)
    names = [spelled[key] for key, _ in heard.most_common(top)]

    # Тот же отбор, что у новых релизов: исполнитель альбома прежде артиста трека.
    taken = {releases._key(name) for name in names}
    for name in releases.library_artists(rows, top + len(names)):
        if len(names) >= top:
            break
        if releases._key(name) not in taken:
            names.append(name)
            taken.add(releases._key(name))
    return names


def _neighbours(favourites: list[str]) -> set[str]:
    """Кого Deezer считает похожим на любимцев — за вычетом самих любимцев."""
    cache = runtime.PROJECT / "similar-cache"
    neighbours: set[str] = set()
    for name in favourites:
        neighbours.update(similar.similar_artists(name, cache, limit=10))
    # Имена у Deezer и в тегах пишутся по-разному («Lizer» и «LIZER»): без
    # общего ключа любимец оставался «похожим на любимцев».
    own = {releases._key(name) for name in favourites}
    return {name for name in neighbours if releases._key(name) not in own}


def discover(rows: list[dict], top: int = 6, want: int = 24, seed: int | None = None) -> dict:
    """Треки своей же фонотеки, о которых не думал.

    Deezer называет похожих на любимых артистов (``favourite_artists``), и
    из фонотеки отбирается то, что этими похожими написано, — за вычетом
    самих любимцев: их треки не открытие.
    """
    favourites = favourite_artists(rows, top)
    if not favourites:
        return {"based_on": [], "tracks": []}

    near = {releases._key(name) for name in _neighbours(favourites)}
    picked = [row for row in rows if releases._key(row.get("artist") or "") in near]
    random.Random(f"{seed}:discover" if seed is not None else len(picked)).shuffle(picked)
    return {
        "based_on": favourites,
        "tracks": [
            {k: row.get(k) for k in ("path", "artist", "title", "album", "duration")}
            for row in picked[:want]
        ],
    }


def _key(artist: str, title: str) -> tuple[str, str]:
    """По чему трек считается «тем же». Артист — только первый: в тегах фиты
    склеены через «•», и «Артист • Гость» с «Артист» — одна и та же строка
    фонотеки."""
    return similar.primary(artist).strip().lower(), (title or "").strip().lower()


def external(rows: list[dict], want: int = 12, seed: int | None = None) -> list[dict]:
    """Треки, которых в фонотеке нет вовсе.

    То же начало, что у `discover` — любимцы и похожие на них, — но берутся уже
    не свои файлы, а чарты похожих артистов, и из них выбрасывается всё, что
    в фонотеке есть. Остаётся то, чего нет: это и предлагается человеку.

    Ничего не скачивается: находка — повод открыть поиск и выбрать версию
    руками. Автовыбор однажды набил фонотеку концертниками, и поэтому
    `/api/search` до сих пор ничего не выбирает сам.

    Сеть может не ответить — тогда список пустой. Для очереди это не ошибка:
    находки к ней пристроены сбоку, играть она может и без них.

    `seed` — какой набор показать. Главная просит новый на каждый заход
    (с 02.10.2026): находок около двух сотен, а видно двенадцать, и одни и те
    же двенадцать каждый раз переставали быть находками. Без `seed` порядок
    прежний, неизменный.

    У находки есть обложка (адрес Deezer, может быть пустым) — показать
    картинку, а не первую букву имени.
    """
    favourites = favourite_artists(rows, top=6)
    if not favourites:
        return []

    have = {_key(row.get("artist") or "", row.get("title") or "") for row in rows}
    cache = runtime.PROJECT / "similar-cache"

    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    # Порядок обхода фиксирован: множество похожих каждый раз перебирается
    # в своём порядке, и без сортировки один и тот же кэш давал бы разные
    # находки на каждый запрос.
    for name in sorted(_neighbours(favourites)):
        for track in similar.top_tracks(name, cache, limit=5):
            key = _key(track.get("artist") or "", track.get("title") or "")
            if not all(key) or key in have or key in seen:
                continue
            seen.add(key)
            cover = track.get("cover") or ""
            found.append({"artist": track["artist"], "title": track["title"], "cover": cover})

    random.Random(f"{seed}:external" if seed is not None else len(found)).shuffle(found)

    # Подряд идущие треки одного артиста читаются как его список, а не как
    # находки, поэтому следующий берётся первый, чей артист не тот же. Когда
    # выбора нет, порядок остаётся как есть: перечень важнее вида.
    ordered: list[dict] = []
    while found and len(ordered) < want:
        previous = ordered[-1]["artist"].lower() if ordered else ""
        at = next(
            (i for i, track in enumerate(found) if track["artist"].lower() != previous),
            0,
        )
        ordered.append(found.pop(at))
    return ordered


def _moods(rows: list[dict], features: list[dict], limit: int, seed: int) -> list:
    """Те же подборки, что на главной (api_home._mood_shelves): по звучанию, если
    выбрано умное по звуку и звучание посчитано, иначе — по темпу.

    Порядок — тем же движком, но без уроков пропусков и графа артистов: состав
    у полки на телефоне и на ноутбуке одинаковый, порядок может отличаться.
    """
    import dataclasses  # noqa: PLC0415
    import zlib  # noqa: PLC0415

    from . import shuffle, sonic  # noqa: PLC0415

    space = None
    if sonic.engine_level() == "sonic":
        try:
            space = sonic.load_space(rows)
        except Exception:  # noqa: BLE001 — сломанное звучание: полки по темпу
            logger.exception("Звучание не загрузилось — полки по темпу")
    tracks = {t.path: t for t in shuffle.tracks_from_rows(rows, features, [], 12)}
    # Тот же порог, что у главной (api_shuffle._sonic_space): пока звучание посчитано
    # меньше чем у 80 % — полки по темпу и там, и тут.
    if space is not None and sonic.coverage(list(tracks.values()), space) < sonic.MIN_COVERAGE:
        space = None
    chosen = moods.sonic_collections(space, limit=limit, seed=seed) if space else []
    if space is None or not chosen:
        return moods.collections(features, limit=limit, seed=seed)
    by_path = {row["path"]: row for row in rows}
    out = []
    for mood in chosen:
        pool = [tracks[p] for p in mood.paths if p in tracks]
        ordered = sonic.build_session(
            pool, space, by_path, size=len(pool), seed=zlib.crc32(f"{seed}:{mood.key}".encode())
        )
        out.append(dataclasses.replace(mood, paths=[t.path for t in ordered]))
    return out


# Выгружать ли полки файлами «★ …» каждую ночь. Выгрузка была для Amperfy
# (подборка на телефоне — только файл); он удалён 24.11.2026, слушают
# в своём плеере, где полки и так есть на главной, а «★» мешали в подборках и
# возвращались после удаления. Поэтому по умолчанию выключено, включается в
# «Настройках».
EXPORT_KEY = "shelf_playlists"
# Имена «★»-подборок, удалённых руками: ночью они больше не появляются.
DROPPED_KEY = "shelf_playlists_dropped"


def _setting(key: str) -> str | None:
    try:
        rows = db.db_query("SELECT value FROM settings WHERE key = ?", (key,))
    except sqlite3.Error:
        return None
    return rows[0]["value"] if rows else None


def export_enabled() -> bool:
    return _setting(EXPORT_KEY) == "on"


def set_export_enabled(enabled: bool) -> None:
    db.db_exec(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
        (EXPORT_KEY, "on" if enabled else "off"),
    )
    if enabled:
        # Включил снова — значит, хочет все полки, и удалённые раньше тоже.
        db.db_exec("DELETE FROM settings WHERE key = ?", (DROPPED_KEY,))


def dropped() -> set[str]:
    raw = _setting(DROPPED_KEY)
    return {name for name in (raw or "").split("\n") if name}


def note_deleted(name: str) -> None:
    """Подборку удалили руками. «★»-полка после этого не пересоздаётся."""
    if not name.startswith(PREFIX):
        return
    names = dropped() | {name}
    db.db_exec(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
        (DROPPED_KEY, "\n".join(sorted(names))),
    )


def export(limit: int = 40) -> list[dict]:
    """Записать полки главной в подборки `.m3u` и рассказать, что вышло.

    Удалённые руками полки (`dropped`) пропускаются: подборка, которую убрали,
    не должна возвращаться следующей ночью.

    Данные те же, что отдаёт `GET /api/home`: индекс фонотеки и измерения. Так
    выгруженная подборка совпадает с тем, что видно в панели, — иначе полка на
    телефоне и полка на ноутбуке назывались бы одинаково, а звучали по-разному.
    """
    rows = library.library_index()
    features = db.db_query("SELECT path, tempo, energy, brightness FROM audio_features")

    # Пути и в `audio_features`, и в индексе — относительные от корня фонотеки
    # (analyze_audio пишет `path.relative_to(root)`), то есть в той же форме,
    # какую ждёт playlists.render. Но в измерениях остаются и удалённые треки:
    # трек уходит из фонотеки, а его строка в таблице живёт. Главная их не
    # показывает — `as_tracks` в api_home.py берёт только то, что есть в индексе, —
    # и подборка должна вести себя так же, иначе в неё попадут битые строки.
    known = {row["path"] for row in rows}

    seed = shelf_seed()
    shelves = [(mood.name, mood.paths) for mood in _moods(rows, features, limit, seed)]
    shelves.append(
        (DISCOVER_NAME, [track["path"] for track in discover(rows, seed=seed)["tracks"]])
    )

    report = []
    skip = dropped()
    for shelf, paths in shelves:
        # В отчёте — имя подборки, а не полки: это то, что лежит в фонотеке.
        name = f"{PREFIX}{shelf}"
        if name in skip:
            report.append(
                {
                    "name": name,
                    "count": 0,
                    "written": False,
                    "dropped": True,
                    "reason": "удалена руками — не пишется",
                }
            )
            continue
        alive = [path for path in paths if path in known]
        if len(alive) < MIN_TRACKS:
            logger.info("Полка %r пропущена: треков %d", name, len(alive))
            report.append(
                {
                    "name": name,
                    "count": len(alive),
                    "written": False,
                    "reason": f"треков {len(alive)}, нужно хотя бы {MIN_TRACKS} — файл не тронут",
                }
            )
            continue
        # expected_revision=None намеренно: полка пересобирается целиком, и
        # прошлое содержимое файла нас не касается. Прежняя версия всё равно
        # уходит в playlist-history, так что затёртую правку можно достать.
        playlists.write(name, alive, expected_revision=None)
        report.append(
            {
                "name": name,
                "count": len(alive),
                "written": True,
                "reason": f"записано треков: {len(alive)}",
            }
        )
    return report
