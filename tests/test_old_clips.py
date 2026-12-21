"""Старые клипы против нынешних записей: scripts/old_clips.py (ревью 20.12, п. 10)."""

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

from adder import config, ear, library, uncensored

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"


@pytest.fixture()
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("old_clips", ROOT / "scripts/old_clips.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("fcensor_audit", None)


SYNCED = [
    {"at": 10.0, "line": "Просто строка"},
    {"at": 20.0, "line": "Опустите тонировку, взорвите косяк"},
    {"at": 24.0, "line": "Снова просто строка"},
    {"at": 40.0, "line": "Это полный пиздец"},
    {"at": 44.0, "line": "Конец"},
]


def compared(*spots, overall=0.95, lag=0.0, head=0.0, tail=0.0):
    return {"overall": overall, "lag": lag, "head": head, "tail": tail,
            "file_seconds": 100.0, "studio_seconds": 100.0, "spots": list(spots)}  # fmt: skip


def test_only_places_on_a_muted_word_count(script):
    found = script.suspects(
        compared(
            [21.0, 21.5, "studio"],  # косяк
            [41.0, 41.5, "studio"],  # мат: нынешний тише — считается
            [41.0, 41.5, "other"],  # мат: просто иначе — в рэпе он всюду
            [21.0, 21.5, "other"],  # наркотики: иначе — на слух
            [21.0, 21.5, "file"],  # тише в старом клипе — не повод его возвращать
            [12.0, 12.5, "studio"],  # слова нет
        ),
        SYNCED,
    )
    assert [(s[2], s[3]) for s in found] == [
        ("studio", "косяк"),
        ("studio", "пиздец"),
        ("other", "косяк"),
    ]


def test_places_are_told_in_the_time_of_the_file_that_plays(script):
    """У клипа 14 с вступления: место 35 с клипа — это 21 с нынешней записи."""
    data = compared([35.0, 35.5, "studio"], lag=14.0, head=14.0, tail=48.0)
    places = script.suspects(data, SYNCED)
    assert places == [(21.0, 21.5, "studio", "косяк")]
    why = script.explain(data, places)
    assert "«косяк» 0:21" in why and "14 с в начале и 48 с в конце" in why


def test_another_mix_or_no_text_says_nothing(script):
    spot = [21.0, 21.5, "studio"]
    assert script.suspects(compared(spot, overall=0.74), SYNCED) == []
    assert script.suspects(compared(spot), []) == []


def test_a_checked_pair_is_not_checked_again_until_something_changes(script, monkeypatch, tmp_path):
    rel = "A/Singles/Song.m4a"
    root = tmp_path / "lib"
    monkeypatch.setattr(config, "LIBRARY", root)
    for base in (root, uncensored.OLD_CLIPS):
        (base / rel).parent.mkdir(parents=True)
        shutil.copy(FIXTURE, base / rel)
    with open(uncensored.OLD_CLIPS / rel, "ab") as f:
        f.write(b"\0" * 10)
    monkeypatch.setattr(library, "library_index", lambda: [{"path": rel, "duration": 3.0}])
    text = list(SYNCED)
    monkeypatch.setattr(ear, "synced_for", lambda *a: text)

    jobs = script.jobs_for({})
    assert [j["path"] for j in jobs] == [rel]
    state = {rel: {"stamp": jobs[0]["stamp"], "synced": len(SYNCED), "group": "same"}}
    assert script.jobs_for(state) == []
    text.append({"at": 50.0, "line": "Появился текст"})
    assert len(script.jobs_for(state)) == 1
    text.pop()
    os.utime(root / rel, (1, 1))
    assert len(script.jobs_for(state)) == 1
    text.clear()
    assert script.jobs_for({}) == []  # сверять не с чем — ждём текста
