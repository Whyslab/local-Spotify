"""Порядок «как диджей» (adder/djorder.py, 12.12.2026)."""

import random

import pytest

from adder import db, deck, djorder


def prof(tempo_out=120.0, tempo_in=120.0, *, grid=True, beats=40, first=0.5, rise=20.0, voice=None):
    return {
        "v": 1,
        "out": {"tempo": tempo_out, "beats": beats, "grid": grid},
        "in": {
            "tempo": tempo_in,
            "beats": beats,
            "grid": grid,
            "first": first,
            "rise": rise,
            "voice": voice,
        },
    }


def test_pair_score_follows_what_the_mix_would_do():
    a = prof(120, 120)
    long_blend = djorder.pair_score(a, prof(120, 121))
    intro = djorder.pair_score(a, prof(120, 90, first=8.0))
    voice_cut = djorder.pair_score(a, prof(120, 121, voice=0.5))
    tempo_cut = djorder.pair_score(a, prof(120, 90))
    assert djorder.decide(a, prof(120, 121))["case"] == "beatmatch"
    assert djorder.decide(a, prof(120, 90, first=8.0))["case"] == "intro"
    assert djorder.decide(a, prof(120, 90))["reason"] == "tempo"
    assert long_blend > intro > voice_cut > tempo_cut == 0.0
    # Половинный и двойной темп сводятся так же, как равный.
    assert djorder.decide(a, prof(60, 60.5))["case"] == "beatmatch"


def test_unknown_edges_score_nothing():
    assert djorder.pair_score(None, prof()) == 0.0
    assert djorder.pair_score(prof(), None) == 0.0


def test_next_is_the_best_transition_within_the_window():
    profiles = {
        "a": prof(120, 120),
        "x1": prof(90, 90),
        "x2": prof(90, 90),
        "m": prof(120, 120),
    }
    out = djorder.sequence(["a", "x1", "x2", "m"], profiles)
    assert out[:2] == ["a", "m"]


def test_without_edges_the_order_stays():
    order = [f"t{i}" for i in range(20)]
    assert djorder.sequence(order, {}) == order
    assert djorder.sequence(order, {"t0": prof()}) == order


@pytest.mark.parametrize("seed", range(30))
def test_a_track_moves_at_most_a_window_away(seed):
    rng = random.Random(seed)
    order = [f"t{i}" for i in range(200)]
    profiles = {
        p: prof(
            rng.choice([80, 100, 120, 140]),
            rng.choice([80, 100, 120, 140]),
            first=rng.choice([0.5, 8]),
        )
        for p in order
    }
    out = djorder.sequence(order, profiles, similar=lambda a, b: rng.random())
    assert sorted(out) == sorted(order)
    for new, path in enumerate(out):
        old = order.index(path)
        assert old - (djorder.WINDOW - 1) <= new <= old + djorder.WINDOW, (path, old, new)


def test_a_clash_is_never_chosen_when_there_is_a_choice():
    profiles = {"a": prof(120, 120), "b": prof(90, 90), "c": prof(120, 120), "d": prof(120, 120)}
    out = djorder.sequence(
        ["a", "b", "c", "d"], profiles, clash=lambda done, cand: cand == "c" and len(done) == 1
    )
    assert out[1] == "d"


def test_the_order_actually_gets_better():
    rng = random.Random(7)
    order = [f"t{i}" for i in range(300)]
    profiles = {}
    for p in order:
        t = rng.choice([75, 95, 120, 140, 160])
        profiles[p] = prof(
            t, t, first=rng.choice([0.3, 0.3, 0.3, 6.0]), voice=rng.choice([None, 1.0, 20.0])
        )

    def total(seq):
        return sum(
            djorder.pair_score(profiles[a], profiles[b]) for a, b in zip(seq, seq[1:], strict=False)
        )

    assert total(djorder.sequence(order, profiles)) > 1.5 * total(order)


# --- в колоде -------------------------------------------------------------


@pytest.fixture
def edges(monkeypatch):
    db.db_init()
    table: dict[str, dict] = {}
    monkeypatch.setattr(djorder, "profiles", lambda: table)
    monkeypatch.setattr(djorder, "similar_from_db", lambda paths: None)
    return table


def _meta(n, artists):
    return {f"p{i}": {"artist": artists[i % len(artists)], "album": f"al{i}"} for i in range(n)}


def test_build_keeps_artist_gaps_and_the_junction(edges):
    meta = _meta(120, [f"art{k}" for k in range(12)])
    rng = random.Random(3)
    for p in meta:
        t = rng.choice([90, 120, 150])
        edges[p] = prof(t, t)
    avoid = [f"p{i}" for i in range(30)]
    order = deck.build(list(meta), meta, random.Random(5), avoid=avoid)
    assert sorted(order) == sorted(meta)
    head = deck.junction_size(len(order))
    assert not set(order[:head]) & set(avoid)
    gaps = deck._gaps(order, meta)
    clashes = sum(
        1
        for i in range(len(order))
        if deck._clashes(order, i, deck.artists_of(meta[order[i]]), gaps, meta)
    )
    assert clashes == 0


def test_build_puts_well_mixing_neighbours_together(edges):
    meta = _meta(120, [f"art{k}" for k in range(30)])
    rng = random.Random(11)
    for p in meta:
        t = rng.choice([80, 100, 120, 140, 160])
        edges[p] = prof(t, t)
    plain_rng, dj_rng = random.Random(9), random.Random(9)
    djorder.set_enabled(False)
    plain = deck.build(list(meta), meta, plain_rng)
    djorder.set_enabled(True)
    mixed = deck.build(list(meta), meta, dj_rng)

    def total(seq):
        return sum(
            djorder.pair_score(edges[a], edges[b]) for a, b in zip(seq, seq[1:], strict=False)
        )

    assert total(mixed) > 1.5 * total(plain)


def test_the_setting_is_on_by_default_and_switches(edges):
    assert djorder.enabled() is True
    djorder.set_enabled(False)
    assert djorder.enabled() is False


def test_the_last_round_tail_stays_out_of_the_new_head_even_when_it_mixes_best(edges):
    meta = _meta(120, [f"art{k}" for k in range(40)])
    avoid = {f"p{i}" for i in range(0, 120, 4)}
    for p in meta:
        # Ко всем остальным переход — срез (темп не сходится), к хвосту — в такт.
        edges[p] = prof(120, 120 if p in avoid else 90)
    for seed in range(10):
        order = deck.build(list(meta), meta, random.Random(seed), avoid=avoid)
        head = deck.junction_size(len(order))
        assert not set(order[:head]) & avoid, seed


@pytest.fixture()
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from adder import app as app_module
    from adder import config

    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-secret"})
        yield test_client


def test_the_settings_api_switches_both(client):
    s = client.get("/api/settings").json()
    assert s["dj_order"] is True and s["fresh_boost"] is True
    r = client.put("/api/settings", json={"dj_order": False})
    assert (
        r.status_code == 200 and r.json()["dj_order"] is False and r.json()["fresh_boost"] is True
    )
    assert djorder.enabled() is False
    r = client.put("/api/settings", json={"fresh_boost": False})
    assert r.json()["fresh_boost"] is False


def test_profiles_skip_broken_rows_and_survive_a_broken_table(monkeypatch):
    import json

    db.db_init()
    djorder._CACHE.update(stamp=None, profiles={})
    good = prof()
    rows = [
        ("a", good),
        ("b", prof() | {"v": 99}),
        ("c", {"v": 1, "error": "x"}),
        ("d", None),
    ]
    for path, data in rows:
        db.db_exec(
            "INSERT INTO boundaries(path, stamp, data) VALUES(?, '1', ?)", (path, json.dumps(data))
        )
    db.db_exec("INSERT INTO boundaries(path, stamp, data) VALUES('e', '1', 'not json')")
    assert set(djorder.profiles()) == {"a"}

    def broken(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(djorder.db, "db_query", broken)
    assert djorder.profiles() == {}
    meta = _meta(30, [f"art{k}" for k in range(10)])
    assert sorted(deck.build(list(meta), meta, random.Random(1))) == sorted(meta)


def test_a_malformed_pair_scores_nothing():
    assert djorder.pair_score({"v": 1}, prof()) == 0.0
