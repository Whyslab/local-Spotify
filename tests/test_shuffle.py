"""Building a queue with a shape: smooth transitions, spread artists, wide coverage."""

import pytest
from fastapi.testclient import TestClient

from adder import config, covers, db, library, navidrome, outside, playlists, runtime, shuffle


def track(path, artist, tempo=None, energy=0.5, rank=None, affinity=0.0):
    return shuffle.Track(
        path=path,
        artist=artist,
        tempo=tempo,
        energy=energy,
        last_play_rank=rank,
        hour_affinity=affinity,
    )


# ---------------------------------------------------------------------------
# Tempo
# ---------------------------------------------------------------------------


def test_half_and_double_time_are_the_same_groove():
    """80 next to 160 is not a jump, and treating it as one splits the library."""
    assert shuffle.tempo_distance(80, 160) == 0
    assert shuffle.tempo_distance(160, 80) == 0
    # 140 вполовину — 70, до 90 это 20: ближе, чем 180 до 140.
    assert shuffle.tempo_distance(90, 140) == pytest.approx(20)
    assert shuffle.tempo_distance(85, 160) == shuffle.tempo_distance(160, 85)
    assert shuffle.tempo_distance(100, 104) == pytest.approx(4)


def test_an_unmeasured_track_is_never_excluded_by_the_tempo_filter():
    """It must stay reachable -- the weighting, not the filter, is what demotes it."""
    assert shuffle.tempo_distance(None, 120) == 0
    assert shuffle.tempo_distance(120, None) == 0


def test_an_unknown_transition_is_worth_less_than_a_smooth_one():
    """Treating "no idea" as "perfectly smooth" is what made the feature inert."""
    measured = track("a.m4a", "A", tempo=120)
    same = track("b.m4a", "B", tempo=121)
    unknown = track("c.m4a", "C")

    assert shuffle._transition_weight(measured, unknown) < shuffle._transition_weight(
        measured, same
    )


# ---------------------------------------------------------------------------
# The queue itself -- criteria 24 and 25
# ---------------------------------------------------------------------------


def test_adjacent_tracks_stay_within_the_tempo_threshold():
    """Criterion 24: no more than 12 BPM between neighbours."""
    tracks = [track(f"t{i}.m4a", f"Artist {i}", tempo=90 + i) for i in range(40)]
    tracks += [track(f"f{i}.m4a", f"Other {i}", tempo=160 + i) for i in range(40)]

    queue = shuffle.build_queue(tracks, size=30, seed=7)
    report = shuffle.queue_report(queue)

    assert report["tracks"] == 30
    assert report["measured_transitions"] == 29
    assert report["max_tempo_jump"] <= shuffle.TEMPO_TOLERANCE


def test_the_same_artist_does_not_follow_itself():
    """Criterion 25. Three tracks each by ten artists, thirty in the queue."""
    tracks = [
        track(f"{artist}-{i}.m4a", artist, tempo=100 + i)
        for artist in [f"Artist {n}" for n in range(10)]
        for i in range(3)
    ]

    queue = shuffle.build_queue(tracks, size=30, seed=3)

    assert shuffle.queue_report(queue)["artist_repeats"] == 0


def test_a_library_of_one_artist_still_produces_a_queue():
    """The repeat rule is a weight, not a ban: otherwise this would deadlock."""
    tracks = [track(f"t{i}.m4a", "Only Artist", tempo=100) for i in range(10)]

    queue = shuffle.build_queue(tracks, size=10, seed=1)

    assert len(queue) == 10


def test_recently_played_tracks_come_back_less_often():
    """The other half of the complaint: the same hundred tracks, forever."""
    fresh = [track(f"fresh{i}.m4a", f"A{i}", tempo=100) for i in range(50)]
    stale = [track(f"stale{i}.m4a", f"B{i}", tempo=100, rank=0) for i in range(50)]

    picked_stale = 0
    for seed in range(30):
        queue = shuffle.build_queue(fresh + stale, size=10, seed=seed)
        picked_stale += sum(1 for t in queue if t.path.startswith("stale"))

    # Uniform choice would give about half; the weighting should push this well
    # below that without ever making a track unreachable.
    assert picked_stale < 30 * 10 * 0.35


def test_never_played_tracks_are_reachable():
    tracks = [track(f"t{i}.m4a", f"A{i}", tempo=100) for i in range(20)]
    seen = set()
    for seed in range(40):
        seen.update(t.path for t in shuffle.build_queue(tracks, size=5, seed=seed))
    assert len(seen) == 20


def test_the_hour_shifts_the_odds_when_there_is_a_journal():
    plain = [track(f"p{i}.m4a", f"A{i}", tempo=100) for i in range(20)]
    evening = [track(f"e{i}.m4a", f"B{i}", tempo=100, affinity=1.0) for i in range(20)]

    with_moment = sum(
        sum(1 for t in shuffle.build_queue(plain + evening, size=8, seed=s) if t.path[0] == "e")
        for s in range(25)
    )
    without = sum(
        sum(
            1
            for t in shuffle.build_queue(plain + evening, size=8, seed=s, use_moment=False)
            if t.path[0] == "e"
        )
        for s in range(25)
    )

    assert with_moment > without


def test_an_empty_library_is_an_empty_queue():
    assert shuffle.build_queue([], size=10) == []


def test_the_queue_never_repeats_a_track():
    tracks = [track(f"t{i}.m4a", f"A{i}", tempo=100 + i) for i in range(30)]
    queue = shuffle.build_queue(tracks, size=30, seed=5)
    assert len({t.path for t in queue}) == 30


# ---------------------------------------------------------------------------
# Assembling the inputs
# ---------------------------------------------------------------------------


def test_recency_and_hour_come_out_of_the_journal():
    index = [
        {"path": "a.m4a", "artist": "A"},
        {"path": "b.m4a", "artist": "B"},
        {"path": "c.m4a", "artist": "C"},
    ]
    features = [{"path": "a.m4a", "tempo": 120.0, "energy": 0.4, "brightness": 2000.0}]
    # Newest first, which is what "recently" is measured against.
    plays = [
        {"path": "b.m4a", "hour": 22},
        {"path": "a.m4a", "hour": 9},
        {"path": "b.m4a", "hour": 22},
    ]

    tracks = {t.path: t for t in shuffle.tracks_from_rows(index, features, plays, current_hour=22)}

    assert tracks["a.m4a"].tempo == 120.0
    assert tracks["b.m4a"].last_play_rank == 0  # the most recent play
    assert tracks["a.m4a"].last_play_rank == 1
    assert tracks["c.m4a"].last_play_rank is None  # never played
    assert tracks["b.m4a"].hour_affinity > 0  # both of its plays were at this hour
    assert tracks["a.m4a"].hour_affinity == 0


def test_no_journal_means_no_hour_affinity():
    index = [{"path": "a.m4a", "artist": "A"}]
    tracks = shuffle.tracks_from_rows(index, [], [], current_hour=3)
    assert tracks[0].hour_affinity == 0
    assert tracks[0].last_play_rank is None


def test_recent_skips_penalised():
    """Свежий пропуск прячет трек сильнее, чем такой же двухмесячной давности
    (штраф прощается, adder/taste.py)."""
    now = 1_800_000_000.0
    day = 86400
    index = [
        {"path": "fresh_skip.m4a", "artist": "A"},
        {"path": "old_skip.m4a", "artist": "B"},
        {"path": "untouched.m4a", "artist": "C"},
    ]
    skip = {"skipped": 1, "played_seconds": 5, "duration": 200}
    plays = [
        {"path": "fresh_skip.m4a", "hour": 12, "at": now - 3600, **skip},
        {"path": "old_skip.m4a", "hour": 12, "at": now - 60 * day, **skip},
    ]
    tracks = {
        t.path: t for t in shuffle.tracks_from_rows(index, [], plays, current_hour=12, now=now)
    }

    fresh, old, untouched = (
        shuffle.taste_weight(tracks[p]) for p in ("fresh_skip.m4a", "old_skip.m4a", "untouched.m4a")
    )
    assert fresh < old < untouched

    # And it reaches the queue: a track skipped lately comes up less often,
    # but still comes up.
    pool = [track(f"t{i}.m4a", f"A{i}", tempo=100) for i in range(20)]
    for t in pool[:10]:
        t.taste = 0.2
    picked = {True: 0, False: 0}
    seen = set()
    for use in (True, False):
        for seed in range(30):
            queue = shuffle.build_queue(pool, size=5, seed=seed, use_taste=use)
            picked[use] += sum(1 for t in queue if t.taste < 1)
            seen.update(t.path for t in queue)
    assert picked[True] < picked[False] * 0.6
    assert {t.path for t in pool[:10]} <= seen


def test_finished_lifts_skips_lower_and_the_artist_is_not_blamed():
    """Решение 02.12.2026: дослушал — чаще, пропустил — реже; артисту штраф
    не переносится."""
    now = 1_800_000_000.0
    index = [
        {"path": "liked.m4a", "artist": "Liked"},
        {"path": "bad1.m4a", "artist": "Skipped A Lot"},
        {"path": "bad_new.m4a", "artist": "Skipped a lot"},
        {"path": "half.m4a", "artist": "Half"},
        {"path": "late.m4a", "artist": "Late"},
    ]
    skip = {"skipped": 1, "played_seconds": 4, "duration": 180, "at": now - 600}
    plays = [
        {
            "path": "liked.m4a",
            "hour": 9,
            "skipped": 0,
            "played_seconds": 175,
            "duration": 180,
            "at": now - 600,
        },
        {"path": "bad1.m4a", "hour": 9, **skip},
        {"path": "bad1.m4a", "hour": 9, **skip},
        # Stopped at a third: a mild penalty, not «heard through».
        {
            "path": "half.m4a",
            "hour": 9,
            "skipped": 0,
            "played_seconds": 60,
            "duration": 180,
            "at": now - 600,
        },
        # Stopped near the end: the weakest penalty.
        {
            "path": "late.m4a",
            "hour": 9,
            "skipped": 0,
            "played_seconds": 150,
            "duration": 180,
            "at": now - 600,
        },
    ]
    tracks = {
        t.path: t for t in shuffle.tracks_from_rows(index, [], plays, current_hour=9, now=now)
    }
    weight = {p: shuffle.taste_weight(t) for p, t in tracks.items()}

    assert weight["liked.m4a"] > 1.0
    assert weight["bad1.m4a"] < weight["half.m4a"] < weight["late.m4a"] < 1.0
    assert weight["bad_new.m4a"] == 1.0


def test_removed_from_the_queue_is_penalised():
    now = 1_800_000_000.0
    index = [{"path": "a.m4a", "artist": "A"}, {"path": "b.m4a", "artist": "B"}]
    tracks = {
        t.path: t
        for t in shuffle.tracks_from_rows(
            index, [], [], current_hour=3, removals=[{"path": "a.m4a", "at": now - 60}], now=now
        )
    }
    assert tracks["a.m4a"].taste < 1.0
    assert tracks["b.m4a"].taste == 1.0


def test_no_skip_columns_means_neutral_taste():
    """Old callers pass plays with only path and hour: taste must not move anything."""
    index = [{"path": "a.m4a", "artist": "A"}, {"path": "b.m4a", "artist": "B"}]
    plays = [{"path": "a.m4a", "hour": 3}, {"path": "b.m4a", "hour": 3}]
    for t in shuffle.tracks_from_rows(index, [], plays, current_hour=3):
        assert shuffle.taste_weight(t) == 1.0


def test_heard_through_needs_a_known_length():
    for duration in (None, 0, 0.0):
        assert not shuffle._heard_through({"played_seconds": 200, "duration": duration})
    assert not shuffle._heard_through({"played_seconds": None, "duration": 200})
    assert shuffle._heard_through({"played_seconds": 181, "duration": 200})


def _backtest_module():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "backtest_shuffle", Path(__file__).parent.parent / "scripts" / "backtest_shuffle.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _synthetic_journal(plays=320, seed=7):
    """A listener who skips two artists, keeps two, and is lukewarm on the rest.

    Made up on purpose: the real journal stays out of a public repository.
    """
    import random

    rng = random.Random(seed)
    index = [{"path": f"{a}/{i}.m4a", "artist": f"Artist {a}"} for a in range(6) for i in range(10)]
    features = [
        {"path": row["path"], "tempo": 100.0 + (n % 7), "energy": 0.5}
        for n, row in enumerate(index)
    ]
    skip_odds = {0: 0.9, 1: 0.85, 2: 0.1, 3: 0.15, 4: 0.5, 5: 0.5}
    journal = []
    for _ in range(plays):
        row = rng.choice(index)
        artist = int(row["path"].split("/")[0])
        skipped = rng.random() < skip_odds[artist]
        journal.append(
            {
                "path": row["path"],
                "at": 1_800_000_000 + 600 * len(journal),
                "hour": 20,
                "skipped": int(skipped),
                "played_seconds": 6.0 if skipped else 200.0,
                "duration": 200.0,
            }
        )
    return index, features, journal


def test_backtest_new_scoring_ranks_skips_lower():
    backtest = _backtest_module()
    index, features, journal = _synthetic_journal()
    half = len(journal) // 2

    old = backtest.evaluate(index, features, journal, half, use_taste=False)
    new = backtest.evaluate(index, features, journal, half)

    assert new["n_skipped"] and new["n_heard"]
    assert new["skipped"] < old["skipped"]
    assert new["heard"] > old["heard"]
    assert new["gap"] > old["gap"]


def test_backtest_gain_has_an_interval_above_zero_when_taste_helps():
    backtest = _backtest_module()
    index, features, journal = _synthetic_journal()
    gain = backtest.compare(index, features, journal, len(journal) // 2, resamples=300)
    assert gain["n"] > 50
    low, high = gain["ci95"]
    assert 0 < low <= gain["gain"] <= high


def test_backtest_a_long_pause_starts_a_new_session():
    """After half an hour the queue does not continue the track before it:
    the first track is then weighed on its own."""
    backtest = _backtest_module()
    index = [{"path": f"{i}.m4a", "artist": f"A{i}"} for i in range(3)]
    features = [{"path": "0.m4a", "tempo": 100.0}, {"path": "1.m4a", "tempo": 160.0}]
    play = {"hour": 9, "skipped": 0, "played_seconds": 200, "duration": 200}
    near = [{**play, "path": "0.m4a", "at": 0}, {**play, "path": "1.m4a", "at": 300}]
    far = [{**play, "path": "0.m4a", "at": 0}, {**play, "path": "1.m4a", "at": 7200}]
    ranks = {
        name: list(backtest._ranks(index, features, plays, 1, 2, False))[0][2]
        for name, plays in (("near", near), ("far", far))
    }
    # 160 after 100 is a jump; alone it is just a measured track.
    assert ranks["far"] > ranks["near"]


def test_backtest_percentile_splits_ties():
    backtest = _backtest_module()
    assert backtest._percentile([1.0, 2.0, 3.0], 3.0) == 1.0
    assert backtest._percentile([1.0, 2.0, 3.0], 1.0) == 0.0
    assert backtest._percentile([1.0, 1.0, 1.0], 1.0) == 0.5


# ---------------------------------------------------------------------------
# Подборка как костяк очереди
# ---------------------------------------------------------------------------


def _library_of(core_count=10, outside_count=90):
    """Маленькая подборка внутри большой фонотеки — как в жизни."""
    core = [track(f"core/{i}.m4a", f"Своё {i}", tempo=120 + (i % 5)) for i in range(core_count)]
    rest = [track(f"rest/{i}.m4a", f"Чужое {i}", tempo=118 + (i % 9)) for i in range(outside_count)]
    return core, rest


def test_a_playlist_stays_the_backbone_of_its_own_queue():
    """Это перемешивание подборки, а не подмена её фонотекой."""
    core, rest = _library_of(core_count=40)
    core_paths = {t.path for t in core}

    queue = shuffle.build_queue(core + rest, size=30, seed=1, core=core_paths)

    outside = [t for t in queue if t.path not in core_paths]
    assert len(queue) == 30
    # Треть — это задумано; допуск на случайность, а не на «как получится».
    assert 5 <= len(outside) <= 14


def test_the_queue_opens_with_a_track_from_the_playlist():
    """Нажал «перемешать» на подборке — первым играет своё."""
    core, rest = _library_of()
    core_paths = {t.path for t in core}

    for seed in range(10):
        queue = shuffle.build_queue(core + rest, size=20, seed=seed, core=core_paths)
        assert queue[0].path in core_paths


def test_outside_tracks_are_spread_through_the_queue_not_stacked_at_the_front():
    """Иначе это две очереди подряд, а не одна перемешанная."""
    core, rest = _library_of(core_count=40)
    core_paths = {t.path for t in core}

    queue = shuffle.build_queue(core + rest, size=30, seed=3, core=core_paths)
    positions = [i for i, t in enumerate(queue) if t.path not in core_paths]

    assert positions, "хоть что-то со стороны должно попасть"
    # Последний чужой трек стоит дальше середины: бюджет не выгорает в начале.
    assert max(positions) > len(queue) / 2


def test_a_playlist_shorter_than_the_queue_is_filled_from_the_library():
    """Пять треков в подборке и очередь на тридцать — остальное берём из фонотеки."""
    core, rest = _library_of(core_count=5)
    core_paths = {t.path for t in core}

    queue = shuffle.build_queue(core + rest, size=30, seed=2, core=core_paths)

    assert len(queue) == 30
    assert sum(1 for t in queue if t.path in core_paths) == 5


def test_without_a_playlist_nothing_changes():
    """Перемешивание всей фонотеки осталось прежним."""
    core, rest = _library_of()
    assert shuffle.build_queue(core + rest, size=15, seed=7) == shuffle.build_queue(
        core + rest, size=15, seed=7, core=None
    )


def test_outside_tracks_follow_the_same_tempo_rule():
    """«Подходят» — это то же правило смежности, а не просто «не из подборки»."""
    core = [track(f"core/{i}.m4a", f"Своё {i}", tempo=120) for i in range(10)]
    near = [track(f"near/{i}.m4a", f"Рядом {i}", tempo=124) for i in range(40)]
    far = [track(f"far/{i}.m4a", f"Далеко {i}", tempo=175) for i in range(40)]
    core_paths = {t.path for t in core}

    queue = shuffle.build_queue(core + near + far, size=30, seed=4, core=core_paths)

    assert not [t for t in queue if t.path.startswith("far/")]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    monkeypatch.setattr(config, "LIBRARY", tmp_path / "library")
    monkeypatch.setattr(runtime, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(runtime, "TMP_DIR", tmp_path / "tmp")
    monkeypatch.setattr(runtime, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(playlists, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(covers, "COVERS_DIR", tmp_path / "covers")
    monkeypatch.setattr(navidrome, "configured", lambda: False)
    config.LIBRARY.mkdir(parents=True)
    monkeypatch.setattr(
        library,
        "library_index",
        lambda: [
            {"path": f"A{i}/Singles/t{i}.m4a", "artist": f"A{i}", "title": f"T{i}", "duration": 180}
            for i in range(20)
        ],
    )

    from adder import app as app_module

    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-secret"})
        yield test_client


def test_shuffle_endpoint_returns_a_queue_and_its_numbers(client):
    body = client.get("/api/shuffle", params={"size": 10}).json()

    assert len(body["queue"]) == 10
    assert body["report"]["tracks"] == 10
    assert body["total"] == 20
    assert body["analysed"] == 0  # nothing measured yet in this fixture


def test_plain_mode_is_available_for_comparison(client):
    body = client.get("/api/shuffle", params={"size": 5, "mode": "plain"}).json()
    assert body["mode"] == "plain"
    assert len(body["queue"]) == 5


def test_mixing_in_is_off_until_switched_on_and_is_stored(client, monkeypatch):
    """«Подмешивать новое» (разбор 19.11.2026): по умолчанию выключено, и
    умное перемешивание подборки не берёт ни нового, ни своего со стороны."""
    assert client.get("/api/settings").json()["outside_mix"] == "off"
    (config.LIBRARY / "Вечер.m3u").write_text(
        "\n".join(f"A{i}/Singles/t{i}.m4a" for i in range(4)), encoding="utf-8"
    )
    asked = []
    monkeypatch.setattr(outside, "candidates", lambda *a, **k: asked.append(a) or [])
    body = client.get("/api/shuffle", params={"size": 12, "playlist": "Вечер"}).json()
    assert {item["path"] for item in body["queue"]} == {f"A{i}/Singles/t{i}.m4a" for i in range(4)}
    assert body["outside"] == 0
    # Набор (альбом, выдача) — так же.
    body = client.post(
        "/api/shuffle/smart", json={"paths": ["A1/Singles/t1.m4a", "A2/Singles/t2.m4a"]}
    ).json()
    assert {item["path"] for item in body["queue"]} == {"A1/Singles/t1.m4a", "A2/Singles/t2.m4a"}
    assert asked == []  # Deezer даже не спрашивали

    assert client.put("/api/settings", json={"outside_mix": "few"}).json()["outside_mix"] == "few"
    assert client.get("/api/settings").json()["outside_mix"] == "few"
    client.get("/api/shuffle", params={"size": 12, "playlist": "Вечер"})
    assert asked and asked[-1][2] == 2  # 12 / 6
    assert client.put("/api/settings", json={"outside_mix": "all"}).status_code == 422
    assert client.get("/api/settings").json()["outside_mix"] == "few"


def test_shuffling_a_playlist_mixes_in_tracks_it_does_not_contain(client):
    """Главное, ради чего это делалось: очередь шире подборки — если подмес включён."""
    client.put("/api/settings", json={"outside_mix": "on"})
    (config.LIBRARY / "Вечер.m3u").write_text(
        "\n".join(f"A{i}/Singles/t{i}.m4a" for i in range(4)), encoding="utf-8"
    )

    body = client.get("/api/shuffle", params={"size": 12, "playlist": "Вечер"}).json()

    assert body["playlist"] == "Вечер"
    assert body["core"] == 4
    assert body["outside"] > 0
    assert len(body["queue"]) == 12
    # В очереди видно, что пришло со стороны.
    assert any(item["outside"] for item in body["queue"])
    assert not body["queue"][0]["outside"]


def test_shuffling_a_playlist_that_is_not_there_is_a_404(client):
    assert client.get("/api/shuffle", params={"playlist": "Нет такой"}).status_code == 404


def test_plain_mode_of_a_playlist_stays_inside_it(client):
    """Ровное перемешивание — то, с чем сравнивают; подмешивать в него нечего."""
    (config.LIBRARY / "Вечер.m3u").write_text(
        "\n".join(f"A{i}/Singles/t{i}.m4a" for i in range(4)), encoding="utf-8"
    )

    body = client.get(
        "/api/shuffle", params={"size": 12, "mode": "plain", "playlist": "Вечер"}
    ).json()

    assert len(body["queue"]) == 4
    assert body["outside"] == 0


@pytest.fixture()
def sound(monkeypatch):
    """Слепое сравнение с 19.11.2026 — новое умное против старого, и без
    звучания оно не начинается. Здесь проверяется сама механика сравнения:
    «новая» сторона — та же сборка по темпу с другим зерном."""
    from adder import app as app_module
    from adder import sonic

    monkeypatch.setattr(
        app_module, "_sonic_space", lambda pool, force=False: object() if force else None
    )
    monkeypatch.setattr(app_module, "_sonic_lessons", lambda space: sonic.Lessons())
    monkeypatch.setattr(
        sonic,
        "build_session",
        lambda pool, space, meta, size=50, seed=None, **kw: shuffle.build_queue(
            pool, size=size, seed=7
        ),
    )


def test_a_blind_trial_does_not_leak_which_side_is_which(client, sound):
    body = client.post("/api/shuffle/blind", params={"size": 6}).json()

    assert set(body) == {"trial", "A", "B"}
    assert "smart" not in str(body).lower()
    assert "sonic" not in str(body).lower()
    assert len(body["A"]) == 6 and len(body["B"]) == 6


def test_a_blind_trial_records_one_answer(client, sound):
    trial = client.post("/api/shuffle/blind", params={"size": 4}).json()["trial"]

    assert client.post(f"/api/shuffle/blind/{trial}", json={"choice": "A"}).status_code == 200
    # A second answer to the same trial would be a second vote for one listen.
    assert client.post(f"/api/shuffle/blind/{trial}", json={"choice": "B"}).status_code == 409
    assert client.post(f"/api/shuffle/blind/{trial}", json={"choice": "C"}).status_code == 400


def test_blind_plays_keep_their_label_and_skips_reach_the_queue(client, sound):
    """A blind queue's plays are neither smart nor plain in the journal, and a
    skip is read back by the queue builder (plan 4c.4)."""
    from adder import app as app_module

    path = client.post("/api/shuffle/blind", params={"size": 4}).json()["A"][0]["path"]
    response = client.post(
        "/api/plays",
        json={"path": path, "played_seconds": 3, "duration": 180, "skipped": True, "mode": "blind"},
    )
    assert response.status_code == 200
    assert db.db_query("SELECT mode FROM plays WHERE path = ?", (path,))[0]["mode"] == "blind"

    tracks = {t.path: t for t in app_module._shuffle_tracks()}
    assert shuffle.taste_weight(tracks[path]) < 1.0


def test_blind_results_apply_the_stated_threshold(client, monkeypatch, sound):
    """Criterion 27: the smart queue chosen in at least 7 of 10."""
    for _ in range(10):
        trial = client.post("/api/shuffle/blind", params={"size": 4}).json()
        side = db.db_query("SELECT smart_side FROM blind_trials WHERE id = ?", (trial["trial"],))[
            0
        ]["smart_side"]
        client.post(f"/api/shuffle/blind/{trial['trial']}", json={"choice": side})

    results = client.get("/api/shuffle/blind/results").json()
    assert results["decided"] == 10
    assert results["smart_chosen"] == 10
    assert results["passes"] is True


def test_an_unmeasured_queue_reports_no_jump_rather_than_a_zero_one():
    """0.0 would read as "perfectly smooth"; the truth is "nothing to compare"."""
    tracks = [track(f"t{i}.m4a", f"A{i}") for i in range(5)]

    report = shuffle.queue_report(shuffle.build_queue(tracks, size=5, seed=1))

    assert report["max_tempo_jump"] is None
    assert report["measured_transitions"] == 0


def test_measured_tracks_are_over_represented_but_do_not_take_over():
    """The balance the design is actually after, before the analyser has finished.

    Measured tracks should appear far more often than their share, because they
    are the ones the queue can be steered by -- otherwise the smart shuffle is
    the plain shuffle until an hour of CPU has run. They should not crowd the
    rest out either: covering the shelf is the other half of the complaint, and
    a track cannot be discovered while it is waiting to be measured.

    Twenty measured out of two hundred is a tenth of the library, so uniform
    choice would give about twenty of the two hundred picks below.
    """
    measured = [track(f"m{i}.m4a", f"M{i}", tempo=100 + (i % 5)) for i in range(20)]
    unmeasured = [track(f"u{i}.m4a", f"U{i}") for i in range(180)]

    picked = sum(
        sum(1 for t in shuffle.build_queue(measured + unmeasured, size=10, seed=s) if t.tempo)
        for s in range(20)
    )

    assert picked > 40, "measured tracks are not favoured enough to steer the queue"
    assert picked < 150, "measured tracks are crowding out everything unheard"


def test_an_unmeasured_track_is_still_reachable():
    """A preference, not a filter: coverage still matters for what has no tempo."""
    measured = [track(f"m{i}.m4a", f"M{i}", tempo=100) for i in range(5)]
    unmeasured = [track(f"u{i}.m4a", f"U{i}") for i in range(5)]

    seen = set()
    for seed in range(40):
        seen.update(t.path for t in shuffle.build_queue(measured + unmeasured, size=6, seed=seed))

    assert any(p.startswith("u") for p in seen)
