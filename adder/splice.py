"""Вернуть в запись только пропавшее слово (24–25.12.2026).

Чистая версия песни часто хуже звуком: перезалив, SoundCloud со срезанным
верхом, та же запись, ускоренная на пару процентов, чтобы её не узнали. Менять
файл целиком на такую — менять запиканное слово на глухую песню. Поэтому из неё
берётся только само слово, остальная запись остаётся прежней.

Здесь — работа со звуком, без сети, базы и фонотеки:

* ``speed``  — та же ли это запись, пущенная с другой скоростью, и с какой;
* ``retime`` — вернуть ей скорость нашего файла;
* ``gaps``   — где в нашем файле голос пропадает против чистой записи;
* ``insert`` — вставить эти места;
* ``check``  — вышло ли: длина прежняя, вне вставок звук тот же, стыки без
  щелчков, провалов на этих местах больше нет;
* ``rescue`` — всё это подряд. Служба зовёт его отдельным процессом
  (``python -m adder.splice``, задание — JSON на входе): счёт на минуту и сотни
  мегабайт не должны мешать музыке.

Свойства (tests/test_splice.py): длина файла не меняется; вне вставок звук
прежний; не вышло — исключение или ``(False, почему)``, а не испорченный файл.
numpy/scipy — ленивые импорты, как в censor.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

RATE = 48000
BITRATE = "192k"  # Opus: выше исходного, второе сжатие не слышно

# Узнавание скорости: спектр 8 кГц, кадр 20 мс.
SPEC_RATE = 8000
SPEC_FFT = 1024
SPEC_HOP = 160
FRAME = SPEC_HOP / SPEC_RATE
ANCHOR_SECONDS = 4.0
ANCHORS = 14
SLOWEST, FASTEST = 0.93, 1.07  # дальше — уже «slowed» и «sped up», другая версия
SAME_PLACE = 0.55  # сходство спектра, с которого место считается тем же
FIT_SLACK = 0.05  # с: насколько место может отойти от общей прямой
ENOUGH = 0.6  # доля мест, которые обязаны лечь на прямую

# Провалы голоса.
VOICE = (300, 3400)
GAP_RATE = 16000
GAP_STEP = 0.125
GAP_WINDOW = 0.25
GAP_DB = 5.0
GAP_LONGEST = 3.0
GAP_JOIN = 0.3

PAD = 0.08  # с: запас вокруг провала
FADE_SAME = 0.02  # переход, когда вокруг стыка звук совпадает
FADE_OTHER = 0.035
LOCAL = 0.06  # с: насколько уточнять сдвиг у самого места
MAX_INSERTED = 0.25  # доля песни: больше — это уже другая запись, а не слово
MANY_GAPS = 10  # столько провалов не у известных слов — другое сведение

# Насколько вставка попала туда, где слова нет: неизвестно; в строку, где его
# могли заглушить; туда же, куда указала другая версия (repair._return_the_word);
# на само слово.
SOMEWHERE, IN_LINE, CONFIRMED, AT_WORD = 1, 2, 3, 4


class Failed(Exception):
    """Вставить не вышло; текст — для человека."""


def _env() -> dict[str, str]:
    if __name__ == "__main__":
        # Среду уже отфильтровала служба (clean_search._splice), а runtime без
        # ключа, которого здесь нет, не загрузится.
        return dict(os.environ)
    from . import runtime

    return runtime.child_env()


@dataclass(frozen=True)
class Speed:
    """Время в чистой записи = ``slope`` × время файла + ``offset``; ``pitch``
    — во сколько раз ниже (меньше 1) или выше её тон."""

    slope: float
    offset: float
    pitch: float
    share: float  # доля мест, лёгших на прямую

    @property
    def changed(self) -> bool:
        # У одинаковых записей замер расходится до 0,00002 (55 пар, 25.12), а
        # 0,0004 к двухсотой секунде уводят слово на 80 мс — дальше LOCAL.
        return abs(self.slope - 1) > 0.0001 or abs(self.pitch - 1) > 0.003


def decode(path: Path, rate: int, channels: int = 1, at: float = 0.0, seconds: float = 0.0):
    """Звук файла float32: (n,) или (n, channels)."""
    import numpy as np

    command = ["nice", "-n", "10", "ffmpeg", "-nostdin", "-v", "error"]
    if at > 0:
        command += ["-ss", f"{at:.4f}"]
    if seconds > 0:
        command += ["-t", f"{seconds:.4f}"]
    command += ["-i", str(path), "-map", "0:a:0", "-ac", str(channels), "-ar", str(rate),
                "-f", "f32le", "-"]  # fmt: skip
    done = subprocess.run(
        command, capture_output=True, timeout=600, stdin=subprocess.DEVNULL,
        env=_env(),
    )  # fmt: skip
    if done.returncode != 0:
        raise Failed("Файл не читается")
    x = np.frombuffer(done.stdout, np.float32)
    return x if channels == 1 else x[: len(x) // channels * channels].reshape(-1, channels)


# ---------------------------------------------------------------------------
# Скорость
# ---------------------------------------------------------------------------


def _spectrum(x: np.ndarray) -> np.ndarray:
    """Логарифм спектра по кадрам, 60–3900 Гц."""
    import numpy as np

    frames = max((len(x) - SPEC_FFT) // SPEC_HOP + 1, 0)
    window = np.hanning(SPEC_FFT).astype(np.float32)
    out = np.empty((frames, 492), np.float32)
    for start in range(0, frames, 512):
        rows = np.arange(start, min(start + 512, frames))
        pieces = x[rows[:, None] * SPEC_HOP + np.arange(SPEC_FFT)] * window
        out[rows] = np.log(np.abs(np.fft.rfft(pieces))[:, 8:500] + 1e-3)
    return out


def _bands(spectrum: np.ndarray, pitch: float) -> np.ndarray:
    """Спектр полосами по 4 отсчёта, со сдвинутым тоном, без постоянной части."""
    import numpy as np

    if pitch != 1.0:
        # Частота f файла лежит в этой записи на f × pitch.
        want = (np.arange(8, 500) * pitch - 8).clip(0, 490.999)
        low = want.astype(int)
        part = (want - low).astype(np.float32)
        spectrum = spectrum[:, low] * (1 - part) + spectrum[:, low + 1] * part
    out = spectrum[:, :368].reshape(len(spectrum), 92, 4).mean(2)
    return out - out.mean(0)


def _places(a: np.ndarray, b: np.ndarray, ratio: float) -> list[tuple[float, float, float]]:
    """(время в a, время в b, сходство) для нескольких кусков a."""
    import numpy as np

    size = int(ANCHOR_SECONDS / FRAME)
    reach = int(15 / FRAME)
    found = []
    squares = np.concatenate([[0.0], np.cumsum((b * b).sum(1))])
    for start in np.linspace(len(a) * 0.05, len(a) * 0.95 - size, ANCHORS).astype(int):
        x = a[start : start + size]
        middle = int(start * ratio)
        lo, hi = max(0, middle - reach), min(len(b), middle + reach + size)
        if start < 0 or hi - lo <= size:
            continue
        y = b[lo:hi]
        n = 1 << int(np.ceil(np.log2(len(y) + size)))
        dots = np.fft.irfft(
            (np.fft.rfft(y, n, axis=0) * np.conj(np.fft.rfft(x, n, axis=0))).sum(1), n
        )[: len(y) - size + 1]
        energy = squares[lo + size : hi + 1] - squares[lo : hi - size + 1]
        scores = dots / np.sqrt(energy * float((x * x).sum()) + 1e-6)
        best = int(np.argmax(scores))
        shift = 0.0
        if 0 < best < len(scores) - 1:  # вершина параболы: точнее кадра
            left, top, right = scores[best - 1 : best + 2]
            bend = left - 2 * top + right
            shift = float(0.5 * (left - right) / bend) if bend < 0 else 0.0
        # Время — середины куска: у растянутой записи середины и совпадают.
        half = size / 2
        found.append(
            ((start + half) * FRAME, (lo + best + shift + half) * FRAME, float(scores[best]))
        )
    return found


def _line(places: list[tuple[float, float, float]]) -> tuple[float, float, float] | None:
    """(наклон, сдвиг, доля лёгших) прямой через большинство мест."""
    import numpy as np

    good = [p for p in places if p[2] >= SAME_PLACE]
    if len(good) < 4:
        return None
    t = np.array([p[0] for p in good])
    s = np.array([p[1] for p in good])
    best: tuple[int, float, float] | None = None
    for i in range(len(good)):
        for j in range(i + 1, len(good)):
            if t[j] - t[i] < 20:
                continue
            slope = (s[j] - s[i]) / (t[j] - t[i])
            if not SLOWEST <= slope <= FASTEST:
                continue
            offset = s[i] - slope * t[i]
            count = int((np.abs(s - slope * t - offset) <= FIT_SLACK).sum())
            if best is None or count > best[0]:
                best = (count, slope, offset)
    if best is None or best[0] < 4:
        return None
    near = np.abs(s - best[1] * t - best[2]) <= FIT_SLACK
    slope, offset = np.polyfit(t[near], s[near], 1)
    return float(slope), float(offset), float(near.sum()) / len(places)


def speed(file: Path, clean: Path) -> Speed | None:
    """Та же запись с другой (или той же) скоростью; None — не та же."""
    a = decode(file, SPEC_RATE)
    b = decode(clean, SPEC_RATE)
    if min(len(a), len(b)) < 40 * SPEC_RATE:
        return None
    ratio = len(b) / len(a)
    if not SLOWEST - 0.03 <= ratio <= FASTEST + 0.03:
        return None
    raw_a, raw_b = _spectrum(a), _spectrum(b)
    left = _bands(raw_a, 1.0)
    # Ускорили плёнкой — тон ушёл вместе со скоростью: его и подбираем.
    # Темп без тона — первый же вариант, 1.0.
    best: Speed | None = None
    tried: dict[float, float] = {}

    def attempt(pitch: float) -> None:
        nonlocal best
        if pitch in tried:
            return
        places = _places(left, _bands(raw_b, pitch), ratio)
        tried[pitch] = sum(p[2] for p in places) / max(len(places), 1)
        line = _line(places)
        if line is None or line[2] < ENOUGH:
            return
        if best is None or tried[pitch] > tried[best.pitch]:
            best = Speed(line[0], line[1], pitch, line[2])

    attempt(1.0)
    if best is not None:
        if best.changed:
            attempt(round(1 / best.slope, 4))  # плёнка: тон ушёл вместе со скоростью
        return best
    # У записи быстрее файла (slope < 1) тон выше: pitch ≈ 1 / slope.
    guess = round(1 / min(max(ratio, SLOWEST), FASTEST), 2)
    for step in (0.0, 0.01, -0.01, 0.02, -0.02, 0.03, -0.03):
        attempt(round(guess + step, 3))
    if best is not None and best.pitch != 1.0:
        attempt(round(1 / best.slope, 4))
    return best


def retime(clean: Path, found: Speed, target: Path) -> Path:
    """Чистая запись со скоростью и тоном нашего файла — в ``target`` (.flac)."""
    tape = 1 / found.slope
    if found.pitch != 1.0 and abs(found.pitch - tape) < 0.004:
        # Крутили как плёнку — так же и назад: без обработки, только частота.
        graph = f"aresample={RATE},asetrate={RATE * found.slope:.3f},aresample={RATE}"
    else:
        graph = f"aresample={RATE},rubberband=tempo={found.slope:.6f}:pitch={1 / found.pitch:.6f}"
    done = subprocess.run(
        ["nice", "-n", "10", "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(clean),
         "-map", "0:a:0", "-af", graph, "-ac", "2", "-sample_fmt", "s16", str(target)],
        capture_output=True, timeout=600, env=_env(),
    )  # fmt: skip
    if done.returncode != 0 or not target.is_file():
        raise Failed("Не вышло вернуть чистой записи нужную скорость")
    return target


# ---------------------------------------------------------------------------
# Провалы голоса
# ---------------------------------------------------------------------------


def _levels(x: np.ndarray) -> np.ndarray:
    """Громкость голоса, дБ: окно GAP_WINDOW через каждые GAP_STEP."""
    import numpy as np
    from scipy.signal import butter, sosfiltfilt

    band = butter(4, VOICE, btype="band", fs=GAP_RATE, output="sos")
    power = np.concatenate([[0.0], np.cumsum(sosfiltfilt(band, x) ** 2)])
    size, step = int(GAP_WINDOW * GAP_RATE), int(GAP_STEP * GAP_RATE)
    if len(x) < size:
        return np.zeros(0)
    return 10 * np.log10((power[size::step] - power[:-size:step]) / size + 1e-10)


def gaps(file: Path, clean: Path, lag: float) -> list[tuple[float, float]]:
    """Где голос в файле тише, чем в чистой записи: [(от, до)] временем файла.

    Время ``t`` файла — это ``t - lag`` чистой (как в ``censor.compare``)."""
    import numpy as np

    a = decode(file, GAP_RATE)
    b = decode(clean, GAP_RATE)
    shift = int(round(lag * GAP_RATE))
    x, y = (a[shift:], b) if shift >= 0 else (a, b[-shift:])
    n = min(len(x), len(y))
    if n < 5 * GAP_RATE:
        return []
    mine, theirs = _levels(x[:n]), _levels(y[:n])
    n = min(len(mine), len(theirs))
    mine, theirs = mine[:n], theirs[:n]
    heard = theirs > np.percentile(theirs, 95) - 25  # тихое место чистой — не слово
    if heard.sum() < 20:
        return []
    more = theirs - mine - np.median((theirs - mine)[heard])
    begin = max(shift, 0) / GAP_RATE
    found: list[list[float]] = []
    for k in np.flatnonzero(heard & (more >= GAP_DB)):
        at = begin + float(k) * GAP_STEP
        if found and at - found[-1][1] <= GAP_JOIN:
            found[-1][1] = at + GAP_WINDOW
        else:
            found.append([at, at + GAP_WINDOW])
    end = begin + n * GAP_STEP
    return [
        (round(s, 2), round(e, 2))
        for s, e in found
        if e - s <= GAP_LONGEST and s > begin + 0.5 and e < end - 0.5
    ]


# ---------------------------------------------------------------------------
# Вставка
# ---------------------------------------------------------------------------


def _rms(x: np.ndarray) -> float:
    import numpy as np

    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) + 1e-9


def _split(x: np.ndarray) -> list[np.ndarray]:
    """Бас, голос и верх; вместе — ровно исходный звук."""
    from scipy.signal import butter, sosfiltfilt

    low = sosfiltfilt(butter(2, VOICE[0], fs=RATE, output="sos"), x, axis=0)
    high = sosfiltfilt(butter(2, VOICE[1], btype="high", fs=RATE, output="sos"), x, axis=0)
    return [low, x - low - high, high]


def _matched(a: np.ndarray, b: np.ndarray, i: int, k: int, shift: int, fade: int) -> np.ndarray:
    """Кусок ``b`` на место ``[i - fade, k + fade)`` с громкостью соседней
    музыки. Полосы — врозь: у версий разное сведение, и с одной общей
    громкостью (её задаёт бас) слово выходило на 6 дБ тише голоса вокруг."""
    import numpy as np

    lo, hi = max(0, i - RATE, shift), min(len(a), k + RATE, len(b) + shift)
    around = np.ones(hi - lo, bool)
    around[i - lo : k - lo] = False
    piece = np.zeros((k - i + 2 * fade, a.shape[1]), np.float32)
    for ours, theirs in zip(_split(a[lo:hi]), _split(b[lo - shift : hi - shift]), strict=True):
        gain = min(max(_rms(ours[around]) / _rms(theirs[around]), 0.4), 2.5)
        piece += (theirs[i - fade - lo : k + fade - lo] * gain).astype(np.float32)
    return piece


def _local(a: np.ndarray, b: np.ndarray, at: int, end: int, shift: int) -> tuple[float, int]:
    """Точный сдвиг у самого места: по 1,5 с музыки до и после него.
    (сходство, сдвиг в отсчётах)"""
    import numpy as np

    width, best = int(LOCAL * RATE), (0.0, shift)
    for lo, hi in ((at - int(1.6 * RATE), at - int(0.1 * RATE)),
                   (end + int(0.1 * RATE), end + int(1.6 * RATE))):  # fmt: skip
        left, right = lo - shift - width, hi - shift + width
        if lo < 0 or hi > len(a) or left < 0 or right > len(b):
            continue
        x, y = a[lo:hi].mean(1), b[left:right].mean(1)
        n = 1 << int(np.ceil(np.log2(len(x) + len(y))))
        dots = np.fft.irfft(np.fft.rfft(y, n) * np.conj(np.fft.rfft(x, n)), n)[: 2 * width + 1]
        k = int(dots.argmax())
        piece = y[k : k + len(x)]
        score = float(dots[k]) / (float(np.linalg.norm(x) * np.linalg.norm(piece)) + 1e-9)
        if score > best[0]:
            best = (score, shift - (k - width))
    return best if best[0] >= 0.5 else (best[0], shift)


def spread(places: list[tuple[float, float]], length: float) -> list[tuple[float, float]]:
    """Места с запасом PAD; соседние — вместе; у самых краёв песни — нет."""
    out: list[list[float]] = []
    for start, end in sorted(places):
        start, end = start - PAD, end + PAD
        if start < 0.3 or end > length - 0.3:
            continue
        if out and start - out[-1][1] < 0.2:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(s, e) for s, e in out]


def insert(
    file: Path, clean: Path, lag: float, places: list[tuple[float, float]], target: Path
) -> list[tuple[float, float]]:
    """Копия файла, где на ``places`` звучит чистая запись. Возвращает
    вставленное; нечего вставить — Failed."""
    import numpy as np

    a = decode(file, RATE, 2)
    b = decode(clean, RATE, 2)
    length = len(a) / RATE
    wanted = spread(places, length)
    if not wanted:
        raise Failed("Вставлять нечего")
    if sum(e - s for s, e in wanted) > MAX_INSERTED * length:
        raise Failed("Отличий слишком много — это другая запись, а не одно слово")
    # Одна из версий бывает тише целиком (на 14 дБ — «Порнозвезда»): сначала
    # общая громкость, местная потом только уточняет.
    b = b * np.float32(_rms(a) / _rms(b))
    y = a.copy()
    done = []
    for start, end in wanted:
        i, k = int(start * RATE), int(end * RATE)
        score, shift = _local(a, b, i, k, int(round(lag * RATE)))
        fade = int((FADE_SAME if score > 0.9 else FADE_OTHER) * RATE)
        i0, k0 = i - fade, k + fade
        if i0 < 0 or k0 > len(a) or i0 - shift < 0 or k0 - shift > len(b):
            continue
        piece = _matched(a, b, i, k, shift, fade)
        ramp = np.linspace(0, 1, 2 * fade, dtype=np.float32)[:, None]
        # Звук вокруг совпал — складываются амплитуды; нет — мощности.
        up, down = (
            (ramp, 1 - ramp)
            if score > 0.9
            else (np.sin(ramp * np.pi / 2), np.cos(ramp * np.pi / 2))
        )
        mixed = piece.copy()
        mixed[: 2 * fade] = piece[: 2 * fade] * up + a[i0 : i0 + 2 * fade] * down
        mixed[-2 * fade :] = piece[-2 * fade :] * down + a[k0 - 2 * fade : k0] * up
        y[i0:k0] = mixed
        done.append((round(start, 2), round(end, 2)))
    if not done:
        raise Failed("Вставлять нечего")
    limit = max(1.0, float(np.abs(a).max()))
    np.clip(y, -limit, limit, out=y)
    encoded = subprocess.run(
        ["nice", "-n", "10", "ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(RATE),
         "-ac", "2", "-i", "-", "-c:a", "libopus", "-b:a", BITRATE, "-f", "mp4",
         "-movflags", "+faststart", str(target)],
        # Байтами: Python 3.12 у двумерного массива посылает лишь первую восьмую.
        input=y.data.cast("B"), capture_output=True, timeout=600, env=_env(),
    )  # fmt: skip
    if encoded.returncode != 0 or not target.is_file():
        raise Failed("Файл со вставкой не записался")
    return done


def check(
    file: Path, clean: Path, lag: float, made: Path, places: list[tuple[float, float]]
) -> tuple[bool, str]:
    """Вышло ли: ``made`` — это ``file`` со вставками ``places`` из ``clean``."""
    import numpy as np

    a, y = decode(file, RATE), decode(made, RATE)
    if abs(len(a) - len(y)) > 0.03 * RATE:
        return False, "изменилась длина"
    n = min(len(a), len(y))
    a, y = a[:n], y[:n]
    inside = np.zeros(n, bool)
    for start, end in places:
        inside[max(0, int((start - 0.1) * RATE)) : int((end + 0.1) * RATE)] = True
    if _rms((y - a)[~inside]) > 0.15 * _rms(a[~inside]):
        return False, "звук изменился и вне вставок"
    # Щелчок — скачок, какого рядом в самой песне нет.
    was, now = np.abs(np.diff(a, 2)), np.abs(np.diff(y, 2))
    usual = float(np.percentile(was[::7], 99.99))
    for seam in (t for place in places for t in place):
        k = int(seam * RATE)
        near = float(was[max(0, k - RATE) : k + RATE].max(initial=0.0))
        if float(now[max(0, k - 2400) : k + 2400].max(initial=0.0)) > 2.0 * max(near, usual):
            return False, f"щелчок на стыке {seam:.1f} с"
    left = [g for g in gaps(made, clean, lag) if any(g[0] < e and g[1] > s for s, e in places)]
    if left:
        return False, f"голос всё ещё пропадает на {left[0][0]:.1f} с"
    return True, ""


# ---------------------------------------------------------------------------
# Всё вместе
# ---------------------------------------------------------------------------


def _touch(gap: tuple[float, float], windows: list[tuple[float, float]]) -> bool:
    return any(gap[0] < end and gap[1] > start for start, end in windows)


def rescue(
    file: Path,
    clean: Path,
    out: Path,
    words: list[tuple[float, float]],
    lines: list[tuple[float, float]],
) -> dict:
    """``out`` — копия файла, где пропавшие слова звучат из ``clean``.

    ``words`` — места, где слово не услышала модель слуха или сравнение.
    ``lines`` — строки текста, где слово могли заглушить. Модель ошибается
    местом (у пяти песен из двенадцати, 25.12), а провал голоса против другой
    версии — это измерение: не попал он на ``words`` — берётся попавший на
    ``lines``, нет и таких — все, и тогда решает ухо. ``grade`` в ответе —
    какой из трёх случаев вышел."""
    found = speed(file, clean)
    if found is None:
        raise Failed("Это другая запись")
    lag = -found.offset / found.slope
    donor = clean
    try:
        if found.changed:
            donor = retime(clean, found, out.with_suffix(".flac"))
        places = gaps(file, donor, lag)
        near = [*words, *lines]
        chosen = [g for g in places if _touch(g, near)]
        if any(_touch(g, words) for g in places):
            grade = AT_WORD
        elif chosen:
            grade = IN_LINE
        else:
            grade, chosen = SOMEWHERE, places
            if not places or len(places) > MANY_GAPS:
                raise Failed("Слова не слышно и в этой версии")
        made = insert(file, donor, lag, chosen, out)
        ok, why = check(file, donor, lag, out, made)
        if not ok:
            raise Failed(f"Вставка не удалась: {why}")
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        if donor is not clean:
            donor.unlink(missing_ok=True)
    return {"places": made, "slope": round(found.slope, 5), "grade": grade}


def main() -> None:
    job = json.load(sys.stdin)
    try:
        answer = rescue(
            Path(job["file"]), Path(job["clean"]), Path(job["out"]), job["words"], job["lines"]
        )
    except Failed as exc:
        answer = {"why": str(exc)}
    print(json.dumps(answer, ensure_ascii=False))


if __name__ == "__main__":
    main()
