#!/usr/bin/env python3
"""Ночная проверка «слышно ли слово» (пункт 2 ревью 20.12.2026); логика — adder/ear.py.

    .venv/bin/python scripts/ear_check.py --fetch          # один раз: скачать модель
    .venv/bin/python scripts/ear_check.py --budget 30      # ночью, из music-analysis
    .venv/bin/python scripts/ear_check.py --asked          # то, что просила служба

Модель — faster-whisper small int8 (scripts/requirements-ear.txt), лежит в
adder/models/whisper. Ночная служба модель не качает: у неё дом только для
чтения, а скачанное без присмотра не проверить. На ThinkPad (2 ядра):
≈20 с на трек, пик памяти 1,2 ГБ при пределе службы 1,5 ГБ (замер 21.12).

Две проверки сразу не идут: вторая видит замок и выходит — её треки
проверит следующий запуск (модель на две копии в память не помещается).

Утром — уведомление через sys-notify, если ночью нашлось «похоже,
заглушено» (п. 27); ничего не нашлось — молчит.
"""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adder import ear, runtime  # noqa: E402
from adder import notify as notifications  # noqa: E402

MODELS = runtime.PROJECT / "models" / "whisper"
LOCK = runtime.PROJECT / "ear-check.lock"
RATE = 16000
MAX_TOKENS = 215  # длиннее — модель режет окно, вероятности бессмысленны
# Дальше не слушаем: часовой микс с текстом съел бы память службы (рецензия 21.12).
MAX_SECONDS = 900


def decode(file: str) -> Any:
    """Звук массивом через ffmpeg: decode_audio faster-whisper 1.2.1 ломается с новым PyAV."""
    import numpy as np

    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-t",
            str(MAX_SECONDS),
            "-i",
            file,
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "f32le",
            "-",
        ],  # fmt: skip
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=300,
    ).stdout
    return np.frombuffer(raw, np.float32)


class Ear:
    """faster-whisper: принудительное выравнивание текста и свободное распознавание."""

    def __init__(self, threads: int, fetch: bool = False) -> None:
        import numpy as np
        from faster_whisper import WhisperModel
        from faster_whisper.audio import pad_or_trim
        from faster_whisper.tokenizer import Tokenizer

        self.np = np
        self.pad = pad_or_trim
        self.model = WhisperModel(
            "small",
            device="cpu",
            compute_type="int8",
            cpu_threads=threads,
            download_root=str(MODELS),
            local_files_only=not fetch,
        )
        self.tok = Tokenizer(self.model.hf_tokenizer, True, task="transcribe", language="ru")
        self.silence = self._encode(np.zeros(RATE * 5, np.float32))

    def _encode(self, audio: Any) -> Any:
        return self.model.encode(self.pad(self.model.feature_extractor(audio)))

    def _probs(self, encoded: Any, tokens: list[int], frames: int) -> tuple[Any, Any]:
        found = self.model.model.align(
            encoded, self.tok.sot_sequence, [tokens], frames, median_filter_width=7
        )[0]
        probs = self.np.log(self.np.maximum(self.np.array(found.text_token_probs), 1e-6))
        return probs, found.alignments

    def score(self, file: str, synced: list[dict]) -> tuple[list[dict], bool]:
        """Слова с числами модели и было ли что проверить хоть в одном куске."""
        np = self.np
        audio = decode(file)
        out: list[dict] = []
        scored = False
        for group in ear.groups(synced):
            start = max(float(synced[group[0]]["at"]) - 0.8, 0.0)
            end = min(ear.line_end(synced, group[-1]) + 0.8, start + 29.5)
            piece = audio[int(start * RATE) : int(end * RATE)]
            if len(piece) < RATE:
                continue
            tokens: list[int] = []
            spans: list[tuple[int, int, str, int]] = []
            for k in group:
                line = synced[k]["line"]
                suspects = set(ear.suspects_in(synced[k]))
                for word in re.findall(r"\S+", line):
                    encoded = self.tok.encode(" " + word)
                    # Строка начинается за краем окна — её слово не прозвучит в куске.
                    if word in suspects and float(synced[k]["at"]) < end - 1:
                        spans.append((len(tokens), len(tokens) + len(encoded), word, k))
                    tokens += encoded
            if not spans or len(tokens) > MAX_TOKENS:
                continue
            scored = True
            probs, alignments = self._probs(self._encode(piece), tokens, int(len(piece) / 160))
            quiet, _ = self._probs(self.silence, tokens, 500)
            first: dict[int, int] = {}
            for token, frame in alignments:
                first.setdefault(token, frame)
            for s, e, word, k in spans:
                found = {
                    "w": word,
                    "line": synced[k]["line"],
                    "line_at": float(synced[k]["at"]),
                    "at": round(start + first.get(s, 0) * 0.02, 2),
                    "p": round(float(np.mean(probs[s:e])), 3),
                    "lm": round(float(np.mean(quiet[s:e])), 3),
                }
                if ear.muted(found):
                    found.update(self.second_look(audio, found, ear.line_end(synced, k)))
                out.append(found)
        return out, scored

    def second_look(self, audio: Any, word: dict, line_end: float) -> dict:
        """Свободно распознать строку: соседние слова услышаны, а это — нет?"""
        start = max(0.0, word["line_at"] - 2.5)
        end = min(line_end, word["line_at"] + 9) + 2
        segments, _ = self.model.transcribe(
            audio[int(start * RATE) : int(end * RATE)],
            language="ru",
            beam_size=5,
            condition_on_previous_text=False,
        )
        return ear.context_and_heard(word["line"], word["w"], " ".join(s.text for s in segments))


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def morning_note(checked: int, flagged: int) -> str:
    return (
        f"Проверено {checked} {_plural(checked, 'трек', 'трека', 'треков')}, "
        f"{flagged} {_plural(flagged, 'похоже заглушён', 'похоже заглушены', 'похоже заглушены')}. "
        "Чистые записи ищу сам — экран «Без цензуры»."
    )


def notify(text: str) -> None:
    notifications.night("Ночная проверка на слух", text)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--budget", type=float, default=0, help="минут на проверку; 0 — без предела")
    ap.add_argument("--asked", action="store_true", help="только то, что просила служба")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--fetch", action="store_true", help="скачать модель и выйти")
    args = ap.parse_args()

    if args.fetch:
        MODELS.mkdir(parents=True, exist_ok=True)
        Ear(args.threads, fetch=True)
        print(f"модель в {MODELS}")
        return 0

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not args.asked:
                print("уже идёт другая проверка — её треки проверит следующий запуск", flush=True)
                return 0
            # Просьба после замены ждёт ночную: та свои просьбы досмотрит и отпустит.
            print("жду, пока закончится другая проверка", flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
        return run(args)


# Столько сбоев подряд — сломано прослушивание (как в time_lyrics.py), а не треки.
BROKEN = 3


def model_ready() -> bool:
    """Без пакета или модели — молча мимо, не сбой каждую ночь и каждую замену."""
    if importlib.util.find_spec("faster_whisper") is None:
        print(
            "faster-whisper не установлен: pip install -r scripts/requirements-ear.txt", flush=True
        )
        return False
    if not any(MODELS.glob("*faster-whisper-small*")):
        print(f"модели нет в {MODELS}: scripts/ear_check.py --fetch", flush=True)
        return False
    return True


def run(args: argparse.Namespace) -> int:
    jobs = ear.due(set() if args.asked else None)
    if not jobs:
        print("нечего проверять", flush=True)
        return 0
    if not model_ready():
        return 0
    model = Ear(args.threads)
    started = time.monotonic()
    checked = flagged = 0
    done: set[str] = set()
    failed: list[tuple[dict, dict | None, str]] = []  # подряд, ещё не записаны
    over = False
    while jobs and not over:
        for job in jobs:
            if args.budget and time.monotonic() - started > args.budget * 60:
                print(f"предел {args.budget:g} мин — остальное в следующий раз", flush=True)
                over = True
                break
            done.add(job["path"])
            # Сначала «не закончена»: убитый по памяти процесс ничего не запишет,
            # и тот же трек вставал бы первым каждую ночь (рецензия 21.12).
            before = ear.before_check(job["path"])
            ear.mark_started(job["path"], job["stamp"])
            try:
                words, scored = model.score(job["file"], job["synced"])
            except Exception as exc:  # noqa: BLE001 — один битый файл не останавливает ночь
                failed.append((job, before, str(exc)[:300]))
                print("ошибка", job["path"], repr(exc)[:200], flush=True)
                if len(failed) >= BROKEN:
                    print(f"{BROKEN} сбоя подряд — дело не в треках, хватит на сегодня", flush=True)
                    over = True
                    break
                continue
            # Этот прослушался — значит, те перед ним не вышли сами по себе.
            for bad, _, error in failed:
                ear.record(bad["path"], bad["stamp"], [], error=error)
            failed.clear()
            checked += 1
            if ear.record(job["path"], job["stamp"], words, scored=scored):
                flagged += 1
            print(checked, round(time.monotonic() - started), job["path"][-60:], flush=True)
        # Просьбы, пришедшие во время проверки: systemctl start идущей службы
        # ничего не делает, и они ждали бы следующей ночи (рецензия 21.12).
        jobs = [j for j in ear.due(set()) if j["path"] not in done]
    for job, before, error in failed:
        if len(failed) >= BROKEN:
            ear.forgive(job["path"], before)
        elif checked or (before and before["state"] == ear.CHECKING):
            ear.record(job["path"], job["stamp"], [], error=error)
        # Иначе не прослушался никто, а проверяли один-два: трек виноват или
        # модель — неизвестно. Остаётся «проверяется», и следующая ночь попробует ещё раз.
    left = len([j for j in ear.due(set() if args.asked else None) if j["path"] not in done])
    ear.record_run(checked, flagged, left)
    if flagged and not args.asked:
        notify(morning_note(checked, flagged))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
