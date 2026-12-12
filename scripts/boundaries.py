#!/usr/bin/env python3
"""Края треков для порядка «как диджей» (12.12.2026).

Для каждого трека — концовка (темп и ровность ударов в последних 30 с перед
затуханием) и начало (темп, первый удар, где входит голос, где трек входит в
силу). Считается теми же функциями, что и сведение
(scripts/render_transition.py), поэтому для любой пары A → B заранее видно,
какой переход оно сведёт: длинный в такт (beatmatch), через вступление (intro)
или срез (cut). Это и есть оценка пары в adder/djorder.py.

  boundaries.py [--budget МИНУТ] [--workers N] [--limit N]

Пишет в таблицу boundaries базы службы; уже посчитанные (тот же размер и
время изменения файла) пропускает — ночной запуск досчитывает новое.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

VERSION = 1  # = adder.djorder.PROFILE_VERSION
_RT = None


def _rt():
    global _RT
    if _RT is None:
        spec = importlib.util.spec_from_file_location(
            "rt", REPO / "scripts" / "render_transition.py"
        )
        assert spec is not None and spec.loader is not None
        _RT = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_RT)
    return _RT


def profile(path: Path, tempo_hint: float | None, voice: float | None) -> dict:
    """Концовка и начало одного файла — как их видит сведение."""
    import numpy as np

    m = _rt()
    sr = m.SR
    dur = m.duration(path)
    a0 = max(0.0, dur - m.WINDOW_A)
    a = m.decode(path, a0, dur - a0 + 1.0)
    _, a_end_i = m.loud_edges(a)
    level_a = m.lufs(m.power_curve(a[:a_end_i], 2.0))
    a_end = a_end_i / sr
    a_stop = m.fade_point(level_a, m.body_level(level_a), a_end, 2.0) if len(level_a) else a_end
    a_stop_i = int(round(a_stop * sr))
    look_a = max(0, a_stop_i - int(30 * sr))
    tempo_a, beats_a = m.find_beats(a[look_a:a_stop_i], tempo_hint)
    beats_a = np.asarray(beats_a, dtype=float)
    tempo_a = tempo_a if tempo_a > 0 else 120.0
    period_a, _, on_a = m.fit_grid(beats_a, tempo_a)
    grid_a = bool(len(beats_a) > 20 and on_a >= m.GRID_OK)
    if grid_a:
        tempo_a = 60.0 / period_a

    b = m.decode(path, 0.0, m.WINDOW_B)
    b_start_i, _ = m.loud_edges(b)
    b_start = b_start_i / sr
    body = b[b_start_i:]
    level_b = m.lufs(m.power_curve(body, 2.0))
    rise_b = float(m.rise_point(level_b, m.body_level(level_b), 2.0)) if len(level_b) else 0.0
    tempo_b, beats_b = m.find_beats(body[: int(30 * sr)], tempo_hint)
    beats_b = m.real_beats(body[: int(30 * sr)], np.asarray(beats_b, dtype=float))
    tempo_b = tempo_b if tempo_b > 0 else 120.0
    period_b, phase_b, on_b = m.fit_grid(beats_b, tempo_b)
    grid_b = bool(len(beats_b) > 4 and on_b >= m.GRID_OK)
    if grid_b:
        tempo_b = 60.0 / period_b
    first = 0.0
    if len(beats_b):
        first = float(beats_b[0])
        if grid_b:
            k = math.ceil((first - 0.07 * period_b - phase_b) / period_b)
            first = max(0.0, phase_b + k * period_b)
    voice_b = None
    if isinstance(voice, (int, float)) and math.isfinite(voice):
        voice_b = max(0.0, float(voice) - b_start)
    return {
        "v": VERSION,
        "out": {"tempo": round(float(tempo_a), 2), "beats": int(len(beats_a)), "grid": grid_a},
        "in": {
            "tempo": round(float(tempo_b), 2),
            "beats": int(len(beats_b)),
            "grid": grid_b,
            "first": round(first, 3),
            "rise": round(rise_b, 2),
            "voice": None if voice_b is None else round(voice_b, 2),
        },
    }


def _one(args):
    rel, full, hint, voice = args
    try:
        return rel, profile(Path(full), hint, voice), None
    except Exception as e:  # noqa: BLE001 — один битый файл не останавливает обход
        return rel, None, f"{type(e).__name__}: {e}"


def _version(data: str) -> object:
    try:
        return json.loads(data).get("v")
    except (ValueError, AttributeError):
        return None


def stamp(full: Path) -> str:
    st = full.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--budget", type=float, default=0, help="минут на запуск (0 — без предела)")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    from adder import config, db, library, lyrics, transitions

    db.db_exec(db.BOUNDARIES_SCHEMA)
    from adder import djorder

    assert djorder.PROFILE_VERSION == VERSION
    # Посчитанное — тот же файл и та же версия профиля. Файл, который не
    # разобрался, тоже записан (с "error"): до его изменения не пробуется.
    done = {
        r["path"]: r["stamp"]
        for r in db.db_query("SELECT path, stamp, data FROM boundaries")
        if _version(r["data"]) == VERSION
    }
    todo = []
    for row in library.library_index():
        rel = row["path"]
        if (row.get("duration") or 0) < transitions.MIN_B:
            continue
        full = config.LIBRARY / rel
        try:
            st = stamp(full)
        except OSError:
            continue
        if done.get(rel) == st:
            continue
        todo.append((rel, str(full), transitions._tempo(rel), lyrics.first_voice(rel), st))
    if args.limit:
        todo = todo[: args.limit]
    print(f"посчитать: {len(todo)}", flush=True)
    deadline = time.time() + args.budget * 60 if args.budget else None
    ok = bad = 0
    stamps = {t[0]: t[4] for t in todo}
    with ProcessPoolExecutor(args.workers) as ex:
        for rel, data, err in ex.map(_one, [t[:4] for t in todo], chunksize=1):
            if data is None:
                bad += 1
                print("не вышло:", rel, err, flush=True)
                data = {"v": VERSION, "error": err}
            else:
                ok += 1
            db.db_exec(
                "INSERT OR REPLACE INTO boundaries(path, stamp, data) VALUES(?, ?, ?)",
                (rel, stamps[rel], json.dumps(data)),
            )
            if (ok + bad) % 50 == 0:
                print(f"{ok + bad}/{len(todo)}", flush=True)
            if deadline and time.time() > deadline:
                print("время вышло", flush=True)
                ex.shutdown(wait=False, cancel_futures=True)
                break
    print(f"готово: {ok}, не вышло: {bad}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
