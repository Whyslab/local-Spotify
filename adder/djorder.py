"""Порядок «как диджей»: рядом — треки, которые сводятся лучше всего (12.12.2026).

Колода (adder/deck.py) решает, *что* звучит в круге; этот модуль — *в каком
порядке* соседи: из ближайших ``WINDOW`` треков следующим берётся тот, к
которому переход от играющего сведётся лучше всего.

Оценка пары — тем же ``choose``, что выбирает способ перехода в сведении
(scripts/render_transition.py), по краям треков из таблицы ``boundaries``
(scripts/boundaries.py: концовка — темп и ровность ударов, начало — темп,
первый удар, голос, вход в силу). Замер 12.12.2026 на 150 сведённых парах:
признаки целого трека (тональность, энергия, общий темп) качество перехода
не предсказывают, решают края — у 68 из 109 «срезов» не сошёлся темп на
стыке, у 41 голос B вступал сразу.

Трек не уезжает дальше ``WINDOW`` мест от своего места в колоде (баланс по
артистам и вкус остаются), разнос артистов соблюдается.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import threading
from collections.abc import Callable

from . import db, runtime

logger = logging.getLogger(__name__)

SCRIPT = runtime.PROJECT.parent / "scripts" / "render_transition.py"
WINDOW = 8
# Похожесть звучания (косинус эмбеддингов) — добавка к оценке перехода:
# среди одинаково сводимых соседей ближе по стилю лучше.
SOUND_WEIGHT = 0.3
# Версия формы профиля (scripts/boundaries.py пишет её в "v"): строки другой
# версии не читаются и пересчитываются ночным разбором.
PROFILE_VERSION = 1
DJ_KEY = "dj_order"

_LOCK = threading.Lock()
_RT = None
_CACHE: dict = {"stamp": None, "profiles": {}}
_SOUND: dict = {"stamp": None, "vectors": {}}

Profiles = dict[str, dict]


def enabled() -> bool:
    """Настройка «Порядок как диджей» (по умолчанию вкл.)."""
    try:
        rows = db.db_query("SELECT value FROM settings WHERE key = ?", (DJ_KEY,))
    except Exception:  # noqa: BLE001 — старая база — как по умолчанию
        return True
    return not rows or rows[0]["value"] != "off"


def set_enabled(on: bool) -> None:
    db.db_exec(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (DJ_KEY, "on" if on else "off")
    )


def _rt():
    global _RT
    if _RT is None:
        spec = importlib.util.spec_from_file_location("render_transition", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _RT = module
    return _RT


def _valid(data: object) -> bool:
    """Профиль нынешней формы: битый или старый пропускается, а не роняет
    оценку всей колоды."""
    if not isinstance(data, dict) or data.get("v") != PROFILE_VERSION:
        return False
    out, inn = data.get("out"), data.get("in")
    if not isinstance(out, dict) or not isinstance(inn, dict):
        return False
    numbers = (
        out.get("tempo"),
        out.get("beats"),
        inn.get("tempo"),
        inn.get("beats"),
        inn.get("first"),
    )
    if not all(isinstance(x, (int, float)) for x in numbers):
        return False
    return inn.get("voice") is None or isinstance(inn.get("voice"), (int, float))


def profiles() -> Profiles:
    """Края треков (scripts/boundaries.py). Таблицы нет или база занята —
    пусто: колода тогда собирается без диджея, но собирается."""
    try:
        rows = db.db_query("SELECT COUNT(*) AS n, MAX(analyzed_at) AS at FROM boundaries")
        stamp = (rows[0]["n"], rows[0]["at"]) if rows else None
        with _LOCK:
            if _CACHE["stamp"] != stamp:
                loaded: Profiles = {}
                for row in db.db_query("SELECT path, data FROM boundaries"):
                    try:
                        data = json.loads(row["data"])
                    except ValueError:
                        continue
                    if _valid(data):
                        loaded[row["path"]] = data
                _CACHE.update(stamp=stamp, profiles=loaded)
            return _CACHE["profiles"]
    except Exception:  # noqa: BLE001 — края ещё не считались или база занята
        logger.warning("boundaries unreadable; deck without dj order", exc_info=True)
        return {}


def decide(a: dict, b: dict) -> dict:
    """Какой переход A → B сведёт сведение (его же ``choose``)."""
    out, inn = a["out"], b["in"]
    return _rt().choose(
        out["tempo"],
        inn["tempo"],
        out["beats"] > 20,
        inn["beats"] > 4,
        inn["first"],
        inn["voice"],
        inn["rise"],
        steady=bool(out["grid"] and inn["grid"]),
    )


def pair_score(a: dict | None, b: dict | None) -> float:
    """0…1: длинный переход в такт — лучше всего, через вступление — хорошо,
    короткий стык в такт (голос B сразу) — средне, темп не сошёлся — плохо."""
    if not a or not b:
        return 0.0
    try:
        d = decide(a, b)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 0.0
    if d["case"] == "beatmatch":
        return 0.6 + 0.4 * min(d["beats"], 32) / 32
    if d["case"] == "intro":
        return 0.7
    if d.get("reason") == "voice":
        return 0.3
    return 0.0


Similar = Callable[[str, str], float]
Clash = Callable[[list[str], str], bool]


def sequence(
    order: list[str],
    prof: Profiles,
    similar: Similar | None = None,
    clash: Clash | None = None,
) -> list[str]:
    """Переставить ``order``: следующий — лучший переход из ближайших WINDOW.

    ``clash(уже_выбранные, кандидат)`` — нельзя ставить кандидата следующим
    (артист слишком близко, хвост прошлого круга в начале нового). Трек,
    который обогнали WINDOW раз, встаёт без выбора: дальше WINDOW мест от
    своего он не уезжает, раньше — не больше чем на WINDOW - 1.
    """
    if len(order) < 3 or not prof:
        return list(order)
    pool = list(order)
    out: list[str] = []
    overtaken = [0] * len(pool)
    while pool:
        pick = 0
        if out and overtaken[0] < WINDOW:
            prev = out[-1]
            best = -1.0
            for i, cand in enumerate(pool[:WINDOW]):
                if clash is not None and clash(out, cand):
                    continue
                score = pair_score(prof.get(prev), prof.get(cand))
                if similar is not None:
                    score += SOUND_WEIGHT * similar(prev, cand)
                if score > best + 1e-9:
                    best, pick = score, i
        for i in range(pick):
            overtaken[i] += 1
        out.append(pool.pop(pick))
        overtaken.pop(pick)
    return out


def similar_from_db(paths: list[str]) -> Similar | None:
    """Похожесть звучания (косинус эмбеддингов таблицы sonic) для ``sequence``."""
    import numpy as np

    # Колода собирается под общей блокировкой колод: векторы читаются один
    # раз, пока таблица sonic не изменится (ревью 12.12.2026: 10 МБ на сборку).
    try:
        rows = db.db_query("SELECT COUNT(*) AS n, MAX(analyzed_at) AS at FROM sonic")
        stamp = (rows[0]["n"], rows[0]["at"]) if rows else None
        with _LOCK:
            if _SOUND["stamp"] != stamp:
                loaded: dict[str, np.ndarray] = {}
                for row in db.db_query("SELECT path, embedding FROM sonic"):
                    if row["embedding"]:
                        v = np.frombuffer(row["embedding"], dtype=np.float32)
                        loaded[row["path"]] = v / (float(np.linalg.norm(v)) or 1.0)
                _SOUND.update(stamp=stamp, vectors=loaded)
            vectors = _SOUND["vectors"]
    except Exception:  # noqa: BLE001 — звучание ещё не считалось
        return None
    if not vectors or not any(p in vectors for p in paths):
        return None

    def similar(a: str, b: str) -> float:
        va, vb = vectors.get(a), vectors.get(b)
        if va is None or vb is None:
            return 0.0
        return max(0.0, float(va @ vb))

    return similar
