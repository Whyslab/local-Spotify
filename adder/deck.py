"""Колода обычного перемешивания: одна перестановка на подборку и на фонотеку.

Раньше каждое «Перемешать» тасовало набор заново, и за неделю одни треки
звучали по три раза, а другие ни разу (разбор 19.11.2026). Колода — как у
карт: перестановка всего набора хранится в базе и проходится до конца, а
новая сессия, с какого бы устройства она ни началась, продолжает с того
места, где остановилась прошлая.

Что где:

* Курсор двигают **прослушивания** (POST /api/plays → ``heard``), а не выдача:
  выданное, но не сыгранное остаётся в колоде. Прослушивание без сети приходит
  позже со своим heard_at и засчитывается тогда же. Любое прослушивание трека
  (из колоды, из другой подборки, включённое руками) отмечает его во всех
  колодах, где он есть, — решение владельца 19.11.2026.
* Пропуск в первые 30 с и «убрал из очереди» — не «сыграно»: трек уезжает во
  вторую половину оставшейся части. Второй раз за круг — уже сыгран. Как и
  прослушивание, это касается всех колод, где трек есть (одобрено 14.12.2026;
  раньше — только своей, и пропущенное в подборке могло тут же сыграть из
  фонотеки), но только при обычном перемешивании: пропуск в альбоме по
  порядку, в умном и в радио колод не трогает.
* Два устройства сразу берут из одной колоды. Чтобы они не играли одно и то же,
  первые ``LEASE_SIZE`` выданных устройству треков на время брони не выдаются
  другим. Бронь — в памяти: перезапуск службы её снимает, а колода остаётся.
* Новая колода собирается с балансом по артисту и, внутри артиста, по альбому
  (Spotify 2014 / Фидлер, «balanced shuffle»): треки одного артиста
  раскладываются по колоде равномерно со случайным сдвигом. Совместные треки
  («A • B») сторожат обоих: потом проход ``_spread_artists`` раздвигает соседей
  с общим артистом.
* На стыке колод последние ``JUNCTION`` треков старой не попадают в первые
  ``JUNCTION`` новой — иначе конец одного круга и начало другого звучали бы
  как повтор.
* Новые треки набора встают в случайное место оставшейся части; убранные
  исчезают. Повтор строки в подборке — один трек.
* Конец круга, где остались почти одни пропускаемые, закрывается досрочно, а
  «Перемешать заново» при маленьком остатке начинает новый круг (12.12.2026:
  у «Любимого» в остатке было 67 треков из 1120, 46 уже пропускались, и кнопка
  тасовала только их).
* Соседей в собранной колоде подбирает порядок «как диджей»
  (adder/djorder.py): из ближайших треков следующим встаёт тот, к которому
  переход сведётся лучше всего; трек уезжает не дальше нескольких мест.
* В обычное перемешивание подборки подмешивается похожее из фонотеки (каждый
  ``MIX_EVERY``-й трек, настройка ``library_mix``). Подмешанные живут рядом с
  колодой (``extra``/``extra_heard``) и курсор круга не двигают.
* ``STEER_AFTER`` ранних пропусков подряд в этой колоде — «не то настроение»:
  следующая выдача ставит вперёд треки из других облаков звучания
  (adder/sonic.py). На айфоне 03–13.12.2026 треки листали кнопками экрана
  блокировки — 323 из 476 пропущены за первые 10 с, а колода продолжала тем
  же рядом.
"""

import json
import logging
import random
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

from . import db, djorder

logger = logging.getLogger(__name__)

LIBRARY_KEY = "library"

# Сколько треков с конца старой колоды не пускать в начало новой. В маленьком
# наборе — треть: при сорока треках запрет на сто означал бы «никогда».
JUNCTION = 100

# Пропуск раньше стольких секунд — «не сейчас», а не «сыграно». Как и в
# плеере (SKIP_THRESHOLD_SECONDS).
SKIP_SECONDS = 30

# Осталось меньше — следующая колода собирается заранее и отдаётся клиенту
# началом: плеер переходит в новый круг без паузы на сеть.
NEXT_WHEN_LEFT = 50
NEXT_SHOWN = 50

# Бронь для двух устройств: первые столько выданных и на столько секунд.
# Полчаса, а не дольше: один человек закрыл ноутбук и открыл телефон —
# новая сессия должна продолжить с курсора, а не с шестнадцатого трека.
# Играющее устройство продлевает бронь каждой сверкой (раз в 8 треков).
LEASE_SIZE = 15
LEASE_SECONDS = 30 * 60

# Дальше стольких треков артистов не раздвигаем: у артиста с половиной
# подборки всё равно не выйдет, а у редких хватает и этого.
MAX_GAP = 8
# Насколько далеко вперёд искать трек на замену при раздвигании.
SEARCH = 60

# Досрочный конец круга: несыгранного не больше этой доли, и больше
# ``DREGS_MAJORITY`` его — пропускаемое (уже пропускалось в этом круге или
# вкус ниже ``DREG_WEIGHT``: один свежий ранний пропуск даёт ≈ 0,5).
DREGS_SHARE = 0.10
DREGS_MAJORITY = 0.6
DREG_WEIGHT = 0.7

# «Перемешать заново» начинает новый круг, когда несыгранного не больше этой
# доли: переставлять осталось мало, и кнопка крутила бы одни и те же треки.
FRESH_ON_RESHUFFLE = 0.25

# Подмес из фонотеки: каждый MIX_EVERY-й трек выдачи — похожий, не из
# подборки. Запас подмешанных пополняется, когда несыгранных меньше MIX_LOW.
MIX_EVERY = 5
MIX_LOW = 10
MIX_BATCH = 40
MIX_KEY = "library_mix"
# Сколько убранных из набора помнить, чтобы не подмешивать их обратно.
GONE_KEEP = 500
# Смена звучания после пропусков подряд (см. начало файла).
STEER_AFTER = 3
STEER_PULL = 8  # сколько треков другого звучания встаёт вперёд
STEER_SEARCH = 150  # где их искать: в начале остатка круга (при only — среди треков очереди)
# Подбор ничего не дал — следующая попытка не раньше.
MIX_DRY_SECONDS = 3600

# Сколько раз считать выдачу вне замка, если колоду за это время меняли;
# дальше — под замком: выдача должна кончиться, как бы часто ни приходили
# прослушивания.
TRIES = 3

# Один на все колоды. Под ним — только прочесть, сверить и записать: его же
# ждут прослушивания и «убрал» (см. _settle).
_LOCK = threading.RLock()
# key → device → (до какого времени, какие пути)
_LEASES: dict[str, dict[str, tuple[float, frozenset[str]]]] = {}


def playlist_key(name: str) -> str:
    return "playlist:" + name


def artists_of(row: dict) -> list[str]:
    """Артисты трека для баланса: «A • B» — оба, регистр и пробелы не важны."""
    raw = row.get("artist") or row.get("albumartist") or ""
    names = [" ".join(part.lower().split()) for part in raw.split("•")]
    return [name for name in names if name]


# ---------------------------------------------------------------------------
# Сборка колоды


Meta = dict[str, dict]


def _balanced(
    paths: list[str],
    key: Callable[[str], str],
    rng: random.Random,
    inner: Callable[[list[str]], list[str]] | None = None,
) -> list[str]:
    """Сбалансированное перемешивание (Фидлер): каждая группа — равномерно
    по отрезку [0, 1) со случайным началом и разбросом шага ±10 %; порядок
    внутри группы даёт ``inner`` (по альбому), иначе — случайный."""
    groups: dict[str, list[str]] = {}
    for path in paths:
        groups.setdefault(key(path), []).append(path)
    placed: list[tuple[float, float, str]] = []
    for group in groups.values():
        seq = inner(group) if inner else rng.sample(group, len(group))
        step = 1.0 / len(seq)
        pos = rng.random() * step
        for path in seq:
            placed.append((pos, rng.random(), path))
            pos += step * rng.uniform(0.9, 1.1)
    placed.sort()
    return [path for _, _, path in placed]


def _gaps(order: list[str], meta: Meta) -> dict[str, int]:
    """Как далеко друг от друга держать треки каждого артиста: половина
    равномерного шага, но не больше MAX_GAP и не меньше 1 (то есть «без
    условий»)."""
    counts: dict[str, int] = {}
    for path in order:
        for name in artists_of(meta.get(path, {})):
            counts[name] = counts.get(name, 0) + 1
    n = len(order)
    return {name: max(1, min(MAX_GAP, n // (2 * c))) for name, c in counts.items()}


def _clashes(
    order: list[str], i: int, artists: list[str], gaps: dict[str, int], meta: Meta
) -> bool:
    """Встал бы трек с ``artists`` на место ``i`` ближе положенного к своему?"""
    for name in artists:
        gap = gaps.get(name, 1)
        for j in range(max(0, i - gap + 1), i):
            if name in artists_of(meta.get(order[j], {})):
                return True
    return False


def _spread_artists(
    order: list[str],
    meta: Meta,
    gaps: dict[str, int],
    frozen_head: int = 0,
    avoid: frozenset[str] = frozenset(),
) -> list[str]:
    """Раздвинуть треки одного артиста, которые баланс оставил рядом.

    В основном это совместные треки: баланс раскладывает их по первому
    артисту, второй оказывается где придётся. Трек, который встал слишком
    близко к своему, меняется местами с ближайшим следующим, которому здесь
    можно. Поздние места проверяются после ранних, так что сдвиг не ломает
    уже проверенное. ``avoid`` (хвост прошлой колоды) в первые
    ``frozen_head`` мест не переезжает.
    """
    out = list(order)
    for i in range(len(out)):
        if not _clashes(out, i, artists_of(meta.get(out[i], {})), gaps, meta):
            continue
        for j in range(i + 1, min(len(out), i + SEARCH)):
            candidate = out[j]
            if i < frozen_head and candidate in avoid:
                continue
            if not _clashes(out, i, artists_of(meta.get(candidate, {})), gaps, meta):
                out.insert(i, out.pop(j))
                break
        else:
            # Впереди замены нет (конец колоды) — обмен с более ранним треком,
            # если обоим на новых местах хорошо с обеих сторон.
            for k in range(i - 1, max(-1, i - SEARCH), -1):
                if k < frozen_head and out[i] in avoid:
                    continue
                out[k], out[i] = out[i], out[k]
                if _fits(out, k, gaps, meta) and _fits(out, i, gaps, meta):
                    break
                out[k], out[i] = out[i], out[k]
    return out


def _fits(order: list[str], pos: int, gaps: dict[str, int], meta: Meta) -> bool:
    """Трек на месте ``pos`` не ближе положенного к своим ни слева, ни справа."""
    for name in artists_of(meta.get(order[pos], {})):
        gap = gaps.get(name, 1)
        for j in range(max(0, pos - gap + 1), min(len(order), pos + gap)):
            if j != pos and name in artists_of(meta.get(order[j], {})):
                return False
    return True


def junction_size(n: int) -> int:
    return min(JUNCTION, n // 3)


# Вкус в колоде (adder/taste.py): место трека p ∈ [0, 1) в сбалансированной
# колоде становится p ** множитель. Любимое (множитель > 1) уезжает к началу
# круга, пропускаемое (< 1) — к концу: при круге в тысячу треков до конца
# доходят редко, то есть такое звучит реже. Пределы — чтобы один трек не
# прилипал к самому началу или концу каждого круга.
WEIGHT_MIN = 0.05
WEIGHT_MAX = 3.0

Weight = Callable[[str], float]
# Похожее из фонотеки: принимает, чего не предлагать, отдаёт пути по порядку.
Mix = Callable[[set[str]], list[str]]
# Перечитать набор колоды и теги — какие они сейчас.
Reread = Callable[[], tuple[list[str], Meta]]


def _by_taste(order: list[str], weight: Weight, rng: random.Random) -> list[str]:
    n = len(order)
    keyed = []
    for i, path in enumerate(order):
        pos = (i + rng.random()) / n
        m = min(max(float(weight(path)), WEIGHT_MIN), WEIGHT_MAX)
        keyed.append((pos**m, path))
    keyed.sort()
    return [path for _, path in keyed]


def build(
    paths: Iterable[str],
    meta: Meta,
    rng: random.Random,
    avoid: Iterable[str] = (),
    weight: Weight | None = None,
) -> list[str]:
    """Новая колода из ``paths``: баланс по артисту и альбому, ``avoid``
    (последние треки прошлой колоды) — не в первых ``junction_size`` местах,
    ``weight`` — множитель вкуса трека (см. ``_by_taste``)."""
    unique = list(dict.fromkeys(paths))
    if not unique:
        return []

    def primary(path: str) -> str:
        names = artists_of(meta.get(path, {}))
        # Без артиста — сам по себе: «никто» не артист, которого надо раздвигать.
        return names[0] if names else "\0" + path

    def album_order(group: list[str]) -> list[str]:
        def album(path: str) -> str:
            name = " ".join(str(meta.get(path, {}).get("album") or "").lower().split())
            return name or "\0" + path

        return _balanced(group, album, rng)

    order = _balanced(unique, primary, rng, album_order)
    if weight is not None:
        order = _by_taste(order, weight, rng)

    head = junction_size(len(order))
    blocked = frozenset(avoid) & set(order)
    if head and blocked:
        free = [p for p in order if p not in blocked]
        head = min(head, len(free))
        tail = free[head:]
        for path in (p for p in order if p in blocked):
            tail.insert(rng.randint(0, len(tail)), path)
        order = free[:head] + tail
    gaps = _gaps(order, meta)
    order = _spread_artists(order, meta, gaps, head, blocked)
    return _dj_order(order, meta, gaps, head, blocked)


def _dj_order(
    order: list[str], meta: Meta, gaps: dict[str, int], head: int, blocked: frozenset[str]
) -> list[str]:
    """Соседи — с лучшим переходом (adder/djorder.py, настройка ``dj_order``).
    Разнос артистов и запрет хвоста прошлого круга в начале нового — те же."""
    if len(order) < 3 or not djorder.enabled():
        return order
    prof = djorder.profiles()
    if not prof:
        return order

    def clash(done: list[str], cand: str) -> bool:
        if len(done) < head and cand in blocked:
            return True
        return _clashes(done, len(done), artists_of(meta.get(cand, {})), gaps, meta)

    try:
        mixed = djorder.sequence(order, prof, djorder.similar_from_db(order), clash)
    except Exception:  # noqa: BLE001 — порядок без диджея лучше, чем без колоды
        logger.exception("dj order failed; plain order kept")
        return order
    # Трек, который обогнали WINDOW раз, встаёт без выбора — иногда рядом со
    # своим артистом. Разнос — ещё раз, как после баланса.
    return _spread_artists(mixed, meta, gaps, head, blocked)


# ---------------------------------------------------------------------------
# Хранение


def _stored(key: str) -> str | None:
    """Колода, как она лежит в базе, — по этой строке видно, меняли ли её."""
    rows = db.db_query("SELECT state FROM decks WHERE key = ?", (key,))
    return rows[0]["state"] if rows else None


def _load(key: str) -> dict | None:
    return _parse(key, _stored(key))


def _parse(key: str, stored: str | None) -> dict | None:
    if stored is None:
        return None
    try:
        state = json.loads(stored)
    except (TypeError, ValueError):
        logger.warning("Deck %s: broken state, starting over", key, extra={"task_id": "deck"})
        return None
    return state if isinstance(state, dict) and isinstance(state.get("order"), list) else None


def _save(key: str, state: dict) -> None:
    db.db_exec(
        "INSERT INTO decks(key, state, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at",
        (key, json.dumps(state, ensure_ascii=False), time.time()),
    )


def _settle[Plan, Answer](
    key: str,
    plan: Callable[[dict | None], tuple[dict, bool, Plan]],
    finish: Callable[[Plan, bool], Answer],
) -> Answer:
    """Посчитать колоду вне замка и записать, если её за это время не тронули.

    ``plan`` получает прочитанное состояние и отдаёт новое, «поменялось ли» и
    своё для ``finish``; он может быть долгим (сборка круга, подбор похожего,
    первая загрузка звучания — до секунд) и зовётся заново, если пришло
    прослушивание, пропуск или чужая выдача: иначе запись стёрла бы их.
    ``finish`` — под замком, сразу после записи: брони двух устройств
    раздаются по очереди. Второе, что он получает, — «колоды больше нет»: её
    посреди расчёта переименовали или убрали. Ответ тогда годен, а запись и
    бронь вернули бы её под старым именем. Раньше весь расчёт шёл под замком, и прослушивания
    со всех устройств ждали его (журнал 14.12.2026: выдача 5,4 с)."""
    existed = False
    for left in range(TRIES, -1, -1):
        held: AbstractContextManager[Any] = nullcontext() if left else _LOCK
        with held:
            before = _stored(key)
            existed = existed or before is not None
            state, changed, rest = plan(_parse(key, before))
            with _LOCK:
                now = _stored(key)
                gone = existed and now is None
                if now != before and not gone:
                    continue
                if changed and not gone:
                    _save(key, state)
                return finish(rest, gone)
    raise AssertionError("unreachable: the last try holds the lock")


def _fresh(
    round_no: int,
    members: list[str],
    meta: Meta,
    rng: random.Random,
    avoid: Iterable[str],
    now: float,
    weight: Weight | None = None,
) -> dict:
    return {
        "round": round_no,
        "started_at": now,
        "order": build(members, meta, rng, avoid, weight),
        "heard": [],
        "moved": [],
        "next": None,
        "extra": [],
        "extra_heard": [],
    }


def _remaining(state: dict) -> list[str]:
    heard = set(state["heard"])
    return [p for p in state["order"] if p not in heard]


def _roll(
    state: dict,
    members: list[str] | None,
    meta: Meta | None,
    rng: random.Random,
    now: float,
    weight: Weight | None = None,
) -> dict:
    """Следующий круг: собранная заранее колода или новая."""
    nxt = state.get("next")
    if nxt is None:
        assert members is not None and meta is not None
        tail = (state["heard"] + _remaining(state))[-junction_size(len(state["order"])) :]
        fresh = _fresh(state["round"] + 1, members, meta, rng, tail, now, weight)
        fresh["gone"] = state.get("gone", [])
        return fresh
    return {
        "round": state["round"] + 1,
        "started_at": now,
        "order": nxt,
        "heard": [],
        "moved": [],
        "next": None,
        "extra": [],
        "extra_heard": [],
        "gone": state.get("gone", []),
    }


def _only_dregs_left(state: dict, weight: Weight | None) -> bool:
    """Остаток круга — почти одни пропускаемые: круг пора закрыть."""
    remaining = _remaining(state)
    if not remaining or len(remaining) > DREGS_SHARE * len(state["order"]):
        return False
    moved = set(state["moved"])
    dregs = sum(
        1
        for p in remaining
        if p in moved or (weight is not None and float(weight(p)) < DREG_WEIGHT)
    )
    return dregs > DREGS_MAJORITY * len(remaining)


def _fresh_on_reshuffle(state: dict) -> bool:
    return bool(state["order"]) and len(_remaining(state)) <= FRESH_ON_RESHUFFLE * len(
        state["order"]
    )


def _extras(state: dict, members: list[str], meta: Meta, mix: Mix) -> list[str]:
    """Несыгранные подмешанные этого круга; меньше ``MIX_LOW`` — пополнить.
    Состояние меняется на месте, сохраняет вызывающий."""
    have = set(members)
    heard = set(state.setdefault("extra_heard", []))
    extra = state.setdefault("extra", [])
    left = [p for p in extra if p not in heard and p in meta and p not in have]
    now = time.time()
    if len(left) < MIX_LOW and now - state.get("mix_dry_at", 0) > MIX_DRY_SECONDS:
        try:
            more = mix(set(extra) | have | set(state.get("gone", [])))
        except Exception:  # noqa: BLE001 — подмес — дополнение, колода важнее
            logger.exception("Deck: library mix failed", extra={"task_id": "deck"})
            more = []
        # Ничего нового — не спрашивать на каждой выдаче: подбор не дешёвый.
        state["mix_dry_at"] = now if not [p for p in more if p not in extra] else 0
        for p in more:
            if p in meta and p not in have and p not in extra:
                extra.append(p)
                left.append(p)
                if len(left) >= MIX_BATCH:
                    break
    return left


def _interleave(order: list[str], extras: list[str]) -> list[str]:
    """После каждых ``MIX_EVERY - 1`` треков колоды — один подмешанный."""
    out: list[str] = []
    pending = iter(extras)
    for i, path in enumerate(order):
        out.append(path)
        if (i + 1) % (MIX_EVERY - 1) == 0:
            nxt = next(pending, None)
            if nxt is not None:
                out.append(nxt)
    return out


def _entry(path: str, meta: Meta) -> dict:
    row = meta.get(path, {})
    return {
        "path": path,
        "title": row.get("title") or "",
        "artist": row.get("artist") or "",
        "album": row.get("album") or "",
        "duration": row.get("duration"),
    }


def mix_enabled() -> bool:
    """«Похожее из фонотеки» в обычном перемешивании подборки (по умолчанию да)."""
    try:
        rows = db.db_query("SELECT value FROM settings WHERE key = ?", (MIX_KEY,))
    except Exception:  # noqa: BLE001 — нет таблицы в старой базе — как по умолчанию
        return True
    return not rows or rows[0]["value"] != "off"


def set_mix_enabled(on: bool) -> None:
    db.db_exec(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (MIX_KEY, "on" if on else "off")
    )


def _insert_remaining(state: dict, path: str, rng: random.Random) -> None:
    """Поставить ``path`` в случайное место оставшейся (не сыгранной) части."""
    heard = set(state["heard"])
    slots = [i for i, p in enumerate(state["order"]) if p not in heard]
    k = rng.randint(0, len(slots))
    if k < len(slots):
        state["order"].insert(slots[k], path)
    else:
        state["order"].append(path)


# Фонотека вдруг меньше этой доли колоды — не верим ей: индекс собирается
# целиком и подменяется разом, так что такое бывает, когда диск не смонтирован
# или папка пуста. Убранное стёрло бы и сыгранное, а вернувшееся встало бы в
# колоду заново. Порог низкий: настоящая чистка фонотеки (даже вдвое) должна
# пройти, иначе колода застряла бы на удалённых треках.
SHRINK_GUARD = 0.1


def _members_for(key: str, state: dict, members: list[str]) -> list[str]:
    """Набор, по которому сверять колоду. Фонотека, вдруг сжавшаяся почти до
    нуля, — это несмонтированный диск, а не правда: тогда колода
    остаётся как есть. Подборку человек вправе сократить хоть до одного трека."""
    if key != LIBRARY_KEY or not state["order"]:
        return members
    if len(set(members) & set(state["order"])) >= SHRINK_GUARD * len(state["order"]):
        return members
    logger.warning(
        "Deck: library shrank from %d to %d tracks, not trusted this time",
        len(state["order"]),
        len(members),
        extra={"task_id": "deck"},
    )
    return list(state["order"])


def _sync(state: dict, members: list[str], rng: random.Random) -> bool:
    """Подогнать колоду под нынешний набор. True — что-то поменялось."""
    have = set(members)
    changed = False
    # Убранное из подборки не возвращается в неё подмесом из фонотеки.
    gone = [p for p in state["order"] if p not in have]
    if gone:
        state["gone"] = (state.get("gone", []) + gone)[-GONE_KEEP:]
    for field in ("order", "heard", "moved"):
        kept = [p for p in state[field] if p in have]
        if len(kept) != len(state[field]):
            state[field] = kept
            changed = True
    if state.get("next") is not None:
        kept = [p for p in state["next"] if p in have]
        if len(kept) != len(state["next"]):
            state["next"] = kept
            changed = True
    known = set(state["order"])
    for path in members:
        if path in known:
            continue
        _insert_remaining(state, path, rng)
        if state.get("next") is not None:
            # Не в начало следующей: в конце этой он уже может стоять.
            head = min(junction_size(len(state["next"]) + 1), len(state["next"]))
            state["next"].insert(rng.randint(head, len(state["next"])), path)
        known.add(path)
        changed = True
    return changed


# ---------------------------------------------------------------------------
# Выдача и прослушивания


def _leased_by_others(key: str, device: str, now: float) -> set[str]:
    out: set[str] = set()
    leases = _LEASES.get(key, {})
    for other, (until, paths) in list(leases.items()):
        if until <= now:
            del leases[other]
        elif other != device:
            out |= paths
    return out


Cloud = Callable[[str], int | None]


def _steer(state: dict, meta: Meta, cloud: Cloud, wanted: set[str] | None = None) -> bool:
    """Поставить вперёд треки других облаков, чем у пропущенных подряд.

    Только перестановка остатка круга: сыгранное, круг и состав не меняются.
    Раз пропущенные в этом круге (``moved``) вперёд не тянутся, соседние
    вытянутые не делят артиста. ``wanted`` — перемешивание очереди: вперёд
    только её треки, другие плеер не сыграет."""
    skipped = state.pop("steer", None) or []
    avoid = {c for c in (cloud(p) for p in skipped) if c is not None}
    if not avoid:
        return False
    heard = set(state["heard"])
    remaining = [p for p in state["order"] if p not in heard]
    moved = set(state["moved"]) | set(skipped)
    picks: list[str] = []
    last: set[str] = set()
    near = [p for p in remaining if wanted is None or p in wanted][:STEER_SEARCH]
    for path in near:
        if path in moved:
            continue
        c = cloud(path)
        if c is None or c in avoid:
            continue
        names = set(artists_of(meta.get(path, {})))
        if names & last:
            continue
        picks.append(path)
        last = names
        if len(picks) == STEER_PULL:
            break
    if len(picks) < 2:
        if wanted is not None:
            # Очередь короткая или не та — просьба ждёт выдачи, где её можно
            # выполнить (рецензия 14.12.2026); дослушанный трек её снимет.
            state["steer"] = skipped
        return False
    chosen = set(picks)
    done = [p for p in state["order"] if p in heard]
    state["order"] = done + picks + [p for p in remaining if p not in chosen]
    return True


def wants_steer(key: str) -> bool:
    """Ждёт ли колода смены звучания — только тогда служба загружает
    пространство звучания (его сборка — секунды)."""
    with _LOCK:
        state = _load(key)
        return bool(state and state.get("steer"))


def _count_streak(state: dict, path: str, early_skip: bool) -> bool:
    """Ранние пропуски подряд в своей колоде. Набралось ``STEER_AFTER`` —
    следующая выдача меняет звучание. Возвращает, поменялось ли состояние."""
    streak = state.get("streak", [])
    if not early_skip:
        # Дослушал — серия с начала, и несработавшая просьба (выдачи после
        # пропусков не было: без сети) уже не про «сейчас» (журнал 14.12.2026).
        if not streak and "steer" not in state:
            return False
        state["streak"] = []
        state.pop("steer", None)
        return True
    if path not in streak:
        streak = [*streak, path][-STEER_AFTER:]
    if len(streak) >= STEER_AFTER:
        state["steer"] = streak
        streak = []
    state["streak"] = streak
    return True


@dataclass
class _Planned:
    """Посчитанная выдача: что решили вне замка и отдаём под ним."""

    state: dict
    meta: Meta
    remaining: list[str]
    extras: list[str]
    steered: bool
    closed: str  # запись о досрочном конце круга — в журнал, когда он правда кончился


def take(
    key: str,
    members: list[str],
    meta: Meta,
    device: str,
    only: Iterable[str] | None = None,
    now: float | None = None,
    rng: random.Random | None = None,
    weight: Weight | None = None,
    mix: Mix | None = None,
    cloud: Cloud | None = None,
    reread: Reread | None = None,
    anew: bool = False,
) -> dict[str, Any]:
    """Что играть дальше: несыгранное этого круга по порядку колоды.

    ``only`` — только эти пути (перемешивание очереди, а не всего набора).
    Когда несыгранного меньше ``NEXT_WHEN_LEFT``, к ответу прикладывается
    начало следующей колоды (``next``) — её номер ``round + 1``. ``mix`` —
    похожее из фонотеки: каждый ``MIX_EVERY``-й трек ответа (кроме ``only``),
    их теги — в ``extra``.

    ``reread`` — перечитать набор и теги. Зовётся на каждом расчёте и после
    чтения колоды: файл трека могли заменить (``rename_path``), а подборку
    поправить, пока шёл прошлый, — по старому набору новый путь выпал бы
    вместе с «сыграно», и трек прозвучал бы в круге ещё раз. ``anew`` —
    сначала перемешать несыгранное заново (``reshuffle``).
    """
    now = time.time() if now is None else now
    rng = rng or random.Random()
    wanted = set(only) if only is not None else None
    mixed: dict[frozenset[str], list[str]] = {}

    def mix_once(exclude: set[str]) -> list[str]:
        # Колоду тронули посреди расчёта — он пойдёт заново, а подбор похожего
        # (самая долгая часть) от прослушивания не меняется.
        assert mix is not None
        asked = frozenset(exclude)
        if asked not in mixed:
            mixed[asked] = mix(exclude)
        return mixed[asked]

    def plan(state: dict | None) -> tuple[dict, bool, _Planned]:
        have, tags = reread() if reread is not None else (members, meta)
        own = list(dict.fromkeys(have))
        closed = ""
        if state is None:
            state = _fresh(1, own, tags, rng, (), now, weight)
            changed = True
        else:
            own = _members_for(key, state, own)
            changed = _sync(state, own, rng)
            if anew:
                state = _anew(state, own, tags, rng, now, weight, only is None)
                changed = True
        if state["order"] and not _remaining(state):
            state = _roll(state, own, tags, rng, now, weight)
            changed = True
        elif only is None and _only_dregs_left(state, weight):
            closed = (
                f"round {state['round']} closed early,"
                f" {len(_remaining(state))} left are mostly skipped"
            )
            state = _roll(state, own, tags, rng, now, weight)
            changed = True
        steered = False
        if cloud is not None and state.get("steer"):
            # Пропущено подряд — дальше другое звучание. Облака трека
            # неизвестны (звук не разобран) — просьба снимается в _steer:
            # иначе висела бы до конца круга. Без ``cloud`` (служба не стала
            # грузить пространство) просьба ждёт следующей выдачи. Перемешивание
            # очереди (кнопка в плеере, ``only``) — тоже: так айфон и слушает
            # (журнал 14.12.2026), вперёд — только треки очереди.
            steered = _steer(state, tags, cloud, wanted)
            changed = True
        remaining = _remaining(state)
        if len(remaining) < NEXT_WHEN_LEFT and state.get("next") is None and own:
            tail = (state["heard"] + remaining)[-junction_size(len(state["order"])) :]
            state["next"] = build(own, tags, rng, tail, weight)
            changed = True
        extras: list[str] = []
        if mix is not None and wanted is None and own:
            before = (len(state.get("extra", [])), state.get("mix_dry_at", 0))
            extras = _extras(state, own, tags, mix_once)
            changed = changed or before != (len(state["extra"]), state.get("mix_dry_at", 0))
        return state, changed, _Planned(state, tags, remaining, extras, steered, closed)

    def finish(planned: _Planned, gone: bool) -> dict[str, Any]:
        state, remaining, extras = planned.state, planned.remaining, planned.extras
        if planned.closed and not gone:
            logger.info("Deck %s: %s", key, planned.closed, extra={"task_id": "deck"})
        busy = _leased_by_others(key, device, now)
        extras = [p for p in extras if p not in busy]
        order = [p for p in remaining if p not in busy and (wanted is None or p in wanted)]
        if not order:
            # Всё несыгранное забронировано другим устройством: лучше повтор,
            # чем тишина.
            order = [p for p in remaining if wanted is None or p in wanted]
        if wanted is not None:
            # Перемешивание очереди (кнопка в плеере): играет вся очередь —
            # несыгранное в этом круге первым, сыгранное за ним, тоже в порядке
            # колоды. Иначе очередь из двадцати найденных, уже слышанных в
            # круге, сжалась бы до пустой.
            have = set(order)
            order += [p for p in state["order"] if p in wanted and p not in have]
        nxt: list[str] = []
        if len(remaining) < NEXT_WHEN_LEFT and state.get("next"):
            nxt = [p for p in state["next"] if wanted is None or p in wanted][:NEXT_SHOWN]
        if device and not gone:
            # Подмешанное между ними — тоже: иначе оба устройства сыграли бы его.
            near = order[:LEASE_SIZE]
            _LEASES.setdefault(key, {})[device] = (
                now + LEASE_SECONDS,
                frozenset(near + extras[: len(near) // (MIX_EVERY - 1)]),
            )
        if extras:
            order = _interleave(order, extras)
            shown = set(order)
            extras = [p for p in extras if p in shown]
        # Ранние пропуски, уже переставленные в этом круге: плеер возвращает
        # пропущенный трек в маршрут только по этому списку. Ответ мог
        # собраться раньше, чем дошёл сам пропуск (плеер шлёт их разом), и
        # тогда трек стоял бы на старом месте — сразу за играющим (12.12.2026).
        rest = set(remaining)
        moved = [p for p in state["moved"] if p in rest and (wanted is None or p in wanted)]
        return {
            "key": key,
            "round": state["round"],
            "order": order,
            "next": nxt,
            "moved": moved,
            "extra": [_entry(p, planned.meta) for p in extras],
            "fresh_on_reshuffle": only is None and _fresh_on_reshuffle(state),
            "left": len(remaining),
            "total": len(state["order"]),
            "steered": planned.steered,
        }

    return _settle(key, plan, finish)


def _anew(
    state: dict,
    members: list[str],
    meta: Meta,
    rng: random.Random,
    now: float,
    weight: Weight | None,
    whole: bool,
) -> dict:
    """Новый порядок несыгранного; ``whole`` — всей колоды, а не очереди."""
    if whole and _fresh_on_reshuffle(state):
        # Новый круг — собранный заранее, если он есть: его начало, может
        # быть, уже играет другое устройство. Хвост старого (там и только что
        # слышанное) в начало нового не попадает.
        return _roll(state, members, meta, rng, now, weight)
    heard = set(state["heard"])
    done = [p for p in state["order"] if p in heard]
    state["order"] = done + build(_remaining(state), meta, rng, weight=weight)
    # Следующую колоду не трогаем: другое устройство, может быть, уже играет её
    # начало, и его прослушивания должны начать тот же круг.
    return state


def reshuffle(
    key: str,
    members: list[str],
    meta: Meta,
    device: str,
    only: Iterable[str] | None = None,
    now: float | None = None,
    rng: random.Random | None = None,
    weight: Weight | None = None,
    mix: Mix | None = None,
    reread: Reread | None = None,
) -> dict[str, Any]:
    """«Перемешать заново»: новый порядок несыгранной части круга. Сыгранное
    не возвращается до конца круга (решение владельца 19.11.2026). Несыгранного
    осталось мало (``FRESH_ON_RESHUFFLE``) — новый круг: иначе кнопка тасовала
    бы одни и те же десятки треков (12.12.2026).

    Перестановка и выдача — одним расчётом: между двумя колоду успевали
    переименовать, и вторая заводила её заново под старым именем."""
    return take(key, members, meta, device, only, now, rng, weight, mix, reread=reread, anew=True)


def _push_back(state: dict, path: str, rng: random.Random) -> None:
    """Перенести несыгранный ``path`` во вторую половину остатка круга."""
    state["moved"].append(path)
    heard = set(state["heard"])
    rest = [p for p in state["order"] if p not in heard and p != path]
    mine = [p for p in state["order"] if p not in heard].index(path)
    half = len(rest) // 2
    if mine < half:
        state["order"].remove(path)
        k = rng.randint(half, len(rest))
        if k < len(rest):
            state["order"].insert(state["order"].index(rest[k]), path)
        else:
            state["order"].append(path)


def _mark(state: dict, path: str, skipped: bool, played_seconds: float, rng: random.Random) -> bool:
    if path in state["heard"] or path not in state["order"]:
        return False
    if skipped and played_seconds < SKIP_SECONDS and path not in state["moved"]:
        _push_back(state, path, rng)
        return True
    state["heard"].append(path)
    return True


def _drop_mixed(state: dict, path: str) -> bool:
    """Подмешанный из фонотеки прозвучал, пропущен или убран — в этом круге
    больше не предлагается. Курсор колоды он не двигает."""
    if path not in state.get("extra", ()) or path in state.get("extra_heard", ()):
        return False
    state.setdefault("extra_heard", []).append(path)
    return True


def removed(path: str, rng: random.Random | None = None) -> list[str]:
    """Трек убрали из очереди обычного перемешивания: во всех колодах, где он
    есть, — во вторую половину остатка круга, как ранний пропуск (штраф —
    adder/taste.py). Второй раз за круг — уже «сыгран»: убирают дважды —
    значит, в этом круге он не нужен. Подмешанный к подборке в её круге больше
    не предлагается сразу. Возвращает ключи поменявшихся колод."""
    rng = rng or random.Random()
    changed: list[str] = []
    with _LOCK:
        for row in db.db_query("SELECT key FROM decks"):
            state = _load(row["key"])
            if state is None:
                continue
            mixed = _drop_mixed(state, path)
            if _mark(state, path, True, 0.0, rng) or mixed:
                _save(row["key"], state)
                changed.append(row["key"])
    return changed


def heard(
    path: str,
    *,
    started: float,
    played_seconds: float,
    skipped: bool,
    source_key: str | None = None,
    source_round: int | None = None,
    now: float | None = None,
    rng: random.Random | None = None,
) -> list[str]:
    """Засчитать прослушивание во всех колодах, где есть ``path``.

    ``source_key``/``source_round`` — из какой колоды и какого её круга трек
    взят (плеер шлёт их вместе с прослушиванием). Трек из следующего круга
    начинает этот круг; из прошлого — уже ничего не значит (пришёл без сети
    после смены круга). Без них решает время: прослушивание, которое
    кончилось раньше начала круга, — про прошлый круг. Возвращает ключи колод, которые поменялись.
    """
    now = time.time() if now is None else now
    rng = rng or random.Random()
    changed: list[str] = []
    with _LOCK:
        for row in db.db_query("SELECT key FROM decks"):
            key = row["key"]
            state = _load(key)
            if state is None:
                continue
            # Серия — только своих пропусков этого круга и треков этой колоды:
            # запоздавшее без сети из прошлого круга её не трогает (рецензия
            # 13.12.2026).
            member = (
                path in state["order"]
                or (state.get("next") is not None and path in state["next"])
                or path in state.get("extra", ())
            )
            streak_changed = (
                source_key == key
                and source_round == state["round"]
                and member
                and _count_streak(state, path, skipped and played_seconds < SKIP_SECONDS)
            )
            if streak_changed:
                _save(key, state)
                if key not in changed:
                    changed.append(key)
            if _drop_mixed(state, path):
                _save(key, state)
                changed.append(key)
            in_next = state.get("next") is not None and path in state["next"]
            if path not in state["order"] and not in_next:
                continue
            early_skip = skipped and played_seconds < SKIP_SECONDS
            if early_skip and source_key is None:
                # Пропуск не из колоды (альбом по порядку, умное, радио) — не
                # про обычное перемешивание: он только в журнале и во вкусе.
                continue
            rolled = False
            own_round = source_key == key and source_round is not None
            if own_round and source_round == state["round"] + 1 and in_next:
                state = _roll(state, None, None, rng, now)
                rolled = True
            elif (
                not (own_round and source_round == state["round"])
                and started + played_seconds < state["started_at"]
            ):
                # Без метки или с меткой другого круга решает время: кончилось до
                # начала круга — это про прошлый круг (пришло без сети). Кончилось
                # позже — услышано сейчас: второе устройство доигрывает свои
                # треки прошлого круга, а этот уже начался.
                continue
            if _mark(state, path, skipped, played_seconds, rng) or rolled:
                _save(key, state)
                changed.append(key)
    return changed


def forget_leases() -> None:
    """Для тестов: бронь живёт в памяти процесса."""
    with _LOCK:
        _LEASES.clear()


def rename_path(old: str, new: str) -> None:
    """Трек заменили файлом с другим путём (library.carry_history): место в
    колодах и «сыграно» переходят к новому — иначе он прозвучал бы ещё раз в
    том же круге. Так же — среди подмешанных и убранных из подборки."""
    with _LOCK:
        for row in db.db_query("SELECT key FROM decks"):
            state = _load(row["key"])
            if state is None:
                continue
            changed = False
            for field in ("order", "heard", "moved", "next", "extra", "extra_heard", "gone"):
                items = state.get(field)
                if not items or old not in items:
                    continue
                state[field] = list(dict.fromkeys(new if p == old else p for p in items))
                changed = True
            if changed:
                _save(row["key"], state)


def rename_playlist(old: str, new: str) -> bool:
    """Подборку переименовали: колода (порядок, «сыграно», номер круга) идёт
    за ней. Раньше под новым именем начиналась новая колода, а старая лежала
    до prune — и круг начинался заново. Колода под новым именем может быть
    только от удалённой подборки (живое имя rename не пустит) — она уходит."""
    old_key, new_key = playlist_key(old), playlist_key(new)
    if old_key == new_key:
        return False
    with _LOCK:
        if not db.db_query("SELECT 1 FROM decks WHERE key = ?", (old_key,)):
            return False
        db.db_exec("DELETE FROM decks WHERE key = ?", (new_key,))
        _LEASES.pop(new_key, None)
        db.db_exec(
            "UPDATE decks SET key = ?, updated_at = ? WHERE key = ?",
            (new_key, time.time(), old_key),
        )
        leases = _LEASES.pop(old_key, None)
        if leases:
            _LEASES[new_key] = leases
    return True


def prune(days: int) -> None:
    """Колоды, которых не касались ``days`` дней (подборку удалили или
    переименовали), — долой: heard перебирает все колоды на каждое прослушивание."""
    db.db_exec("DELETE FROM decks WHERE updated_at < ?", (time.time() - days * 86400,))
