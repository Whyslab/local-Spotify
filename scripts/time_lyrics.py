#!/usr/bin/env python3
"""Время строк для текстов без него (п. 28 ревью 20.12.2026); логика — adder/lyrics_timing.py.

    .venv/bin/python scripts/time_lyrics.py --budget 30    # ночью, из music-analysis
    .venv/bin/python scripts/time_lyrics.py --budget 0     # всё, что накопилось

Та же модель и тот же замок, что у проверки на слух (scripts/ear_check.py):
вместе они в память не помещаются. 1–3 минуты на трек (ThinkPad, 2 ядра).
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

import ear_check  # noqa: E402

from adder import config, lyrics_timing  # noqa: E402

logger = logging.getLogger("time_lyrics")

# Столько сбоев подряд — сломано прослушивание (ffmpeg, модель, диск), а не треки.
BROKEN = 3


def listen(model: Any, file: str, language: str) -> lyrics_timing.Heard:
    segments, _info = model.transcribe(
        ear_check.decode(file),
        language=language,
        word_timestamps=True,
        condition_on_previous_text=False,
        beam_size=1,
        temperature=0.0,
    )
    return [(w.word, float(w.start), float(w.end)) for s in segments for w in s.words or []]


def run(budget_minutes: float, model: Any) -> tuple[int, int, int]:
    """(проверено, со временем, осталось)."""
    until = time.monotonic() + budget_minutes * 60 if budget_minutes else float("inf")
    jobs = lyrics_timing.due()
    done = timed = row = 0
    failed: list[dict] = []
    for job in jobs:
        if time.monotonic() >= until:
            break
        # Сначала отметка: убитый по памяти процесс ничего не запишет, и тот же
        # трек вставал бы первым каждую ночь.
        if not lyrics_timing.begin(job):
            continue
        # Длиннее decode() обрезает — у конца времени не было бы.
        heard: lyrics_timing.Heard = []
        if job["duration"] <= ear_check.MAX_SECONDS:
            try:
                heard = listen(model, str(config.LIBRARY / job["path"]), job["language"])
            except Exception as exc:  # noqa: BLE001 — один битый файл не останавливает ночь
                logger.warning("%s: %s", job["path"], exc)
                failed.append(job)
                row += 1
                if row >= BROKEN:
                    lyrics_timing.forgive(failed[-row:])
                    logger.warning("%s сбоя подряд — дело не в треках, хватит на сегодня", BROKEN)
                    break
                continue
            row = 0
        result = lyrics_timing.apply(job, heard)
        done += 1
        if result:
            timed += result["ok"]
            print(
                f"{'время есть' if result['ok'] else 'мало слышно'}  строк {result['lines']:.0%},"
                f" слов {result['words']:.0%}  {job['path']}",
                flush=True,
            )
    if not done:
        # Не вышло ни с одним: новых за ночь бывает и один-два, до BROKEN не дойти.
        lyrics_timing.forgive(failed)
    return done, timed, len(jobs) - done


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--budget", type=float, default=30, help="минут; 0 — без предела")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    if not lyrics_timing.due():
        print("Текстов без времени не осталось")
        return 0
    if not ear_check.model_ready():
        return 0  # model_ready уже сказала, чего нет
    with open(ear_check.LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("Модель занята проверкой на слух — в другой раз")
            return 0
        done, timed, left = run(args.budget, ear_check.Ear(threads=2).model)
    print(f"Послушано {done}, со временем {timed}, осталось {left}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
