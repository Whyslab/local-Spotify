"""«Новое и давнее раньше» (adder/taste.py, 12.12.2026)."""

import time

import pytest

from adder import (
    api_shuffle,  # noqa: E402
    db,
    taste,
)

DAY = 86400
NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _fresh_db():
    db.db_init()
    taste._HISTORY.update(at=0.0, value=None)


def _row(path, age_days):
    return {"path": path, "added": int(NOW - age_days * DAY)}


def test_new_tracks_not_yet_heard_much_are_raised():
    rows = [_row("new", 3), _row("new-heard", 3), _row("edge", taste.NEW_DAYS + 0.1)]
    out = taste.fresh_multipliers(rows, {}, {}, {"new-heard": taste.NEW_MAX_PLAYS + 1}, NOW)
    assert out == {"new": taste.NEW_BOOST}


def test_long_unheard_liked_or_neutral_tracks_are_raised():
    rows = [_row(p, 200) for p in ("never", "old", "recent", "disliked", "liked")]
    last = {"old": NOW - 61 * DAY, "recent": NOW - 10 * DAY}
    taste_mult = {"disliked": 0.5, "liked": 1.4}
    out = taste.fresh_multipliers(rows, taste_mult, last, {}, NOW)
    assert out == {"never": taste.LONG_BOOST, "old": taste.LONG_BOOST, "liked": taste.LONG_BOOST}


def test_a_track_added_between_new_and_long_is_left_alone():
    out = taste.fresh_multipliers([_row("mid", 30)], {}, {}, {}, NOW)
    assert out == {}


def test_rows_without_a_date_are_skipped():
    assert taste.fresh_multipliers([{"path": "x"}, {"added": NOW}], {}, {}, {}, NOW) == {}


def test_play_history_counts_full_plays_and_the_last_one():
    db.db_exec(
        "INSERT INTO plays(path, played_at, played_seconds, skipped, heard_at)"
        " VALUES('a', datetime('now'), 170, 0, ?), ('a', datetime('now'), 3, 1, ?),"
        " ('b', datetime('now'), 3, 1, NULL)",
        (time.time() - 100, time.time() - 50),
    )
    last, full = taste.play_history()
    assert full == {"a": 1, "b": 0}
    assert abs(last["a"] - (time.time() - 50)) < 5
    assert abs(last["b"] - time.time()) < 3 * 3600  # played_at — местное время, без heard_at


def test_the_setting_switches_the_raise_off(monkeypatch):

    meta = {"new": _row("new", 1) | {"added": int(time.time() - DAY)}}
    monkeypatch.setattr(taste, "current_multipliers", lambda: {})
    assert taste.fresh_enabled() is True
    assert api_shuffle._taste_weight(meta)("new") == taste.NEW_BOOST
    taste.set_fresh_enabled(False)
    assert api_shuffle._taste_weight(meta)("new") == 1.0
    # Без набора (старые вызовы) — только вкус.
    taste.set_fresh_enabled(True)
    assert api_shuffle._taste_weight()("new") == 1.0


def test_a_skipped_new_track_is_not_raised():
    rows = [_row("new-skipped", 3), _row("old-skipped", 200)]
    out = taste.fresh_multipliers(rows, {"new-skipped": 0.45, "old-skipped": 0.9}, {}, {}, NOW)
    assert out == {}


def test_history_is_remembered_for_a_minute(monkeypatch):
    first = taste.play_history()
    db.db_exec(
        "INSERT INTO plays(path, played_at, played_seconds, skipped, heard_at)"
        " VALUES('c', datetime('now'), 170, 0, ?)",
        (time.time(),),
    )
    assert taste.play_history() is first
    monkeypatch.setattr(taste, "HISTORY_TTL", 0.0)
    assert taste.play_history()[1]["c"] == 1
