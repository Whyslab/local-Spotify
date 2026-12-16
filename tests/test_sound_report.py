"""scripts/sound_report.py: отчёт о звуке по журналу.

Журнал — настоящий файл схемы adder/journal.py во временной папке; строки —
такие, какие пишут плеер (web/mix.js) и служба (adder/transitions.py). Строка
службы берётся из самого _build, а не переписывается руками: иначе отчёт мог
бы разойтись с тем, что служба пишет на самом деле.
"""

import importlib.util
import json
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from adder import journal, runtime, transitions

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sound_report.py"
spec = importlib.util.spec_from_file_location("sound_report", SCRIPT)
assert spec and spec.loader
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)

A = "Артист/Singles/Первый.m4a"
B = "Другой/Singles/Второй.m4a"
C = "Третий/Singles/Третий.m4a"


def _service_line(tmp_path, monkeypatch, quality, a="Первый.m4a", b="Второй.m4a"):
    """Строка, которую служба пишет о сведённой связке, и её ключ."""
    monkeypatch.setattr(runtime, "TRANSITIONS_DIR", tmp_path / "transitions")

    def fake(job):
        Path(job["out"]).write_bytes(b"fLaC")
        return {
            "version": transitions.RENDER_VERSION,
            "case": "cut",
            "lead": 4.0,
            "quality": quality,
        }

    monkeypatch.setattr(transitions, "_render", fake)
    seen: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = seen.append  # type: ignore[method-assign]
    log = logging.getLogger("adder.transitions")
    old = log.level
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    key = ("ab" * 32) if quality.get("flags") else ("cd" * 32)
    try:
        transitions._build(key, {"a": f"/x/{a}", "b": f"/x/{b}"})
    finally:
        log.removeHandler(handler)
        log.setLevel(old)
    made = [r for r in seen if r.getMessage().startswith("Transition ")]
    assert len(made) == 1
    return made[0], key


def test_the_service_warns_about_a_bridge_with_problems(tmp_path, monkeypatch):
    rec, key = _service_line(
        tmp_path, monkeypatch, {"flags": ["dip", "flam"], "dip": 7.5, "bump": 0.2, "flam_ms": 41.0}
    )
    text = rec.getMessage()
    assert rec.levelno == logging.WARNING
    assert "problems: dip flam" in text and "dip 7.5" in text and "flam_ms 41.0" in text
    assert key[:12] in text
    clean, _ = _service_line(tmp_path, monkeypatch, {"flags": [], "dip": 0.4, "bump": 0.1})
    assert clean.levelno == logging.INFO and "clean" in clean.getMessage()


def _db(tmp_path, rows):
    path = tmp_path / "journal.db"
    con = sqlite3.connect(path)
    con.executescript(journal.SCHEMA)
    for i, r in enumerate(rows):
        con.execute(
            "INSERT INTO events(ts, got, src, action, track, level, detail) VALUES (?,?,?,?,?,?,?)",
            (
                r.get("ts", 1000.0 + i),
                1000.0 + i,
                r.get("src", "ui"),
                r["action"],
                r.get("track"),
                r.get("level"),
                r["detail"] if isinstance(r.get("detail"), str) else json.dumps(r.get("detail")),
            ),
        )
    con.commit()
    con.close()
    return path


@pytest.fixture()
def journal_file(tmp_path, monkeypatch):
    bad, key = _service_line(tmp_path, monkeypatch, {"flags": ["dip"], "dip": 8.1, "bump": 0.0})
    now = 1_800_000_000.0
    rows = [
        # Переход A → B: служба предсказала провал, плеер его и услышал, человек отметил.
        {
            "src": "log",
            "action": "adder.transitions",
            "level": "WARNING",
            "ts": now,
            "detail": "[system] " + bad.getMessage(),
        },
        {
            "action": "mix:start",
            "track": A,
            "ts": now + 10,
            "detail": {"case": "cut", "to": B, "at": 180.2},
        },
        {
            "action": "mix:adopt",
            "track": B,
            "ts": now + 22,
            "detail": {"docked": True, "delta": 0.0002, "case": "cut"},
        },
        {
            "action": "mix:heard",
            "track": B,
            "ts": now + 26,
            "detail": {
                "case": "cut",
                "key": key[:12],
                "docked": True,
                "from": A,
                "flags": ["dip"],
                "predicted": {"flags": ["dip"], "dip": 8.1},
                "heard": {
                    "dip": 9.0,
                    "bump": 0.1,
                    "jump": -1.0,
                    "step": 0.2,
                    "clickA": 1.0,
                    "clickB": 0.5,
                    "silence_ms": 0,
                    "clip": 0,
                },
            },
        },
        {
            "action": "sound:bad",
            "track": B,
            "ts": now + 30,
            "detail": {"kind": "transition", "from": A, "to": B, "how": "key"},
        },
        # Переход B → C: чистый.
        {
            "action": "mix:start",
            "track": B,
            "ts": now + 200,
            "detail": {"case": "beatmatch", "to": C},
        },
        {
            "action": "mix:adopt",
            "track": C,
            "ts": now + 215,
            "detail": {"docked": True, "delta": 0.0001},
        },
        {
            "action": "mix:heard",
            "track": C,
            "ts": now + 219,
            "detail": {
                "case": "beatmatch",
                "key": "0" * 12,
                "from": B,
                "flags": [],
                "heard": {"dip": 0.5},
            },
        },
        # Тихий отказ, тишина посреди трека, ожидание данных, отметка о треке.
        {
            "action": "mix:none",
            "track": C,
            "ts": now + 300,
            "detail": {"reason": "failed", "to": A},
        },
        {
            "action": "sound:silence",
            "track": C,
            "ts": now + 310,
            "detail": {"at": 95.2, "waiting": True},
        },
        {
            "action": "sound:silence-end",
            "track": C,
            "ts": now + 313,
            "detail": {"at": 95.2, "ms": 2600},
        },
        {
            "action": "audio:waiting",
            "track": C,
            "ts": now + 320,
            "detail": {"t": 120.0, "current": True},
        },
        {
            "action": "audio:waiting",
            "track": C,
            "ts": now + 321,
            "detail": {"t": 0.0, "current": True},
        },
        {
            "action": "sound:bad",
            "track": C,
            "ts": now + 330,
            "detail": {"kind": "track", "at": 130.0, "how": "menu"},
        },
        # Давнее — вне промежутка отчёта.
        {"action": "mix:none", "track": C, "ts": now - 90000, "detail": {"reason": "old"}},
    ]
    return _db(tmp_path, rows), now


def test_problems_are_gathered_per_transition(journal_file):
    path, now = journal_file
    report = sr.collect(sr.load(path, now - 60, None))
    first, second = report["transitions"]
    assert first["from"] == A and first["to"] == B and first["outcome"] == "встал"
    assert first["rendered_flags"] == ["dip"] and first["heard_flags"] == ["dip"]
    assert first["marked_bad"] is True
    assert any("служба: dip" in p for p in first["problems"])
    assert any("слышно: dip" in p for p in first["problems"])
    assert second["problems"] == []
    assert report["refusals"] == {"mix:none failed": 1}  # давнее не попало
    assert report["silences"][0]["ms"] == 2600
    assert report["tracks"][C]["audio:waiting"] == 1  # ожидание в самом начале — не сбой
    assert [m["kind"] for m in report["marks"]] == ["transition", "track"]


def test_the_report_names_the_pair_and_what_went_wrong(journal_file):
    path, now = journal_file
    text = sr.render(sr.collect(sr.load(path, now - 60, None)))
    assert "Первый → Второй" in text and "провал 9.0 дБ" in text
    assert f"A: {A}" in text and f"B: {B}" in text
    assert "Второй → Третий" not in text  # чистый — только с --all
    assert "Тишина посреди трека" in text and "2600 мс" in text
    assert "Отмечено «звук плохой»" in text
    everything = sr.render(sr.collect(sr.load(path, now - 60, None)), show_all=True)
    assert "Второй → Третий" in everything


def test_the_command_line_reads_the_journal(journal_file):
    path, now = journal_file
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(path), "--since", str(now - 60), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    data = json.loads(out)
    assert len(data["transitions"]) == 2
    assert data["refusals"] == {"mix:none failed": 1}


def test_a_failed_assessment_is_a_warning_not_clean(tmp_path, monkeypatch):
    rec, key = _service_line(tmp_path, monkeypatch, {"flags": [], "error": "ValueError: f(x)"})
    text = rec.getMessage()
    assert (
        rec.levelno == logging.WARNING
        and "not measured: ValueError" in text
        and "clean" not in text
    )
    # Отчёт узнаёт и такую строку (скобки из текста ошибки строку не ломают).
    made = sr.collect([{"src": "log", "action": "adder.transitions", "detail": "[system] " + text}])
    assert made["transitions"] == []
    assert sr._RENDERED.search(text)["key"] == key[:12]


def test_the_players_copy_of_the_service_verdict_counts_without_the_render_line(journal_file):
    path, now = journal_file
    # Связка сведена давно (строки службы в окне нет) — оценку несёт mix:heard.
    report = sr.collect(sr.load(path, now + 5, None))
    first = report["transitions"][0]
    assert "rendered_flags" not in first
    assert any(p == "служба: dip" for p in first["problems"]), first["problems"]


def test_lost_measurements_are_counted_with_their_reason(tmp_path):
    """15.12.2026 из 121 замера пропали 119, а отчёт сказал только «с замером: 2»."""
    rows = []
    for i, extra in enumerate(({"why": "крутили громкость"}, {})):
        ts = 1_800_000_000.0 + i * 100
        rows += [
            {"action": "mix:start", "track": A, "ts": ts, "detail": {"case": "cut", "to": B}},
            {"action": "mix:adopt", "track": B, "ts": ts + 9, "detail": {"docked": True}},
            {
                "action": "mix:heard",
                "track": B,
                "ts": ts + 13,
                "detail": {"from": A, "interrupted": True, "flags": [], **extra},
            },
        ]
    text = sr.render(sr.collect(sr.load(_db(tmp_path, rows), None, None)))
    assert "с замером звука: 0" in text
    assert "замер прерван: крутили громкость 1, причина не записана 1" in text
