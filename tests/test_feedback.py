"""Штрафы и поощрения (adder/taste.py), колода с вкусом, свежее новое со
стороны и журнал всех действий (adder/journal.py) — работа 02.12.2026."""

import logging
import random
import time

import pytest
from fastapi.testclient import TestClient

from adder import config, db, deck, journal, library, navidrome, outside, runtime, taste

DAY = 86400.0
ROWS = [
    {"path": f"A{a}/t{i}.m4a", "artist": f"Artist {a}", "album": ""}
    for a in range(10)
    for i in range(8)
]
META = {r["path"]: r for r in ROWS}
AUTH = {"Authorization": "Bearer test-secret"}
# conftest подменяет подбор нового пустым — настоящий берём при импорте.
REAL_CANDIDATES = outside.candidates


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    monkeypatch.setattr(navidrome, "configured", lambda: False)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    library.invalidate_library_index()
    monkeypatch.setattr(library, "library_index", lambda: [dict(r) for r in ROWS])
    from adder import app as app_module

    monkeypatch.setattr(app_module, "PLAYS_PER_MINUTE", 10**6)
    app_module._PLAYS_WINDOW.clear()
    deck.forget_leases()
    with TestClient(app_module.app) as test_client:
        test_client.headers.update(AUTH)
        yield test_client
    deck.forget_leases()


# ---------------------------------------------------------------------------
# Вес событий


def test_weights_follow_the_owners_rules():
    assert taste.play_weight(175, 180) == taste.FINISHED
    assert taste.play_weight(5, 180, True) == taste.EARLY_SKIP
    # Короче 30 с — пропуск, даже без флага (выбрали другой трек в списке).
    assert taste.play_weight(12, 180, False) == taste.EARLY_SKIP
    assert taste.play_weight(60, 180) == taste.MID_SKIP
    assert taste.play_weight(150, 180) == taste.LATE_SKIP
    # Короткий трек, дослушанный целиком, — не пропуск.
    assert taste.play_weight(20, 21) == taste.FINISHED
    assert taste.EARLY_SKIP < taste.REMOVED < taste.MID_SKIP < taste.LATE_SKIP < 0 < taste.FINISHED


def test_a_penalty_is_mostly_forgiven_in_two_months():
    assert taste.decay(0) == 1.0
    assert 0.1 < taste.decay(60 * DAY) < 0.15
    now = 1_800_000_000.0
    old = {"path": "x", "played_seconds": 3, "duration": 180, "skipped": 1}
    assert taste.scores([{**old, "at": now - (taste.WINDOW_DAYS + 1) * DAY}], now=now) == {}
    # Из будущего (часы устройства) — не в счёт.
    assert taste.scores([{**old, "at": now + 3600}], now=now) == {}


def test_played_at_text_is_read_when_there_is_no_heard_at():
    now = time.time()
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 3600))
    got = taste.scores(
        [{"path": "x", "played_at": when, "played_seconds": 3, "duration": 180}], now=now
    )
    assert got["x"] < -0.9


def test_multiplier_punishes_hard_and_rewards_gently():
    assert taste.multiplier(0) == 1.0
    assert taste.multiplier(-1) < 0.55
    assert taste.multiplier(-100) == taste.FLOOR
    assert 1.0 < taste.multiplier(1) < taste.multiplier(5) < taste.BONUS_MAX
    assert taste.multiplier(1000) <= taste.BONUS_MAX


# ---------------------------------------------------------------------------
# Колода обычного перемешивания


def test_liked_tracks_come_early_in_the_round_and_skipped_late():
    paths = [r["path"] for r in ROWS]
    liked = set(paths[::10])
    skipped = set(paths[5::10])

    def weight(path):
        return 1.8 if path in liked else 0.15 if path in skipped else 1.0

    places = {"liked": 0.0, "skipped": 0.0, "other": 0.0}
    rounds = 30
    for seed in range(rounds):
        order = deck.build(paths, META, random.Random(seed), weight=weight)
        assert sorted(order) == sorted(paths)
        for i, path in enumerate(order):
            group = "liked" if path in liked else "skipped" if path in skipped else "other"
            places[group] += i / len(order)
    liked_mean = places["liked"] / (rounds * len(liked))
    skipped_mean = places["skipped"] / (rounds * len(skipped))
    other_mean = places["other"] / (rounds * (len(paths) - len(liked) - len(skipped)))
    assert liked_mean < other_mean - 0.08
    assert skipped_mean > other_mean + 0.2


def test_taste_does_not_bring_one_artist_together():
    """Перестановка по вкусу идёт до раздвижки артистов: шаг держится."""
    paths = [r["path"] for r in ROWS]
    gaps = deck._gaps(paths, META)

    def weight(path):
        return 3.0 if path.startswith("A1/") else 0.05 if path.startswith("A2/") else 1.0

    for seed in range(20):
        order = deck.build(paths, META, random.Random(seed), weight=weight)
        last: dict[str, int] = {}
        for i, path in enumerate(order):
            name = deck.artists_of(META[path])[0]
            if name in last:
                assert i - last[name] >= gaps[name], (seed, name)
            last[name] = i


def test_neutral_weight_keeps_the_old_deck():
    paths = [r["path"] for r in ROWS]
    plain = deck.build(paths, META, random.Random(3))
    # Тот же генератор, но вкус всем 1: порядок не меняется (только лишние числа).
    neutral = deck.build(paths, META, random.Random(3), weight=lambda p: 1.0)
    assert sorted(neutral) == sorted(plain)
    moved = sum(1 for a, b in zip(plain, neutral, strict=True) if a != b)
    assert moved <= len(paths) // 4


def test_removed_from_the_queue_is_penalised_and_goes_to_the_end_of_the_round(client):
    first = client.post("/api/deck/take", json={"device": "laptop"}).json()
    target = first["order"][1]
    r = client.post(
        "/api/feedback",
        json={"path": target, "kind": "removed", "mode": "plain", "deck": first["key"]},
    )
    assert r.status_code == 200 and r.json()["deck_moved"] is True
    again = client.post("/api/deck/take", json={"device": "laptop"}).json()["order"]
    assert again.index(target) >= len(again) // 2 - 1
    assert db.db_query("SELECT path, mode FROM queue_removals") == [
        {"path": target, "mode": "plain"}
    ]
    assert taste.current_multipliers()[target] < 1.0
    # Второй раз за круг — уже «сыгран»: в этом круге не нужен.
    client.post("/api/feedback", json={"path": target, "kind": "removed", "deck": first["key"]})
    assert target not in client.post("/api/deck/take", json={"device": "laptop"}).json()["order"]


def test_feedback_needs_the_token_and_a_known_kind(client):
    assert client.post(
        "/api/feedback", json={"path": "x", "kind": "removed"}, headers={"Authorization": ""}
    ).status_code in (401, 403)
    assert client.post("/api/feedback", json={"path": "x", "kind": "loved"}).status_code == 422


def test_skips_reach_the_smart_queue_weights(client):
    from adder import app as app_module

    path = ROWS[0]["path"]
    client.post(
        "/api/plays",
        json={
            "path": path,
            "played_seconds": 4,
            "duration": 180,
            "skipped": True,
            "mode": "manual",
        },
    )
    tracks = {t.path: t for t in app_module._shuffle_tracks()}
    assert tracks[path].taste < 1.0
    assert tracks[ROWS[1]["path"]].taste == 1.0


# ---------------------------------------------------------------------------
# Новое со стороны: каждый раз свежее


def _outside_world(monkeypatch, titles):
    from adder import similar

    monkeypatch.setattr(similar, "similar_artists", lambda name, cache, limit=12: [])
    monkeypatch.setattr(
        similar,
        "top_tracks",
        lambda name, cache, limit=5: [
            {"artist": "Stranger", "title": t, "duration": 180} for t in titles[:limit]
        ],
    )


def _offer(want=3):
    return REAL_CANDIDATES(["Seed"], set(), want, budget=5, fresh=True)


def test_shown_new_tracks_rest_and_the_unseen_come_first(monkeypatch):
    db.db_init()
    titles = [f"Song {i}" for i in range(10)]
    _outside_world(monkeypatch, titles)
    first = [c["key"] for c in _offer()]
    assert len(first) == 3
    outside.mark_shown(first)
    second = [c["key"] for c in _offer()]
    # Показанное за последние дни не предлагается — каждый раз свежее.
    assert not set(first) & set(second)
    # Через неделю показанное снова можно, но непоказанное — первым.
    outside.mark_shown(second, now=time.time())
    old = time.time() - 8 * DAY
    db.db_exec("UPDATE outside_shown SET last_at = ? WHERE key IN (?, ?, ?)", (old, *first))
    third = [c["key"] for c in _offer(4)]
    unseen = {outside.key_for("Stranger", t) for t in titles} - set(first) - set(second)
    assert set(third[: len(unseen)]) <= unseen


def test_an_early_skipped_or_removed_new_track_rests_for_two_months(monkeypatch):
    db.db_init()
    titles = [f"Song {i}" for i in range(4)]
    _outside_world(monkeypatch, titles)
    skipped = outside.key_for("Stranger", "Song 0")
    removed = outside.key_for("Stranger", "Song 1")
    now = time.time()
    db.db_exec(
        "INSERT INTO outside_plays(key, artist, title, played_at, played_seconds, duration, "
        "skipped, heard_at) VALUES (?, 'Stranger', 'Song 0', '2026-12-01 20:00:00', 4, 180, 1, ?)",
        (skipped, now - 30 * DAY),
    )
    taste.record_removed(outside.PREFIX + removed, "smart", at=now - 50 * DAY)
    offered = {c["key"] for c in _offer(4)}
    assert skipped not in offered and removed not in offered
    assert len(offered) == 2


def test_without_fresh_nothing_changes(monkeypatch):
    """Подборка недели и «Похожие» зовут без fresh — им показанное не мешает."""
    db.db_init()
    _outside_world(monkeypatch, ["Song 0"])
    key = outside.key_for("Stranger", "Song 0")
    outside.mark_shown([key])
    assert [c["key"] for c in REAL_CANDIDATES(["Seed"], set(), 1, budget=5)] == [key]


# ---------------------------------------------------------------------------
# Журнал всех действий


def test_requests_are_journaled_without_the_link_signature(client):
    client.get("/api/stream?path=A0%2Ft0.m4a&exp=1&sig=deadbeef", headers={"X-Device": "dev-1"})
    client.get("/api/playlists", headers={"X-Device": "dev-1"})
    events = journal.query(src=["http"])
    stream = [e for e in events if e["action"] == "GET /api/stream"]
    assert stream, events
    assert stream[0]["track"] == "A0/t0.m4a"
    assert "deadbeef" not in (stream[0]["detail"] or "")
    assert stream[0]["device"] == "dev-1"
    assert any(e["action"] == "GET /api/playlists" and e["ms"] is not None for e in events)


def test_page_events_land_in_the_journal(client):
    now_ms = time.time() * 1000
    r = client.post(
        "/api/events",
        json={
            "events": [
                {"t": now_ms, "a": "click", "d": {"id": "playerNext"}},
                {"t": now_ms + 5, "a": "player:next", "p": "A0/t1.m4a", "d": {"why": "next"}},
            ]
        },
        headers={"X-Device": "dev-2"},
    )
    assert r.status_code == 200 and r.json()["n"] == 2
    got = client.get("/api/events", params={"src": "ui"}).json()["events"]
    assert [e["action"] for e in got] == ["click", "player:next"]
    assert got[1]["track"] == "A0/t1.m4a" and got[1]["device"] == "dev-2"
    # Сама отправка журнала в журнал не пишется.
    assert not [e for e in journal.query(src=["http"]) if e["action"] == "POST /api/events"]


def test_a_page_event_sent_twice_is_written_once(client):
    """Страница досылает сохранённое после перезагрузки — повтор по номеру не пишется."""
    now_ms = time.time() * 1000
    body = {
        "events": [
            {"t": now_ms, "a": "click", "i": "run1.1"},
            {"t": now_ms, "a": "key", "i": "run1.2"},
        ]
    }
    for _ in range(2):
        r = client.post("/api/events", json=body, headers={"X-Device": "dev-3"})
        assert r.status_code == 200
    got = client.get("/api/events", params={"src": "ui", "device": "dev-3"}).json()["events"]
    assert [e["action"] for e in got] == ["click", "key"]


def test_a_failed_write_keeps_the_batch(monkeypatch):
    journal.record("ui", "kept")

    def broken():
        raise OSError("disk")

    real = journal._connect
    monkeypatch.setattr(journal, "_connect", broken)
    assert journal.flush() == 0
    # Не monkeypatch.undo(): он откатил бы и подмену пути журнала из conftest.
    monkeypatch.setattr(journal, "_connect", real)
    assert [e["action"] for e in journal.query()] == ["kept"]


def test_page_events_need_the_token(client):
    r = client.post("/api/events", json={"events": []}, headers={"Authorization": ""})
    assert r.status_code in (401, 403)


def test_service_messages_are_journaled(client):
    logging.getLogger("adder.test").warning("Что-то случилось", extra={"task_id": "t-1"})
    got = journal.query(src=["log"], text="Что-то случилось")
    assert got and got[0]["level"] == "WARNING" and "[t-1]" in got[0]["detail"]


def test_old_events_are_pruned(monkeypatch):
    journal.record("ui", "old", ts=time.time() - (journal.KEEP_DAYS + 1) * DAY)
    journal.record("ui", "new")
    monkeypatch.setattr(journal, "_last_prune", 0.0)
    journal.flush()
    assert [e["action"] for e in journal.query()] == ["new"]


def test_a_test_never_writes_the_real_journal(monkeypatch):
    monkeypatch.setattr(runtime, "JOURNAL_PATH", journal._REAL_PATH)
    journal.record("ui", "leak")
    assert journal.flush() == 0
