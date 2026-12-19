"""Проверка звука: каким трек пришёл и нет ли той же записи получше.

Часть роликов YouTube загружена уже испорченной: верхние частоты срезаны (файл
до загрузки сжимали), стерео сведено в моно. В фонотеке владельца 19.12.2026
таких нашлось 88 из 1938; для 22 на YouTube была та же запись целиком. Здесь
это делается само: каждый новый (или заменённый) файл меряется после
добавления, и если он плох — служба ищет ту же запись, сверяет и меняет её на
месте. Не нашла — честно пишет об этом («Настройки» → «Фонотека») и пробует
снова раз в RETRY_DAYS.

Свойства (их держит tests/test_soundcheck.py):
* файл меняется, только если доказано, что запись та же (``same``): совпал весь
  трек, нет расхождений длиной в слово, тембр прежний. Предел: слово тише музыки
  на 9 дБ и больше убрать незаметно для проверки можно (3 случая из 18);
* и только если кандидат лучше: хотя бы один изъян исчез, новых не появилось,
  а верх у него настоящий — движется вместе со звуком, а не дорисован;
* отказ ничего не меняет в фонотеке; проверенная версия второй раз не качается,
  а неудачи (сеть, отказ ролика) не повторяются чаще, чем говорит AGAIN;
* старый звук цел, замену можно откатить («⋯» → «Откатить замену»), и
  откаченный трек служба больше сама не трогает;
* трек из «Клипов» и файл не с YouTube не заменяются: первым занят человек,
  второй он принёс сам.

Почему отрезки в 0,15 с: сверка по секундам пропустила четыре копии с
заглушёнными словами (19.12.2026) — короткое слово в секунде громкой музыки
почти не видно.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import config, db, library, repair, runtime

if TYPE_CHECKING:
    from collections.abc import Iterator

    import numpy as np

logger = logging.getLogger(__name__)

VERSION = 2
RATE = 48000
FRAME = 4096
CUT_DB = 30.0  # перепад 14,3–15,2 → 16,5–17,5 кГц; обычно 6, у 95 % меньше 21
DULL_DB = -60.0  # 14,3–15,2 кГц против 1–8 кГц: верха нет совсем, перепад мерить не на чем
MONO_DB = -42.0  # разница каналов против их суммы
DOUBLE_KBPS = 270  # AAC с YouTube — до 130 (с Premium 256); больше — пережато из Opus
# Opus кончается стеной на 20 кГц; AAC такого битрейта из настоящего мастера идёт
# до 22. Замер 19.12.2026: у 24 файлов из 26, пережатых службой до 24.09, — от 36 до 64.
WALL_DB = 20.0
LONGEST = 15 * 60  # с: длиннее — сборник, его так не проверить

SAME_CORR = 0.97
WINDOW = 0.15  # с; отрезки идут внахлёст, через половину
NEAR = 133  # отрезков: ±5 с вокруг — с ними отрезок и сравнивается
# Несовпавшая доля отрезка сверх обычной для этого места трека. Замер 19.12.2026
# на 22 верных парах: у одной записи не больше 0,16 и 8 раз; слово в 0,2 с на
# 6 дБ тише музыки, убранное из-под неё, даёт от 0,2 (95 % мест).
ODD = 0.18
ODD_TIMES = 10.0
ODD_EVER = 0.28  # что бы ни было вокруг
WINDOW_DB = 4.0
ENDING = 15.0  # с: в конце то же, но громче, — это просто другое затухание
QUIET = 0.02  # доля мощности вокруг: тише — не судим
SILENT = 1e-5  # доля средней мощности трека: тише — тишина
EXTRA = 2e-3  # столько и громче за краем другой версии — уже музыка
BETTER_DB = 6.0  # на столько изъян должен уменьшиться, чтобы менять файл
WORSE_DB = 4.0  # и на столько больше терять в другом нельзя
TONE_DB = 0.5
TONE_BANDS = ((60, 250), (250, 1000), (1000, 4000), (4000, 8000), (8000, 12000), (12000, 15000))
ALIVE = 0.6

LENGTH_SLACK = 4.0
MAX_CANDIDATES = 4
RETRY_DAYS = 30
AGAIN = (3600.0, 6 * 3600.0, 86400.0)  # с: не вышло — снова; потом — через месяц
REST = 1.5  # с: передышка между замерами
FIRST_WAIT = 180.0
EVERY = 120.0

WORDS = {"cut": "срезан верх", "mono": "моно вместо стерео", "double": "сжат дважды"}


class Retry(Exception):
    """Не вышло сейчас (поиск не ответил, ролик не скачался) — позже."""


class Banned(Retry):
    """YouTube ограничил всех: этот трек ни при чём, попыткой не считается."""


# ---------------------------------------------------------------------------
# Замер
# ---------------------------------------------------------------------------


def _command(path: Path, rate: int, channels: int) -> list[str]:
    return [
        "nice", "-n", "15", "ffmpeg", "-v", "error", "-threads", "1", "-i", str(path),
        "-map", "0:a:0", "-t", str(LONGEST + 1), "-f", "f32le", "-ac", str(channels),
        "-ar", str(rate), "-",
    ]  # fmt: skip


def _decode(path: Path, rate: int) -> np.ndarray:
    """Весь трек, сведённый в один канал."""
    import numpy as np

    done = subprocess.run(
        _command(path, rate, 1), capture_output=True, timeout=600, stdin=subprocess.DEVNULL,
        env=runtime.child_env(),
    )  # fmt: skip
    if done.returncode != 0:
        raise RuntimeError(done.stderr.decode("utf-8", "replace").strip()[-200:] or "не читается")
    return np.frombuffer(done.stdout, np.float32)


def _pieces(path: Path, size: int) -> Iterator[np.ndarray]:
    """Стерео RATE кусками по size отсчётов."""
    import numpy as np

    with (
        tempfile.TemporaryFile() as said,
        subprocess.Popen(
            _command(path, RATE, 2), stdout=subprocess.PIPE, stderr=said,
            stdin=subprocess.DEVNULL, env=runtime.child_env(),
        ) as proc,
    ):  # fmt: skip
        guard = threading.Timer(600, proc.kill)
        guard.start()
        try:
            assert proc.stdout is not None
            while data := proc.stdout.read(size * 8):
                yield np.frombuffer(data[: len(data) // 8 * 8], np.float32).reshape(-1, 2)
            code = proc.wait()
        except BaseException:
            proc.kill()
            raise
        finally:
            guard.cancel()
        if code != 0:
            said.seek(0)
            raise RuntimeError(
                said.read().decode("utf-8", "replace").strip()[-200:] or "не читается"
            )


def _stream(path: Path) -> tuple[str, int, float]:
    done = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name,bit_rate:format=bit_rate,duration", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        env=runtime.child_env(),
    )  # fmt: skip
    found = json.loads(done.stdout or "{}")
    stream = (found.get("streams") or [{}])[0]
    whole = found.get("format") or {}
    rate = stream.get("bit_rate") or whole.get("bit_rate") or 0
    length = float(whole.get("duration") or 0)
    return str(stream.get("codec_name") or ""), round(int(rate) / 1000), length


def measure(path: Path) -> dict:
    """Каков звук файла. ``edge`` — на сколько дБ проваливается верх, ``top`` —
    сколько его вообще, ``side`` — сколько стерео, ``alive`` — идёт ли верх за
    звуком (1) или сам по себе (0)."""
    import numpy as np

    codec, kbps, length = _stream(path)
    result: dict = {"codec": codec, "kbps": kbps, "seconds": round(length, 1)}
    if length > LONGEST:
        return result
    hz = RATE / FRAME
    window = np.hanning(FRAME)
    names = {
        "all": (20, 20000),
        "body": (1000, 8000),
        "high": (14300, 15200),
        "air": (16500, 17500),
        "near": (12000, 15000),
        "far": (16200, 19500),
        "under": (19200, 19900),
        "over": (20600, 21500),
    }
    found: dict[str, list] = {name: [] for name in names}
    samples, middle, sides = 0, 0.0, 0.0
    # По кускам: трек целиком в памяти — это сотни мегабайт.
    for x in _pieces(path, 256 * FRAME):
        samples += len(x)
        mid, half = x.mean(1), (x[:, 0] - x[:, 1]) / 2
        middle += float(np.dot(mid, mid))
        sides += float(np.dot(half, half))
        n = len(mid) // FRAME
        spectrum = np.abs(np.fft.rfft(mid[: n * FRAME].reshape(n, FRAME) * window)) ** 2
        for name, (lo, hi) in names.items():
            found[name].append(spectrum[:, int(lo / hz) : int(hi / hz)].mean(1))
    seconds = round(samples / RATE, 1)
    result["seconds"] = seconds
    if seconds < 5:
        return result
    power = {name: np.concatenate(parts) for name, parts in found.items()}

    def level(name: str, where: np.ndarray) -> np.ndarray:
        return 10 * np.log10(power[name][where] + 1e-16)

    loud = power["all"] >= np.percentile(power["all"], 50)
    result["edge"] = round(float(np.median(level("high", loud) - level("air", loud))), 1)
    result["top"] = round(float(np.median(level("high", loud) - level("body", loud))), 1)
    result["wall"] = round(float(np.median(level("under", loud) - level("over", loud))), 1)
    tiny = 1e-14 * samples
    result["side"] = round(10 * float(np.log10((sides + tiny) / (middle + tiny))), 1)
    busy = power["body"] > np.percentile(power["body"], 40)
    near, far = level("near", busy), level("far", busy)
    if near.std() > 0 and far.std() > 0:
        result["alive"] = round(float(np.corrcoef(near, far)[0, 1]), 2)
    return result


def problems(found: dict) -> list[str]:
    """Изъяны по замеру; пусто — звук хороший (или мерить нечего)."""
    if "edge" not in found:
        return []
    bad = []
    if found["edge"] >= CUT_DB or found["top"] <= DULL_DB:
        bad.append("cut")
    if found["side"] < MONO_DB:
        bad.append("mono")
    if found["codec"] == "aac" and found["kbps"] >= DOUBLE_KBPS:
        bad.append("double")
    return bad


def better(old: dict, new: dict) -> bool:
    """Кандидат исправляет хоть что-то заметно и ничего не портит."""
    if "edge" not in new or "edge" not in old:
        return False
    was, now = set(problems(old)), set(problems(new))
    if not now < was:
        return False
    fixed = was - now
    # Граница — не улучшение: 30,1 → 29,9 дБ на слух то же самое.
    if "cut" in fixed and not (
        new.get("alive", 0.0) >= ALIVE
        and max(old["edge"] - new["edge"], new["top"] - old["top"]) >= BETTER_DB
    ):
        return False
    if "mono" in fixed and new["side"] - old["side"] < BETTER_DB:
        return False
    return (
        new["edge"] - old["edge"] <= WORSE_DB
        and old["top"] - new["top"] <= WORSE_DB
        and ("mono" in was or old["side"] - new["side"] <= WORSE_DB)
    )


# ---------------------------------------------------------------------------
# Та же ли запись
# ---------------------------------------------------------------------------


def _align(a: np.ndarray, b: np.ndarray, rate: int) -> int:
    """Сдвиг b против a в отсчётах, точный."""
    import numpy as np

    from . import censor

    step = rate // censor.LAG_RATE
    limit = int((abs(len(a) - len(b)) / rate + 5) * censor.LAG_RATE)
    rough = censor.find_lag(a[::step], b[::step], limit) * step

    def match(lag: int) -> float:
        x, y = (a[lag:], b) if lag >= 0 else (a, b[-lag:])
        m = min(len(x), len(y), 120 * rate)
        return float(np.dot(x[:m], y[:m]))

    return max(range(rough - 2 * step, rough + 2 * step + 1), key=match)


def _fraction(x: np.ndarray, y: np.ndarray) -> float:
    """На какую долю отсчёта y ещё опаздывает за x. У 4 кГц полсотчёта — уже
    четверть периода: без этого та же запись теряла до 2 % сходства."""
    import numpy as np

    n = min(len(x), len(y), 1 << 21)
    cross = np.fft.rfft(x[:n]) * np.conj(np.fft.rfft(y[:n]))
    turn = 2j * np.pi * np.arange(len(cross)) / n
    tries = np.linspace(-1, 1, 41)
    return float(max(tries, key=lambda t: float(np.sum((cross * np.exp(-turn * t)).real))))


def _shifted(y: np.ndarray, fraction: float) -> np.ndarray:
    import numpy as np

    if not fraction:
        return y
    spectrum = np.fft.rfft(y)
    spectrum *= np.exp(2j * np.pi * np.arange(len(spectrum)) / len(y) * fraction)
    return np.fft.irfft(spectrum, len(y))


def _odd(x: np.ndarray, y: np.ndarray, rate: int) -> np.ndarray:
    """Начала отрезков (в отсчётах), где y звучит не как x.

    Мерка — несовпавшая доля мощности против обычной вокруг: музыка под
    убранным словом остаётся, и отрезок похож на прежний, только хуже соседних."""
    import numpy as np
    from scipy.ndimage import median_filter

    size = int(WINDOW * rate)
    step = size // 2

    def sums(z: np.ndarray) -> np.ndarray:
        total = np.concatenate([[0.0], np.cumsum(z)])
        return np.maximum(total[size::step] - total[:-size:step], 0.0) if len(z) >= size else z[:0]

    pp, qq, pq = sums(x * x), sums(y * y), sums(x * y)
    n = min(len(pp), len(qq), len(pq))
    pp, qq, pq = pp[:n], qq[:n], pq[:n]
    usual = float(qq.sum() / (pp.sum() + 1e-12)) or 1.0
    # Громко хотя бы в одной версии: тишина на месте слова — тоже расхождение.
    loud = np.maximum(pp, qq / usual)
    around = np.convolve(loud, np.ones(NEAR), "same") / np.convolve(
        np.ones(n), np.ones(NEAR), "same"
    )
    heard = (loud > QUIET * around) & (loud > SILENT * pp.mean())
    rest = np.where(pq > 0, 1 - pq * pq / (pp * qq + 1e-20), 1.0)
    common = median_filter(rest, size=NEAR, mode="nearest")
    limit = np.minimum(common + np.minimum(ODD, ODD_TIMES * (common + 0.005)), ODD_EVER)
    level = 10 * np.log10((qq + 1e-12) / (pp + 1e-12))
    level -= np.median(level[heard]) if heard.any() else 0.0
    off = np.abs(level) > WINDOW_DB
    ending = np.arange(n) * step > len(x) - ENDING * rate
    off &= ~(ending & (level > 0) & (rest < 0.1))
    return np.flatnonzero(heard & (off | (rest > limit))) * step


def same(old: Path, new: Path) -> tuple[bool, dict]:
    """Та же ли это запись — от начала до конца, до слова и по тембру."""
    import numpy as np
    from scipy.signal import butter, sosfiltfilt, welch

    rate = 16000
    band = butter(4, [250, 4000], "band", fs=rate, output="sos")
    a = sosfiltfilt(band, _decode(old, rate))
    b = sosfiltfilt(band, _decode(new, rate))
    if min(len(a), len(b)) < 5 * rate:
        return False, {"why": "слишком коротко"}
    lag = _align(a, b, rate)
    if max(abs(lag), abs(len(a) - lag - len(b))) > LENGTH_SLACK * rate:
        return False, {"why": "другая длина", "lag": round(lag / rate, 3)}
    x, y = (a[lag:], b) if lag >= 0 else (a, b[-lag:])
    m = min(len(x), len(y))
    lost, extra = (a[: max(lag, 0)], x[m:]), (b[: max(-lag, 0)], y[m:])
    x, y = x[:m], y[:m]
    if m < 5 * rate:
        return False, {"why": "слишком коротко"}
    y = _shifted(y, _fraction(x, y))
    corr = float(np.dot(x, y) / np.sqrt(np.dot(x, x) * np.dot(y, y) + 1e-12))
    wrong = _odd(x, y, rate)
    facts: dict = {
        "corr": round(corr, 4),
        "lag": round(lag / rate, 3),
        "spots": [round((int(k) + max(lag, 0)) / rate, 1) for k in wrong[:10]],
        "wrong": len(wrong),
    }
    if not corr >= SAME_CORR:
        return False, {**facts, "why": "другая запись"}
    if len(wrong):
        return False, {**facts, "why": "местами звучит иначе"}
    size = int(WINDOW * rate)
    for rests, mean, why in (
        (lost, float(np.mean(x * x)), "короче: часть песни пропала"),
        (extra, float(np.mean(y * y)), "длиннее: есть что-то ещё"),
    ):
        for rest in rests:
            for start in range(0, len(rest) - size + 1, size):
                if float(np.mean(rest[start : start + size] ** 2)) > EXTRA * mean:
                    return False, {**facts, "why": why}
    # Тембр — по середине трека, в полном диапазоне.
    u, v = _decode(old, RATE), _decode(new, RATE)
    shift = lag * (RATE // rate)
    u, v = (u[shift:], v) if shift >= 0 else (u, v[-shift:])
    m = min(len(u), len(v))
    middle = slice(max(0, m // 2 - 45 * RATE), m // 2 + 45 * RATE)
    freqs, was = welch(u[:m][middle], RATE, nperseg=8192)
    _, now = welch(v[:m][middle], RATE, nperseg=8192)
    tone = np.array(
        [
            10
            * np.log10(
                (now[(freqs >= lo) & (freqs < hi)].sum() + 1e-16)
                / (was[(freqs >= lo) & (freqs < hi)].sum() + 1e-16)
            )
            for lo, hi in TONE_BANDS
        ]
    )
    tone -= np.median(tone[:4])
    facts["tone"] = [round(float(t), 1) for t in tone]
    if not float(np.abs(tone).max()) <= TONE_DB + 0.05:
        return False, {**facts, "why": "другой тембр"}
    return True, facts


# ---------------------------------------------------------------------------
# Таблица sound_checks
# ---------------------------------------------------------------------------
# state: ok — звук хороший; old — испорчен, но был в фонотеке до проверки (замену
# ищет только по просьбе, search_old); search — искать замену (next_at); none —
# лучше не нашлось (next_at — когда искать снова); own — файл не с YouTube,
# заменять нельзя; replaced — заменён; kept — человек откатил замену;
# swapping — замена начата: остановись служба посередине, check разберётся, какой
# звук на месте; failed — ни разу не измерился. unread_until — файл не прочёлся,
# до этого часа не трогать (прежнее решение при этом остаётся).


def _row(path: str) -> dict | None:
    rows = db.db_query("SELECT * FROM sound_checks WHERE path = ?", (path,))
    return dict(rows[0]) if rows else None


def _put(path: str, **fields) -> None:
    fields["updated_at"] = time.time()
    names = list(fields)
    db.db_exec(
        f"INSERT INTO sound_checks(path, {', '.join(names)})"
        f" VALUES (?{', ?' * len(names)})"
        f" ON CONFLICT(path) DO UPDATE SET {', '.join(f'{n} = excluded.{n}' for n in names)}",
        (path, *fields.values()),
    )


def _same_sound(one: dict, two: dict) -> bool:
    """Тот же звук: битрейт не сравнивается — в нём и обложка."""
    if not one or any(one.get(k) != two.get(k) for k in ("codec", "seconds")):
        return False
    return all(abs(one.get(k, 0.0) - two.get(k, 0.0)) < 0.15 for k in ("edge", "top", "side"))


# Просьба человека приходит из другого потока: посреди замера того же трека она
# затёрлась бы его итогом.
_DECIDING = threading.RLock()


def _undone(path: str) -> bool:
    rows = db.db_query(
        "SELECT state FROM repair_swaps WHERE path = ? AND undoes = 0 ORDER BY id DESC LIMIT 1",
        (path,),
    )
    return bool(rows and rows[0]["state"] == "undone")


def check(row: dict) -> dict:
    """Измерить трек фонотеки (строка индекса) и записать, что с ним."""
    with _DECIDING:
        return _check(row)


def _check(row: dict) -> dict:
    path = row["path"]
    before = _row(path)
    base = {"stamp": row["stamp"], "version": VERSION}
    try:
        found = measure(config.LIBRARY / path)
    except Exception as exc:  # noqa: BLE001 — один файл не должен глушить обход
        logger.info("Проверка звука: %s не измерен: %s", path, exc)
        # Решение по треку остаётся: сбой чтения его не отменяет.
        _put(
            path, state=before["state"] if before else "failed", error=str(exc)[-200:],
            unread_until=time.time() + 86400,
        )  # fmt: skip
        return _row(path) or {}
    from_youtube = bool(repair._video_id(row.get("source") or ""))
    bad = problems(found)
    # Без ссылки в файле — свой или скачан службой до 24.09.2026 (её не
    # писали) и пережат ею же: такой выдаёт стена Opus.
    twice = "double" in bad and found["wall"] >= WALL_DB
    if not from_youtube and "double" in bad and not twice:
        bad.remove("double")
    fields = {
        **base,
        "problems": json.dumps(bad),
        "numbers": json.dumps(found),
        "error": "",
        "next_at": 0.0,
        "unread_until": 0.0,
    }
    was = (before or {}).get("state") or "failed"
    old = json.loads((before or {}).get("numbers") or "{}")
    replaced = json.loads((before or {}).get("was_numbers") or "{}")
    if bad and _undone(path) and _same_sound(replaced, found):
        state = "kept"  # человек вернул прежнюю версию — она ему и нужна
    elif before and was == "swapping" and _same_sound(old, found):
        state = "replaced"
        with repair._LOCK:
            repair.finish_swap(path)  # прервалось до записи об откате — дописать
    elif (
        before
        and was not in ("failed", "swapping")
        and _same_sound(old, found)
        and (before["version"] == VERSION or was in ("kept", "replaced"))
    ):
        # Поправили теги: звук прежний, решение тоже.
        state, fields["next_at"] = was, before["next_at"]
    elif not bad:
        state = "ok"
    else:
        if not (from_youtube or twice) or not path.lower().endswith(".m4a"):
            state = "own"
        else:
            wanted = was == "swapping" or (row.get("added") or 0) >= _since()
            state = "search" if wanted else "old"
        fields.update(tried="[]", attempts=0)
    _put(path, **fields, state=state)
    if bad and state == "search":
        logger.info("Проверка звука: %s — %s", path, ", ".join(WORDS[b] for b in bad))
    return _row(path) or {}


def suggest(path: str, video_id: str) -> dict:
    """Проверить названный ролик первым (правила те же)."""
    with _DECIDING:
        return _suggest(path, video_id)


def _suggest(path: str, video_id: str) -> dict:
    lib = library.row_for(path)
    if lib is None:
        raise repair.Refused("Такого трека в фонотеке нет")
    row = _row(path)
    if row is None or row["stamp"] != lib["stamp"] or row["version"] != VERSION:
        row = check(lib)
    if row.get("state") not in ("old", "search", "none"):
        raise repair.Refused("Этому треку замена не ищется")
    # Названный человеком проверяется, даже если его уже пробовали.
    tried = [i for i in json.loads(row["tried"] or "[]") if i != video_id]
    _put(
        path, state="search", hint=video_id, next_at=0.0, attempts=0, tried=json.dumps(tried),
    )  # fmt: skip
    _wake.set()
    return {"path": path, "queued": True}


def search_old() -> dict:
    """Искать замену и тому, что было в фонотеке до проверки."""
    _since()
    # Ещё не измеренное — тоже: с этой минуты «старых» треков нет.
    db.db_exec("UPDATE settings SET value = '0' WHERE key = 'sound_checks_since'")
    found = db.db_exec("UPDATE sound_checks SET state = 'search' WHERE state = 'old'").rowcount
    _wake.set()
    return {"queued": max(found or 0, 0)}


def _since() -> float:
    """Когда проверка появилась: трек новее — новый."""
    rows = db.db_query("SELECT value FROM settings WHERE key = 'sound_checks_since'")
    if rows:
        return float(rows[0]["value"])
    now = time.time()
    db.db_exec(
        "INSERT OR IGNORE INTO settings(key, value) VALUES ('sound_checks_since', ?)", (str(now),)
    )
    return now


# ---------------------------------------------------------------------------
# Поиск и замена
# ---------------------------------------------------------------------------


def _candidates(row: dict, lib: dict, found: dict) -> list:
    from . import studio

    own = repair._video_id(lib.get("source") or "")
    first = []
    if row.get("hint"):
        first.append(studio.Found(row["hint"], "", (), None, "upload"))
    if found.get("codec") != "opus" and own:
        # Свой же ролик, но без второго сжатия.
        first.append(studio.Found(own, "", (), None, "upload"))
    listed = studio.candidates(
        (lib.get("artist") or "").replace(" • ", ", "), lib.get("title") or ""
    )
    if listed is None:
        if not first:
            raise Retry("YouTube Music не ответил")
        listed = []
    seconds = found.get("seconds") or 0.0
    tried = set(json.loads(row.get("tried") or "[]"))
    chosen, seen = [], set()
    for cand in [*first, *listed]:
        if cand.video_id in seen or cand.video_id in tried:
            continue
        if cand.video_id == own and cand not in first:
            continue
        if cand.duration and abs(cand.duration - seconds) > LENGTH_SLACK:
            continue
        seen.add(cand.video_id)
        chosen.append(cand)
    return chosen[:MAX_CANDIDATES]


def _busy(path: str) -> bool:
    """Трек разбирают в «Клипах»: там решает человек."""
    row = repair._row(path)
    return bool(row and row["status"] in repair.ACTIVE)


def improve(path: str) -> dict:
    """Найти ту же запись получше и поставить её на место. Возвращает строку."""
    from . import ingest

    row = _row(path)
    lib = library.row_for(path)
    if row is None:
        return {}
    if lib is None:  # файл пропал из виду — строку уберёт _unchecked, когда убедится
        _put(path, next_at=time.time() + 86400)
        return _row(path) or {}
    if _busy(path):
        _put(path, next_at=time.time() + 86400)
        return _row(path) or {}
    target = library.library_track(path)
    stamp = repair._stamp(target)
    found = json.loads(row["numbers"] or "{}")
    tried = json.loads(row["tried"] or "[]")
    notes = []
    unreached = False
    repair.DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="clean-", dir=repair.DIR))
    try:
        for cand in _candidates(row, lib, found):
            try:
                file = repair._download(cand, work)
            except runtime.ShutdownRequested:
                raise
            except Exception as exc:  # noqa: BLE001 — один кандидат — не весь поиск
                if ingest.classify_exception(exc) == "rate_limited":
                    repair.note_ban()
                    raise Banned("YouTube ограничил скачивания") from exc
                logger.info("Проверка звука: %s: %s не скачан: %s", path, cand.video_id, exc)
                unreached = unreached or ingest.classify_exception(exc) in ingest.RETRYABLE_ERRORS
                continue
            ok, facts = False, {"why": "не лучше"}
            try:
                new = measure(file)
                if better(found, new):
                    ok, facts = same(target, file)
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
                # Скачанное не читается — это про ролик, а не про весь поиск.
                facts = {"why": f"не проверен: {exc}"[:200]}
            logger.info(
                "Проверка звука: %s против %s — %s %s",
                path, cand.video_id, "та же запись" if ok else facts.get("why"), facts,
            )  # fmt: skip
            notes.append({"id": cand.video_id, "title": cand.title, **facts})
            if not ok:
                tried.append(cand.video_id)
                _put(path, tried=json.dumps(tried))
                file.unlink(missing_ok=True)
                continue
            with repair._LOCK:
                if _busy(path):
                    _put(path, next_at=time.time() + 86400)
                    return _row(path) or {}
                done = {
                    "numbers": json.dumps(new), "was": json.dumps(problems(found)),
                    "was_numbers": json.dumps(found), "problems": json.dumps(problems(new)),
                    "tried": json.dumps([*tried, cand.video_id]), "replaced_at": time.time(),
                    "notes": json.dumps(notes, ensure_ascii=False), "attempts": 0,
                }  # fmt: skip
                # Намерение — до обмена, с пустым stamp: прервись служба здесь,
                # check измерит файл и поймёт, чей на месте звук.
                _put(path, state="swapping", stamp="", **done)
                try:
                    repair._swap_in_place(path, file, cand.url, stamp)
                except BaseException:
                    # Файл уже новый (сбой был после обмена) — «swapping» остаётся.
                    if repair._stamp(target) == stamp:
                        _put(path, **{k: row[k] for k in (*done, "state", "stamp")})
                        _put(path, tried=json.dumps(tried))
                    raise
                fresh = library.row_for(path) or {}
                _put(
                    path, state="replaced", stamp=fresh.get("stamp") or "", version=VERSION,
                    hint="", next_at=0.0,
                )  # fmt: skip
            logger.info("Проверка звука: %s заменён той же записью (%s)", path, cand.video_id)
            return _row(path) or {}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if unreached:
        raise Retry("часть версий не скачалась")
    _put(path, notes=json.dumps(notes, ensure_ascii=False))
    _nothing(path, row["hint"])
    return _row(path) or {}


def _nothing(path: str, hint: str) -> None:
    """Лучше не нашлось. Пока искали, могли назвать другой ролик — он ждёт."""
    db.db_exec(
        "UPDATE sound_checks SET state = 'none', hint = '', attempts = 0, next_at = ?"
        " WHERE path = ? AND hint = ?",
        (time.time() + RETRY_DAYS * 86400, path, hint),
    )


def _later(path: str, why: str, counted: bool = True) -> None:
    """Не вышло: снова через час, шесть, сутки — и тогда уже через месяц."""
    row = _row(path)
    if row is None or row["state"] == "swapping":
        return  # чей звук на месте, решит check
    attempts = row["attempts"] + counted
    _put(path, state="search", error=why[-200:], attempts=attempts)
    if attempts > len(AGAIN):
        _nothing(path, row["hint"])
    else:
        _put(path, next_at=time.time() + AGAIN[max(attempts - 1, 0)])


# ---------------------------------------------------------------------------
# Фон
# ---------------------------------------------------------------------------

_wake = threading.Event()


def _unchecked(index: list[dict]) -> dict | None:
    """Следующий неизмеренный трек: сначала добавленные недавно."""
    known = {
        r["path"]: r
        for r in db.db_query("SELECT path, stamp, version, state, unread_until FROM sound_checks")
    }
    waiting = []
    for row in index:
        seen = known.pop(row["path"], None)
        if seen and (
            seen["unread_until"] > time.time()
            or (
                seen["stamp"] == row["stamp"]
                and seen["version"] == VERSION
                and seen["state"] != "failed"
            )
        ):
            continue
        waiting.append(row)
    for path in known:
        # Решения человека и замены не забываем и без файла: вернут из корзины.
        # В индексе нет, а файл лежит — он не прочёлся сейчас.
        seen = known[path]
        if seen["state"] not in ("kept", "replaced") and not (config.LIBRARY / path).exists():
            db.db_exec("DELETE FROM sound_checks WHERE path = ?", (path,))
    return max(waiting, key=lambda r: r.get("added") or r.get("mtime") or 0, default=None)


def _due() -> dict | None:
    rows = db.db_query(
        "SELECT path, hint FROM sound_checks WHERE state IN ('search', 'none')"
        " AND next_at <= ? AND unread_until <= ? ORDER BY hint = '', updated_at LIMIT 1",
        (time.time(), time.time()),
    )
    return dict(rows[0]) if rows else None


def step() -> bool:
    """Один шаг: измерить трек или поискать замену. False — делать нечего."""
    if runtime.PROCESSING_URLS or not runtime.TASK_QUEUE.empty():
        return False  # добавляют треки — процессор им
    index = library.library_index()
    if not index:
        return False  # фонотека не подключена или не читается
    row = _unchecked(index)
    asked = None if repair._users_turn() else _due()
    # Названный человеком ролик — раньше замеров: первый обход идёт часами.
    if row is not None and not (asked and asked["hint"]):
        check(row)
        runtime.shutdown_event.wait(REST)
        return True
    if asked is None:
        return False
    path = asked["path"]
    try:
        improve(path)
    except runtime.ShutdownRequested:
        raise
    except Retry as exc:
        _later(path, str(exc), counted=not isinstance(exc, Banned))
    except Exception as exc:  # noqa: BLE001 — один трек не должен глушить остальные
        logger.warning("Проверка звука: замена %s не вышла: %s", path, exc)
        _later(path, str(exc))
    return True


def _loop() -> None:
    _since()
    with contextlib.suppress(OSError, AttributeError):
        # Только этот поток: рядом та же служба отдаёт музыку.
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
    if runtime.shutdown_event.wait(FIRST_WAIT):
        return
    while not runtime.shutdown_event.is_set():
        try:
            if not step():
                _wake.wait(EVERY)
                _wake.clear()
        except runtime.ShutdownRequested:
            return
        except Exception:  # noqa: BLE001 — поток не должен умирать
            logger.exception("Проверка звука: обход упал")
            runtime.shutdown_event.wait(EVERY)


def start() -> threading.Thread | None:
    from . import censor

    if runtime.under_test():
        return None
    if not censor.available():
        logger.warning("Проверка звука выключена: нет numpy/scipy")
        return None
    thread = threading.Thread(target=_loop, name="soundcheck", daemon=True)
    thread.start()
    return thread


def listing() -> dict:
    """Для «Настроек»: что плохо и что заменено само."""
    undoable = set(repair.undoable())
    bad, fixed = [], []
    checked = 0
    for row in db.db_query("SELECT * FROM sound_checks ORDER BY path"):
        lib = library.row_for(row["path"])
        if lib is None or row["version"] != VERSION or row["state"] in ("failed", "swapping"):
            continue
        checked += 1
        item = {
            "path": row["path"],
            "title": lib.get("title") or Path(row["path"]).stem,
            "artist": lib.get("artist") or "",
            "state": row["state"],
        }
        if row["state"] == "replaced" and row["path"] in undoable:
            was = json.loads(row["was"] or "[]")
            fixed.append({**item, "was": [WORDS[w] for w in was], "at": row["replaced_at"]})
        marks = json.loads(row["problems"] or "[]")
        if marks:
            bad.append(
                {**item, "problems": [WORDS[w] for w in marks], "next_at": row["next_at"] or 0}
            )
    fixed.sort(key=lambda i: -(i["at"] or 0))
    return {"checked": checked, "total": len(library.library_index()), "bad": bad, "fixed": fixed}
