"""Широкий поиск чистой записи (adder/clean_search.py). Сети нет."""

import json
from types import SimpleNamespace

import pytest

from adder import clean_search, ingest

real_versions = clean_search.versions  # conftest подменяет её на время теста


@pytest.mark.parametrize(
    ("found", "wanted", "same"),
    [
        ("OG Buda - Грустный дэнс (2020)", "Грустный денс", True),  # опечатка
        ("PHARAOH — PiT feat. LSP", "PiT (feat. ЛСП)", True),
        ("platina - glamur", "Гламур", True),  # то же латиницей
        ("Платина — Совсем другая", "Гламур", False),
        ("", "Гламур", False),
        ("Гламур", "", False),
    ],
)
def test_the_name_may_be_misspelled_but_not_another(found, wanted, same):
    assert clean_search.same_name(found, wanted) is same


@pytest.fixture()
def search(monkeypatch):
    """Выдача: {"scsearch": [...], "ytsearch": [...]}; None — поиск упал."""
    state = {"answers": {}, "asked": []}

    def run(command, timeout=0):
        query = command[-1]
        prefix = query.split(":", 1)[0].rstrip("0123456789")
        state["asked"].append(query)
        entries = state["answers"].get(prefix)
        if entries is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: нет связи")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"entries": entries}), stderr="")

    monkeypatch.setattr(ingest, "run_yt_dlp", run)
    return state


def _entry(key, title="Платина - Гламур", duration=180.0, **extra):
    return {"id": key, "title": title, "duration": duration, **extra}


def test_only_versions_worth_downloading_are_taken(search):
    sound = {"webpage_url": "https://soundcloud.com/a/b"}
    search["answers"] = {
        "scsearch": [
            _entry("111", duration=184.0, **sound),
            _entry("112", duration=179.0, **sound),
            _entry("113", webpage_url="https://evil.example/soundcloud.com/"),
            _entry("../../x", **sound),
        ],
        "ytsearch": [
            _entry("near_______"),
            _entry("known______"),
            _entry("slowed_____", "Платина - Гламур (slowed + reverb)"),
            _entry("long_______", duration=200.0),
            _entry("nolength___", duration=None),
            _entry("other______", "Платина - Не гламурный"),
            None,
        ],
    }
    found, silent = real_versions("Платина, Гость", "Гламур (prod. X)", 180.0, {"known______"})
    assert not silent
    assert [v.video_id for v in found] == ["112", "111", "near_______"]
    assert [v.kind for v in found] == ["soundcloud", "soundcloud", "upload"]
    assert found[2].url == "https://www.youtube.com/watch?v=near_______"


def test_a_remix_is_looked_for_when_the_track_is_a_remix(search):
    search["answers"] = {"ytsearch": [_entry("remix______", "Гламур remix")], "scsearch": []}
    assert real_versions("Платина", "Гламур (Remix)", 180.0, set())[0]


def test_silence_of_every_search_is_not_nothing_found(search):
    assert real_versions("Платина", "Гламур", 180.0, set()) == ([], True)
    search["answers"] = {"ytsearch": []}  # SoundCloud молчит — искали не везде
    assert real_versions("Платина", "Гламур", 180.0, set()) == ([], True)
    search["answers"] = {"ytsearch": [], "scsearch": []}
    assert real_versions("Платина", "Гламур", 180.0, set()) == ([], False)


def test_too_short_and_too_long_tracks_are_not_spliced():
    assert not clean_search.fits(30) and not clean_search.fits(0)
    assert clean_search.fits(180) and not clean_search.fits(3600)
