#!/usr/bin/env python3
"""Старые клипы против нынешних записей: не запикана ли студийная (ревью 20.12, п. 10).

6 ноября 2026 звук клипов заменили студийным (scripts/studio_audit.py), а
студийные записи русского рэпа с осени 2025 бывают запиканными. Прежние файлы
целы, поэтому сравнить можно без интернета: где нынешний файл тише или звучит
иначе ровно на строке со словом, которое глушат, — трек идёт в список
«Требует решения» → «без цензуры», с отрывками «сейчас, пауза, прежний клип».

Ничего не меняет: клип возвращает человек кнопкой (adder/uncensored.py).

    .venv/bin/python scripts/old_clips.py            # новое и изменившееся
    .venv/bin/python scripts/old_clips.py --jobs 3   # быстрее

Строка песни нужна по времени: без синхронного текста трек пропускается и
сверяется при следующем запуске, когда текст появится (п. 28).
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fcensor_audit as fa  # noqa: E402  (отрывки «ваш, пауза, чистый»)

from adder import censor, config, ear, library, uncensored  # noqa: E402

EXTRA_SECONDS = 3.0  # столько лишнего звука у клипа — уже сказать об этом


def clock(seconds: float) -> str:
    minute, second = divmod(int(max(seconds, 0)), 60)
    return f"{minute}:{second:02d}"


def suspects(compared: dict, synced: list[dict]) -> list[tuple[float, float, str, str]]:
    """(начало, конец, вид, слово) — по времени нынешнего файла.

    «studio» (нынешний тише) — любое слово, которое глушат; «other» (звучит
    иначе) — только наркотики и не у краёв, как в censor.judge. Другое
    сведение не сверить."""
    if compared["overall"] < censor.SAME_MIX or not synced:
        return []
    lag, length = compared["lag"], compared["studio_seconds"]
    found = []
    for start, end, kind in compared["spots"]:
        start, end = start - lag, end - lag
        if kind == "other" and (start < censor.EDGE_ZONE or end > length - censor.EDGE_ZONE):
            continue
        if kind not in ("studio", "other"):
            continue
        find = censor.hits if kind == "studio" else censor.drug_hits
        word = censor.word_in_lines(synced, start, end, find)
        if word:
            found.append((round(start, 2), round(end, 2), kind, word))
    return sorted(found, key=lambda s: (s[2] != "studio", s[0]))


def explain(compared: dict, places: list[tuple[float, float, str, str]]) -> str:
    quieter = [f"«{w}» {clock(a)}" for a, _b, kind, w in places if kind == "studio"]
    other = [f"«{w}» {clock(a)}" for a, _b, kind, w in places if kind == "other"]
    parts = []
    if quieter:
        parts.append("сейчас тише, чем в твоём прежнем клипе: " + ", ".join(quieter[:3]))
    elif other:
        parts.append("звучит иначе, чем твой прежний клип: " + ", ".join(other[:3]))
    extra = [
        f"{round(compared[side])} с {where}"
        for side, where in (("head", "в начале"), ("tail", "в конце"))
        if compared[side] >= EXTRA_SECONDS
    ]
    if extra:
        parts.append("в клипе лишние " + " и ".join(extra))
    if compared["tail"] <= -EXTRA_SECONDS:
        parts.append(f"клип короче на {round(-compared['tail'])} с")
    return "; ".join(parts)


def check(job: dict) -> dict:
    """Один трек; ``group`` — «listen» (послушать) или «same»."""
    old, now = Path(job["old"]), Path(job["now"])
    base = {"stamp": job["stamp"], "synced": len(job["synced"]), "clips": []}
    try:
        compared = censor.compare(old, now)
        places = suspects(compared, job["synced"])
        if not places:
            return {**base, "group": "same", "overall": compared["overall"]}
        fa.CLIPS = uncensored.CLIPS_DATA / "clips"
        lag = compared["lag"]
        clips = fa.make_clips(job["path"], now, old, [(a, b, -lag) for a, b, _k, _w in places])
    except Exception as exc:  # noqa: BLE001 — один битый файл не останавливает сверку
        return {**base, "group": "failed", "why": repr(exc)[:200]}
    return {
        **base,
        "group": "listen",
        "why": explain(compared, places),
        "clips": clips,
        "overall": compared["overall"],
        "title": job["title"],
        "artist": job["artist"],
        "their_title": "твой прежний клип",
    }


def jobs_for(state: dict) -> list[dict]:
    """Пары «старый клип — файл на том же пути», которых ещё не сверяли."""
    found = []
    for row in library.library_index():
        rel = row["path"]
        old, now = uncensored.OLD_CLIPS / rel, config.LIBRARY / rel
        try:
            before, st = old.stat(), now.stat()
        except OSError:
            continue  # старого клипа нет или трека уже нет
        synced = ear.synced_for(rel, row.get("duration"))
        stamp = [st.st_mtime_ns, st.st_size]
        seen = state.get(rel) or {}
        same = seen.get("stamp") == stamp and seen.get("synced") == len(synced)
        if same and seen.get("group") != "failed":  # сбой — в следующий раз снова
            continue
        if not synced:
            continue
        if before.st_size == st.st_size:
            continue  # клип уже вернули
        found.append(
            {
                "path": rel,
                "old": str(old),
                "now": str(now),
                "synced": synced,
                "stamp": stamp,
                "title": row.get("title") or "",
                "artist": row.get("artist") or "",
            }
        )
    return found


def save(state: dict) -> None:
    file = uncensored.CLIPS_DATA / "state.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    part = file.with_name("state.json.part")
    part.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    part.replace(file)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--jobs", type=int, default=2)
    args = ap.parse_args()
    try:
        state = json.loads((uncensored.CLIPS_DATA / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    jobs = jobs_for(state)
    print(f"сверить: {len(jobs)}", flush=True)
    listen = 0
    with ProcessPoolExecutor(args.jobs) as pool:
        for job, entry in zip(jobs, pool.map(check, jobs), strict=True):
            state[job["path"]] = entry
            if entry["group"] == "listen":
                listen += 1
                print(job["path"], "—", entry["why"], flush=True)
            save(state)
    print(f"послушать: {listen} из {len(jobs)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
