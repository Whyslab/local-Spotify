"""Ровная громкость: тихие места трека звучат громче, громкие — как есть.

ReplayGain (loudness.py) уравнивает треки целиком, и это работает: средняя
громкость одинакова до 0,1 дБ. Но на слух сравнивают то, что звучит сейчас, а
начала треков расходятся от −31 до −17 LUFS (замер 400 треков, 18.12.2026):
листаешь — и один «тихий», другой «громкий». Здесь для каждого трека один раз
считается кривая подъёма: сколько дБ прибавить на какой секунде.

Правила кривой (их проверяет tests/test_leveling.py):
* подъём — от 0 до BOOST_MAX дБ; место не тише FLOOR не трогается;
* поправка трека вместе с подъёмом не выше 0 дБ — громче, чем записано в
  файле, не бывает, поэтому перегрузить звук подъём не может;
* к громкому месту подъём уже снят: удар после тихого вступления звучит как
  записан; вверх громкость идёт медленнее, чем вниз, — это не слышно как «насос».

Файлы не меняются: кривые лежат в таблице ``levels`` базы, плеер получает их
одним ответом (GET /api/levels) и ведёт громкость сам (web/player.js). Метка в
файле сменила бы его отпечаток, и телефон перекачал бы все скачанные треки.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import subprocess
import threading
from pathlib import Path

from . import config, db, library, loudness, runtime

logger = logging.getLogger(__name__)

VERSION = 1
FLOOR = loudness.REFERENCE_LUFS - 2.0  # тише этого (после ReplayGain) — поднимать
RATIO = 0.8  # доля недостающего: совсем ровно — это уже радио
BOOST_MAX = 6.0  # дБ
RISE = 1.0  # дБ в секунду вверх
FALL = 3.0  # дБ в секунду вниз, до громкого места
STEP_DB = 0.5  # шаг записи кривой
DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
EVERY = 600  # с: как часто искать новые и заменённые треки


class NotMeasured(Exception):
    """Сбой замера, а не файла: ffmpeg не запустился или не успел. Записать
    такому треку «кривой нет» — выключить ему «ровную громкость» навсегда."""


# Не успевшие за отведённое время — до перезапуска службы не пробовать снова.
_slow: set[tuple[str, str]] = set()

_MOMENTARY = re.compile(r"\bt:\s*([\d.]+)\s.*?\bM:\s*(-?[\d.]+|-inf|nan)\s")


def second_levels(path: Path, timeout: float = 120) -> list[float] | None:
    """Громкость каждой секунды файла (LUFS, без поправки); None — не измерить.

    Из покадровой (10 раз в секунду) мгновенной громкости ebur128: её окно —
    400 мс назад, поэтому секунде k принадлежат кадры с k+0,4 по k+1.
    """
    command = [
        "nice", "-n", "15",
        "ffmpeg", "-hide_banner", "-nostats", "-threads", "1", "-i", str(path), "-vn",
        "-af", "ebur128=framelog=info", "-f", "null", "-",
    ]  # fmt: skip
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, env=runtime.child_env()
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Кривая громкости %s не измерена: %s", path.name, exc)
        raise NotMeasured(str(exc)) from exc
    if result.returncode != 0:
        return None
    powers: dict[int, list[float]] = {}
    for at, value in _MOMENTARY.findall(result.stderr):
        t = float(at)
        second = math.ceil(t - 1e-6) - 1
        if t - second < 0.4 - 1e-6:
            continue  # окно захватывает прошлую секунду
        level = float(value) if value not in ("-inf", "nan") else -120.0
        powers.setdefault(second, []).append(10 ** (level / 10))
    if not powers:
        return None
    return [
        10 * math.log10(sum(powers[k]) / len(powers[k]) + 1e-12) if k in powers else -120.0
        for k in range(max(powers) + 1)
    ]


def boost_curve(levels: list[float], gain: float | None) -> list[float]:
    """Подъём (дБ) посреди каждой секунды (k + 0,5 с). gain — ReplayGain трека."""
    if not isinstance(gain, (int, float)) or gain >= 0 or not levels:
        return [0.0] * len(levels)  # поднимать некуда: выше записанного нельзя
    top = min(BOOST_MAX, -gain)
    n = len(levels)
    out = []
    for k in range(n):
        # Самая громкая из соседних секунд: короткая пауза перед ударом — это
        # музыка, а не тихое место, и к удару подъём уже снят.
        near = max(levels[max(0, k - 1) : k + 2]) + gain
        out.append(min(top, max(0.0, RATIO * (FLOOR - near))))
    for k in range(n - 2, -1, -1):
        out[k] = min(out[k], out[k + 1] + FALL)
    for k in range(1, n):
        out[k] = min(out[k], out[k - 1] + RISE)
    return out


def encode(curve: list[float]) -> str:
    """Знак на секунду, шаг 0,5 дБ, вниз (подъём не больше разрешённого);
    нули в конце не пишутся. «» — поднимать нечего."""
    return "".join(DIGITS[int(x / STEP_DB + 1e-9)] for x in curve).rstrip("0")


def curve_for(path: Path, gain: float | None) -> str | None:
    if not isinstance(gain, (int, float)) or gain >= 0:
        return ""
    levels = second_levels(path)
    return None if levels is None else encode(boost_curve(levels, gain))


def _known() -> dict[str, dict]:
    return {
        row["path"]: row for row in db.db_query("SELECT path, stamp, version, curve FROM levels")
    }


def fresh() -> dict[str, str]:
    """Непустые кривые треков, чей файл с тех пор не менялся."""
    known = _known()
    out = {}
    for row in library.library_index():
        found = known.get(row["path"])
        if (
            found
            and found["curve"]
            and found["version"] == VERSION
            and found["stamp"] == row["stamp"]
        ):
            out[row["path"]] = found["curve"]
    return out


def payload() -> tuple[bytes, str]:
    """Ответ /api/levels и его отпечаток."""
    body = json.dumps(
        {"step": STEP_DB, "curves": fresh()}, ensure_ascii=False, separators=(",", ":")
    ).encode()
    return body, '"' + hashlib.sha256(body).hexdigest()[:24] + '"'


def backfill(stop: threading.Event | None = None, limit: int | None = None) -> tuple[int, int]:
    """Досчитать недостающее. (посчитано, не вышло)."""
    known = _known()
    rows = library.library_index()
    if rows:
        for path in set(known) - {row["path"] for row in rows}:
            db.db_exec("DELETE FROM levels WHERE path = ?", (path,))
    done = failed = 0
    for row in rows:
        if (stop is not None and stop.is_set()) or (limit is not None and done >= limit):
            break
        if runtime.PROCESSING_URLS or not runtime.TASK_QUEUE.empty():
            break  # ждут загрузки — процессор им; остальное в следующий обход
        found = known.get(row["path"])
        if found and found["version"] == VERSION and found["stamp"] == row["stamp"]:
            continue
        # gain ещё нет — трек только что пришёл, громкость допишет ночной проход:
        # отпечаток сменится, и кривая посчитается.
        key = (row["path"], row["stamp"])
        if key in _slow:
            continue
        try:
            curve = curve_for(config.LIBRARY / row["path"], row.get("gain"))
        except NotMeasured as exc:
            failed += 1
            if isinstance(exc.__cause__, OSError):
                break  # ffmpeg не запускается — не запускается ни для кого
            _slow.add(key)
            continue
        if curve is None:
            failed += 1
            curve = ""  # не пробовать каждые десять минут: сменится файл — посчитается
        db.db_exec(
            "INSERT INTO levels(path, stamp, version, curve) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(path) DO UPDATE SET stamp = excluded.stamp,"
            " version = excluded.version, curve = excluded.curve",
            (row["path"], row["stamp"], VERSION, curve),
        )
        done += 1
    return done, failed


def start() -> threading.Thread:
    """Фоновый обход: через две минуты после старта, дальше раз в EVERY."""

    def loop() -> None:
        wait = 120.0
        while not runtime.shutdown_event.wait(wait):
            wait = EVERY
            try:
                done, failed = backfill(stop=runtime.shutdown_event)
                if done:
                    logger.info(
                        "Ровная громкость: посчитано %d, не вышло %d",
                        done,
                        failed,
                        extra={"task_id": "system"},
                    )
            except Exception:  # noqa: BLE001 — обход не должен ронять службу
                logger.exception("Ровная громкость: обход упал", extra={"task_id": "system"})

    thread = threading.Thread(target=loop, name="leveling", daemon=True)
    thread.start()
    return thread
