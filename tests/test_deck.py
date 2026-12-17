"""Колода обычного перемешивания (adder/deck.py, /api/deck/*, разбор 19.11.2026)."""

import random
import threading
import time

import pytest
from fastapi.testclient import TestClient

from adder import config, db, deck, library


def _rows(artists: int = 12, per: int = 10, collabs: int = 6) -> list[dict]:
    rows = []
    for a in range(artists):
        for t in range(per):
            rows.append(
                {
                    "path": f"A{a:02}/t{t:02}.m4a",
                    "artist": f"Артист {a}",
                    "album": f"Альбом {a}-{t % 3}",
                    "title": f"{a}-{t}",
                    "duration": 180.0,
                }
            )
    # Совместные: второй артист должен сторожиться так же, как первый.
    for c in range(collabs):
        rows.append(
            {
                "path": f"F/feat{c}.m4a",
                "artist": f"Артист {c} • Артист {c + 1}",
                "album": "",
                "title": f"feat {c}",
                "duration": 180.0,
            }
        )
    return rows


ROWS = _rows()
META = {r["path"]: r for r in ROWS}


@pytest.fixture(autouse=True)
def _fresh_db():
    db.db_init()
    deck.forget_leases()
    yield
    deck.forget_leases()


def _distances(order: list[str]) -> dict[str, int]:
    last: dict[str, int] = {}
    closest: dict[str, int] = {}
    for i, path in enumerate(order):
        for name in deck.artists_of(META[path]):
            if name in last:
                closest[name] = min(closest.get(name, 10**9), i - last[name])
            last[name] = i
    return closest


# ---------------------------------------------------------------------------
# Сборка


def test_one_artist_never_lands_closer_than_its_gap():
    """У каждого артиста ~10 треков из 126: равномерный шаг ~12, держим ≥ 6
    (половина шага), совместные треки — для обоих артистов."""
    paths = [r["path"] for r in ROWS]
    gaps = deck._gaps(paths, META)
    for seed in range(40):
        order = deck.build(paths, META, random.Random(seed))
        assert sorted(order) == sorted(paths)
        for name, distance in _distances(order).items():
            assert distance >= gaps[name], (seed, name, distance)


def test_plain_random_order_would_fail_the_same_check():
    """Проверка выше что-то значит: обычная тасовка её не проходит."""
    paths = [r["path"] for r in ROWS]
    gaps = deck._gaps(paths, META)
    failures = 0
    for seed in range(40):
        order = list(paths)
        random.Random(seed).shuffle(order)
        if any(d < gaps[n] for n, d in _distances(order).items()):
            failures += 1
    assert failures >= 35


def test_the_tail_of_the_old_deck_stays_out_of_the_head_of_the_new():
    paths = [f"x/{i:03}.m4a" for i in range(300)]
    meta = {p: {"artist": f"a{i % 30}", "album": ""} for i, p in enumerate(paths)}
    old = deck.build(paths, meta, random.Random(1))
    tail = old[-100:]
    for seed in range(10):
        new = deck.build(paths, meta, random.Random(seed), avoid=tail)
        assert not set(new[:100]) & set(tail)
        assert sorted(new) == sorted(paths)


def test_a_small_set_keeps_a_third_apart():
    paths = [f"s/{i}.m4a" for i in range(30)]
    meta = {p: {"artist": f"a{i}", "album": ""} for i, p in enumerate(paths)}
    old = deck.build(paths, meta, random.Random(3))
    new = deck.build(paths, meta, random.Random(4), avoid=old[-10:])
    assert not set(new[:10]) & set(old[-10:])


# ---------------------------------------------------------------------------
# Через API


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    library.invalidate_library_index()
    rows = [dict(r) for r in ROWS]
    monkeypatch.setattr(library, "library_index", lambda: [dict(r) for r in rows])

    from adder import app as app_module

    # Здесь целые круги колоды за секунду — предел «60 в минуту» не про это.
    monkeypatch.setattr(app_module, "PLAYS_PER_MINUTE", 10**6)
    app_module._PLAYS_WINDOW.clear()
    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-secret"})
        test_client.rows = rows  # type: ignore[attr-defined]
        yield test_client


def take(client, device="laptop", playlist="", paths=None):
    body = {"device": device, "playlist": playlist}
    if paths is not None:
        body["paths"] = paths
    r = client.post("/api/deck/take", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def play(client, path, *, deck_tag=None, skipped=False, seconds=170.0, heard_at=None):
    body = {
        "path": path,
        "played_seconds": 5.0 if skipped else seconds,
        "duration": 180.0,
        "skipped": skipped,
        "mode": "plain",
        "shuffled": True,
        "heard_at": heard_at
        if heard_at is not None
        else time.time() - (5.0 if skipped else seconds),
    }
    if deck_tag:
        body["deck"] = deck_tag
    r = client.post("/api/plays", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_the_cursor_moves_with_plays_not_with_taking(client):
    first = take(client)
    assert first["round"] == 1
    assert sorted(first["order"]) == sorted(r["path"] for r in ROWS)
    # Взять ещё раз, ничего не сыграв, — та же колода с того же места.
    again = take(client)
    assert again["order"] == first["order"]
    tag = {"key": first["key"], "round": first["round"]}
    for path in first["order"][:5]:
        play(client, path, deck_tag=tag)
    after = take(client)
    assert after["order"] == first["order"][5:]
    assert after["left"] == len(ROWS) - 5


def test_a_new_session_after_a_restart_continues_from_the_cursor(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    for path in first["order"][:7]:
        play(client, path, deck_tag=tag)
    # Перезапуск службы: память (бронь) пропадает, база остаётся.
    deck.forget_leases()
    from adder import app as app_module

    with TestClient(app_module.app) as second:
        second.headers.update({"Authorization": "Bearer test-secret"})
        resumed = take(second, device="phone")
    assert resumed["order"] == first["order"][7:]
    assert resumed["round"] == 1


def test_two_devices_take_from_one_deck_without_playing_the_same(client):
    laptop = take(client, device="laptop")
    phone = take(client, device="phone")
    held = set(laptop["order"][: deck.LEASE_SIZE])
    assert not held & set(phone["order"][: deck.LEASE_SIZE])
    assert phone["order"] == [p for p in laptop["order"] if p not in held]
    # Телефон сыграл своё — ноутбук при сверке это видит.
    tag = {"key": phone["key"], "round": 1}
    for path in phone["order"][:3]:
        play(client, path, deck_tag=tag)
    again = take(client, device="laptop")
    assert not set(phone["order"][:3]) & set(again["order"])
    # Бронь истекла — занятое снова выдаётся другим.
    deck.forget_leases()
    assert (
        take(client, device="phone")["order"][: deck.LEASE_SIZE]
        == again["order"][: deck.LEASE_SIZE]
    )


def test_plays_heard_without_network_count_when_they_arrive(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    played_long_ago = time.time() - 3 * 3600
    # Ушли из очереди без сети через три часа — засчитываются по heard_at.
    for i, path in enumerate(first["order"][:4]):
        play(client, path, deck_tag=tag, heard_at=played_long_ago + i * 200)
    assert take(client)["order"] == first["order"][4:]


def test_a_late_play_from_the_previous_round_does_not_touch_the_new_one(client):
    first = take(client)
    key = first["key"]
    for path in first["order"]:
        play(client, path, deck_tag={"key": key, "round": 1})
    second = take(client)
    assert second["round"] == 2
    assert len(second["order"]) == len(ROWS)
    # Прослушивание первого круга, пришедшее без сети после смены круга.
    stale = second["order"][0]
    play(client, stale, deck_tag={"key": key, "round": 1}, heard_at=time.time() - 50 * 60)
    # И без метки, но услышанное до начала круга.
    play(client, second["order"][1], heard_at=time.time() - 3 * 3600)
    assert take(client)["order"] == second["order"]


def test_the_next_round_is_handed_out_early_and_starts_with_its_first_play(client):
    first = take(client)
    key = first["key"]
    for path in first["order"][: len(ROWS) - 10]:
        play(client, path, deck_tag={"key": key, "round": 1})
    near = take(client)
    assert near["left"] == 10
    assert len(near["next"]) == min(deck.NEXT_SHOWN, len(ROWS))
    # Хвост круга не открывает следующий.
    assert not set(near["order"]) & set(near["next"][: deck.junction_size(len(ROWS))])
    # Плеер дошёл до конца круга и играет первый трек следующего.
    play(client, near["next"][0], deck_tag={"key": key, "round": 2})
    after = take(client)
    assert after["round"] == 2
    assert near["next"][0] not in after["order"]
    assert after["order"][: len(near["next"]) - 1] == near["next"][1:]


def test_an_early_skip_moves_the_track_to_the_second_half_once(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    skipped = first["order"][0]
    play(client, skipped, deck_tag=tag, skipped=True)
    after = take(client)
    assert skipped in after["order"]
    assert after["order"].index(skipped) >= (len(after["order"]) - 1) // 2
    # Второй ранний пропуск за круг — уже «сыграно».
    play(client, skipped, deck_tag=tag, skipped=True, heard_at=time.time() - 1)
    assert skipped not in take(client)["order"]


def test_the_answer_says_which_early_skips_are_already_moved(client):
    """Плеер возвращает раз пропущенный трек в маршрут только по списку
    ``moved``: ответ, собранный раньше, чем дошёл пропуск, держал трек на
    старом месте — сразу за играющим (журнал 12.12.2026)."""
    first = take(client)
    assert first["moved"] == []
    tag = {"key": first["key"], "round": 1}
    skipped, other = first["order"][0], first["order"][1]
    play(client, skipped, deck_tag=tag, skipped=True)
    assert take(client)["moved"] == [skipped]
    # Обычное прослушивание в список не попадает.
    play(client, other, deck_tag=tag)
    assert take(client)["moved"] == [skipped]
    # Перемешивание очереди: только то, что в ней есть.
    assert take(client, paths=[other])["moved"] == []
    # Второй ранний пропуск — «сыграно»: из колоды и из списка.
    play(client, skipped, deck_tag=tag, skipped=True, heard_at=time.time() - 1)
    assert take(client)["moved"] == []


def test_a_play_anywhere_counts_in_every_deck_that_has_the_track(client):
    (config.LIBRARY / "Мой.m3u").write_text(
        "\n".join(r["path"] for r in ROWS[:20]) + "\n", encoding="utf-8"
    )
    playlist = take(client, playlist="Мой")
    library_deck = take(client)
    # Включён руками, без колоды.
    path = playlist["order"][0]
    play(client, path)
    assert path not in take(client, playlist="Мой")["order"]
    assert path not in take(client)["order"]
    assert library_deck["key"] == deck.LIBRARY_KEY


def test_repeated_rows_are_one_track_and_new_ones_land_in_the_rest(client):
    paths = [r["path"] for r in ROWS[:30]]
    (config.LIBRARY / "Повторы.m3u").write_text(
        "\n".join(paths + paths[:10]) + "\n", encoding="utf-8"
    )
    first = take(client, playlist="Повторы")
    first_mixed = {e["path"] for e in first["extra"]}
    assert sorted(p for p in first["order"] if p not in first_mixed) == sorted(paths)
    tag = {"key": first["key"], "round": 1}
    for path in first["order"][:5]:
        play(client, path, deck_tag=tag)
    added = ROWS[40]["path"]
    removed = first["order"][10]
    kept = [p for p in paths if p != removed] + [added]
    (config.LIBRARY / "Повторы.m3u").write_text("\n".join(kept) + "\n", encoding="utf-8")
    after = take(client, playlist="Повторы")
    # Подмешанное из фонотеки (library_mix) — не колода.
    mixed = {e["path"] for e in after["extra"]}
    own = [p for p in after["order"] if p not in mixed]
    assert added in own
    assert removed not in after["order"]
    assert set(own) == set(kept) - set(first["order"][:5])


def test_reshuffle_keeps_what_was_heard_out(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    for path in first["order"][:10]:
        play(client, path, deck_tag=tag)
    r = client.post("/api/deck/reshuffle", json={"device": "laptop"})
    assert r.status_code == 200
    again = r.json()
    assert set(again["order"]) == set(first["order"][10:])
    assert again["order"] != first["order"][10:]


def test_only_limits_the_answer_to_the_queue(client):
    only = [r["path"] for r in ROWS[:12]]
    answer = take(client, paths=only)
    assert sorted(answer["order"]) == sorted(only)


def test_an_unknown_playlist_is_404(client):
    assert client.post("/api/deck/take", json={"playlist": "нет такой"}).status_code == 404


def test_stats_count_repeats_over_three_days(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    a, b = first["order"][:2]
    play(client, a, deck_tag=tag, heard_at=time.time() - 2 * 3600)
    play(client, b, deck_tag=tag, heard_at=time.time() - 3600)
    play(client, a, deck_tag=tag, heard_at=time.time() - 600)
    # Неделю назад — за окном.
    db.db_exec(
        "INSERT INTO plays(path, played_at, played_seconds, duration, skipped, source, mode, shuffled) "
        "VALUES(?, datetime('now', 'localtime', '-7 days'), 170, 180, 0, 'player', 'plain', 1)",
        (b,),
    )
    # Игра по порядку — не перемешивание.
    db.db_exec(
        "INSERT INTO plays(path, played_at, played_seconds, duration, skipped, source, mode, shuffled) "
        "VALUES(?, datetime('now', 'localtime'), 170, 180, 0, 'player', 'manual', 0)",
        (b,),
    )
    # Умное — не колода; ранний пропуск колода нарочно возвращает позже.
    for mode, skipped, seconds in (("smart", 0, 170), ("plain", 1, 4)):
        db.db_exec(
            "INSERT INTO plays(path, played_at, played_seconds, duration, skipped, source, mode,"
            " shuffled) VALUES(?, datetime('now', 'localtime'), ?, 180, ?, 'player', ?, 1)",
            (a, seconds, skipped, mode),
        )
    repeats = client.get("/api/stats?period=month").json()["repeats"]
    assert repeats == {"days": 3, "plays": 3, "repeats": 1}


# ---------------------------------------------------------------------------
# Замечания рецензии 19.11.2026


def test_a_device_finishing_the_old_round_after_the_roll_still_counts(client):
    """Телефон начал новый круг, ноутбук ещё доигрывает свои забронированные
    треки прошлого: их прослушивания не теряются, и в новом круге эти треки
    не звучат снова сразу."""
    laptop = take(client, device="laptop")
    key = laptop["key"]
    held = laptop["order"][: deck.LEASE_SIZE]
    phone = take(client, device="phone")
    for path in phone["order"]:
        play(client, path, deck_tag={"key": key, "round": 1})
    near = take(client, device="phone")
    assert set(near["order"]) == set(held)  # остались только чужие брони — отдаются, лучше повтор
    nxt = near["next"]
    play(client, nxt[0], deck_tag={"key": key, "round": 2})
    assert take(client, device="phone")["round"] == 2
    # Ноутбук доигрывает свой трек прошлого круга уже после смены круга.
    late = held[0]
    play(client, late, deck_tag={"key": key, "round": 1}, heard_at=time.time() - 1)
    assert late not in take(client, device="phone")["order"]


def test_shuffling_a_queue_of_heard_tracks_keeps_the_whole_queue(client):
    """Кнопка в плеере над двадцатью найденными, уже слышанными в круге: играет
    вся очередь, а не пустой маршрут."""
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    only = first["order"][:20]
    for path in only[:12]:
        play(client, path, deck_tag=tag)
    answer = take(client, paths=only)
    assert sorted(answer["order"]) == sorted(only)
    # Несыгранное — первым.
    assert set(answer["order"][:8]) == set(only[12:])


def test_reshuffle_keeps_the_next_round_another_device_may_be_playing(client):
    first = take(client)
    key = first["key"]
    # Осталось 40: следующий круг уже собран, но это ещё не «мало» для нового.
    for path in first["order"][: len(ROWS) - 40]:
        play(client, path, deck_tag={"key": key, "round": 1})
    nxt = take(client)["next"]
    assert nxt
    r = client.post("/api/deck/reshuffle", json={"device": "laptop"})
    assert r.json()["round"] == 1 and r.json()["next"] == nxt
    # Осталось 10 — «заново» начинает новый круг, и это тот самый собранный
    # заранее: другое устройство, играющее его начало, — в том же круге.
    for path in r.json()["order"][:30]:
        play(client, path, deck_tag={"key": key, "round": 1})
    nxt = take(client)["next"]
    r = client.post("/api/deck/reshuffle", json={"device": "laptop"})
    assert r.json()["round"] == 2
    assert r.json()["order"][: len(nxt)] == nxt


def test_a_play_writes_only_the_decks_it_changes(client):
    (config.LIBRARY / "Мой.m3u").write_text(ROWS[0]["path"] + "\n", encoding="utf-8")
    first = take(client)
    take(client, playlist="Мой")
    # Трек не из «Моего» и не подмешанный к нему (library_mix): подборку не трогаем.
    own = {ROWS[0]["path"], *deck._load(deck.playlist_key("Мой"))["extra"]}
    assert len(own) > 1
    path = next(p for p in first["order"] if p not in own)
    assert deck.heard(
        path,
        started=time.time() - 170,
        played_seconds=170,
        skipped=False,
        source_key=first["key"],
        source_round=1,
    ) == [deck.LIBRARY_KEY]
    # Повтор уже сыгранного — ничего не пишет.
    assert (
        deck.heard(
            path,
            started=time.time() - 170,
            played_seconds=170,
            skipped=False,
            source_key=first["key"],
            source_round=1,
        )
        == []
    )


# ---------------------------------------------------------------------------
# Замечания критика 19.11.2026


def test_a_library_read_mid_rescan_does_not_wipe_the_round(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    for path in first["order"][:30]:
        play(client, path, deck_tag=tag)
    full = list(client.rows)
    client.rows[:] = full[:10]  # индекс посреди пересканирования
    take(client)
    client.rows[:] = full
    assert take(client)["order"] == first["order"][30:]


def test_a_replaced_track_keeps_its_place_and_heard_mark(client):
    first = take(client)
    tag = {"key": first["key"], "round": 1}
    old = first["order"][0]
    play(client, old, deck_tag=tag)
    new = "Новый/путь.m4a"
    deck.rename_path(old, new)
    for row in client.rows:
        if row["path"] == old:
            row["path"] = new
    assert new not in take(client)["order"]


def test_a_skip_outside_a_deck_moves_nothing(client):
    """Альбом по порядку, умное, радио: пропуск — не про обычное перемешивание."""
    order = take(client)["order"]
    play(client, order[0], skipped=True)
    assert take(client)["order"] == order


def test_a_new_track_does_not_open_the_next_round(client):
    first = take(client)
    key = first["key"]
    for p in first["order"][: len(ROWS) - 10]:
        play(client, p, deck_tag={"key": key, "round": 1})
    near = take(client)
    added = {"path": "Новый/трек.m4a", "artist": "Новый", "album": "", "title": "н"}
    client.rows.append(added)
    after = take(client)
    assert added["path"] in after["order"]
    assert added["path"] not in after["next"][: deck.junction_size(len(ROWS) + 1)]
    assert len(near["next"]) <= len(after["next"])


def test_forgotten_decks_are_pruned(client):
    take(client)
    db.db_exec("UPDATE decks SET updated_at = ?", (time.time() - 200 * 86400,))
    deck.prune(90)
    assert db.db_query("SELECT COUNT(*) AS n FROM decks")[0]["n"] == 0


def test_an_unreadable_library_leaves_playlist_decks_alone(client):
    (config.LIBRARY / "Мой.m3u").write_text(
        "\n".join(r["path"] for r in ROWS[:20]) + "\n", encoding="utf-8"
    )
    first = take(client, playlist="Мой")
    tag = {"key": first["key"], "round": 1}
    for path in first["order"][:5]:
        play(client, path, deck_tag=tag)
    full = list(client.rows)
    client.rows[:] = []  # диск не смонтирован
    r = client.post("/api/deck/take", json={"playlist": "Мой", "device": "laptop"})
    assert r.status_code == 503
    client.rows[:] = full
    assert take(client, playlist="Мой")["order"] == first["order"][5:]


def test_renaming_a_playlist_keeps_its_deck(client):
    """Хвост этапа 2: переименование подборки начинало колоду заново, старая
    лежала до prune. Теперь колода идёт за подборкой; колода под новым именем,
    если уже есть, не затирается."""
    (config.LIBRARY / "Мой.m3u").write_text(
        "\n".join(r["path"] for r in ROWS[:20]) + "\n", encoding="utf-8"
    )
    first = take(client, playlist="Мой")
    tag = {"key": first["key"], "round": 1}
    for path in first["order"][:5]:
        play(client, path, deck_tag=tag)

    r = client.patch("/api/playlists/Мой", json={"name": "Новый"})
    assert r.status_code == 200, r.text

    after = take(client, playlist="Новый")
    assert after["key"] == deck.playlist_key("Новый")
    assert after["order"] == first["order"][5:]
    assert after["round"] == 1
    assert not db.db_query("SELECT 1 FROM decks WHERE key = ?", (deck.playlist_key("Мой"),))


def test_a_rename_onto_the_name_of_a_deleted_playlist_drops_its_old_deck(client):
    """Колода под новым именем — от удалённой подборки: она не продолжается."""
    (config.LIBRARY / "А.m3u").write_text(ROWS[0]["path"] + "\n", encoding="utf-8")
    take(client, playlist="А")
    db.db_exec(
        "INSERT INTO decks(key, state, updated_at) VALUES(?, ?, ?)",
        (deck.playlist_key("Б"), '{"order": ["x"], "round": 7}', time.time()),
    )
    assert deck.rename_playlist("А", "Б") is True
    state = db.db_query("SELECT state FROM decks WHERE key = ?", (deck.playlist_key("Б"),))
    assert '"round": 7' not in state[0]["state"]
    assert not db.db_query("SELECT 1 FROM decks WHERE key = ?", (deck.playlist_key("А"),))


def test_repeats_count_only_the_deck_and_within_one_deck(client):
    """Разбор 20.11.2026: кнопка перемешивания у артиста тасует без колоды, и
    артист, слушанный по кругу, давал «повторы колоды». Тот же трек из двух
    разных колод — тоже не её промах."""
    first = take(client)
    a = first["order"][0]
    play(client, a, deck_tag={"key": first["key"], "round": 1}, heard_at=time.time() - 3 * 3600)
    play(
        client, a, deck_tag={"key": "playlist:Другая", "round": 1}, heard_at=time.time() - 2 * 3600
    )
    # Перемешивание артиста в плеере: manual + shuffled, без колоды — дважды.
    for hours in (1.5, 1):
        r = client.post(
            "/api/plays",
            json={
                "path": a,
                "played_seconds": 170.0,
                "duration": 180.0,
                "mode": "manual",
                "shuffled": True,
                "heard_at": time.time() - hours * 3600,
            },
        )
        assert r.status_code == 200, r.text
    repeats = client.get("/api/stats?period=month").json()["repeats"]
    assert repeats == {"days": 3, "plays": 2, "repeats": 0}
    deck_column = db.db_query("SELECT deck FROM plays WHERE path = ? ORDER BY id", (a,))
    assert [r["deck"] for r in deck_column] == [first["key"], "playlist:Другая", None, None]


# ---------------------------------------------------------------------------
# Конец круга, «Перемешать заново» и подмес из фонотеки (12.12.2026)

PL = "playlist:Мой"
MEMBERS = [r["path"] for r in ROWS[:60]]
OUTSIDERS = [r["path"] for r in ROWS[60:]]


def _take(**kw):
    kw.setdefault("rng", random.Random(1))
    return deck.take(PL, MEMBERS, META, "laptop", **kw)


def _hear_all_but(n_left: int, skipped: int = 0) -> list[str]:
    """Сыграть круг так, чтобы осталось ``n_left``, из них ``skipped`` —
    раз пропущенные. Возвращает остаток."""
    first = _take()
    order = first["order"]
    tag = {"source_key": PL, "source_round": first["round"]}
    for path in order[: len(order) - n_left]:
        deck.heard(path, started=time.time() - 200, played_seconds=170, skipped=False, **tag)
    rest = order[len(order) - n_left :]
    for path in rest[:skipped]:
        deck.heard(path, started=time.time() - 10, played_seconds=5, skipped=True, **tag)
    deck.forget_leases()
    return rest


def test_a_round_left_with_mostly_skipped_tracks_closes_early():
    # 6 из 60 (10 %) осталось, 4 из них уже пропускались — круг закрыт.
    _hear_all_but(6, skipped=4)
    after = _take()
    assert after["round"] == 2
    assert after["left"] == len(MEMBERS)


def test_a_small_rest_of_liked_tracks_is_played_out():
    # Пропусков меньше большинства — круг доигрывается.
    rest = _hear_all_but(6, skipped=3)
    after = _take()
    assert after["round"] == 1
    assert sorted(after["order"]) == sorted(rest)


def test_a_bigger_rest_does_not_close_even_if_skipped():
    _hear_all_but(7, skipped=7)  # 7 > 10 % от 60
    assert _take()["round"] == 1


def test_taste_alone_can_mark_the_rest_as_skipped():
    rest = _hear_all_but(6)
    disliked = set(rest[:4])
    after = _take(weight=lambda p: 0.3 if p in disliked else 1.0)
    assert after["round"] == 2
    # Без вкуса те же шесть — обычный остаток.
    deck.forget_leases()


def test_taste_below_the_bar_only_counts():
    rest = _hear_all_but(6)
    meh = set(rest[:4])
    after = _take(weight=lambda p: 0.75 if p in meh else 1.0)  # 0,75 ≥ DREG_WEIGHT
    assert after["round"] == 1


def test_reshuffle_with_a_small_rest_starts_a_new_round():
    rest = _hear_all_but(15)  # 25 % от 60
    assert _take()["fresh_on_reshuffle"] is True
    out = deck.reshuffle(PL, MEMBERS, META, "laptop", rng=random.Random(2))
    assert out["round"] == 2
    assert out["left"] == len(MEMBERS)
    # Хвост старого круга (с несыгранным остатком) — не в начале нового.
    head = out["order"][: deck.junction_size(len(MEMBERS))]
    assert not set(rest) & set(head)


def test_reshuffle_with_a_big_rest_reorders_only_the_rest():
    rest = _hear_all_but(16)
    assert _take()["fresh_on_reshuffle"] is False
    out = deck.reshuffle(PL, MEMBERS, META, "laptop", rng=random.Random(2))
    assert out["round"] == 1
    assert sorted(out["order"]) == sorted(rest)


def _mixer(pool, calls):
    def mix(exclude):
        calls.append(set(exclude))
        return [p for p in pool if p not in exclude]

    return mix


def test_library_tracks_come_every_fifth_and_carry_tags():
    calls = []
    out = _take(mix=_mixer(OUTSIDERS, calls))
    order = out["order"]
    mixed = [i for i, p in enumerate(order) if p not in MEMBERS]
    assert mixed and all(i % deck.MIX_EVERY == deck.MIX_EVERY - 1 for i in mixed)
    assert len(mixed) == min(len(OUTSIDERS), len(MEMBERS) // (deck.MIX_EVERY - 1))
    assert [e["path"] for e in out["extra"]] == [order[i] for i in mixed]
    assert out["extra"][0]["title"] == META[order[mixed[0]]]["title"]
    # Члены подборки и уже взятые не просят снова.
    assert set(MEMBERS) <= calls[0]
    # Подмес не трогает круг.
    assert out["left"] == out["total"] == len(MEMBERS)


def test_a_mixed_track_heard_or_skipped_is_not_offered_again_this_round():
    out = _take(mix=_mixer(OUTSIDERS, []))
    first, second = out["extra"][0]["path"], out["extra"][1]["path"]
    deck.heard(first, started=time.time() - 200, played_seconds=170, skipped=False, source_key=PL)
    deck.heard(second, started=time.time() - 10, played_seconds=5, skipped=True, source_key=PL)
    deck.forget_leases()
    again = _take(mix=_mixer(OUTSIDERS, []))
    shown = {e["path"] for e in again["extra"]}
    assert first not in shown and second not in shown
    assert again["left"] == len(MEMBERS)  # курсор круга не сдвинулся


def test_the_mix_is_topped_up_without_repeats(monkeypatch):
    monkeypatch.setattr(deck, "MIX_BATCH", 12)
    calls = []
    mix = _mixer(OUTSIDERS, calls)
    out = _take(mix=mix)
    first_batch = [e["path"] for e in out["extra"]]
    assert len(first_batch) == 12
    heard = first_batch[:3]
    for path in heard:
        deck.heard(
            path, started=time.time() - 200, played_seconds=170, skipped=False, source_key=PL
        )
    deck.forget_leases()
    again = _take(mix=mix)
    # Несыгранных стало 9 < MIX_LOW — запас пополнен, взятое не просится снова.
    assert len(calls) == 2 and set(first_batch) <= calls[1]
    shown = [e["path"] for e in again["extra"]]
    assert not set(shown) & set(heard)
    assert shown[:9] == first_batch[3:]


def test_no_mix_for_queue_shuffles_or_when_absent():
    assert _take()["extra"] == []
    assert _take(mix=_mixer(OUTSIDERS, []), only=MEMBERS[:10])["extra"] == []


def test_a_broken_mix_leaves_the_deck_alone():
    def broken(exclude):
        raise RuntimeError("нет звучания")

    out = _take(mix=broken)
    assert out["extra"] == [] and sorted(out["order"]) == sorted(MEMBERS)


def test_the_library_mix_setting_and_where_it_applies(client):
    from adder import app as app_module

    assert client.get("/api/settings").json()["library_mix"] is True
    weight = lambda p: 1.0  # noqa: E731
    assert app_module._library_mix(deck.LIBRARY_KEY, MEMBERS, META, weight) is None
    assert app_module._library_mix(PL, MEMBERS, META, weight) is not None
    r = client.put("/api/settings", json={"library_mix": False})
    assert r.status_code == 200 and r.json()["library_mix"] is False
    assert app_module._library_mix(PL, MEMBERS, META, weight) is None


def test_a_queue_shuffle_never_ends_the_shared_round():
    """Перемешивание очереди (only) — не повод закрывать круг для всех."""
    _hear_all_but(6, skipped=6)
    out = _take(only=MEMBERS[:30])
    assert out["round"] == 1 and out["fresh_on_reshuffle"] is False
    out = deck.reshuffle(PL, MEMBERS, META, "laptop", only=MEMBERS[:30], rng=random.Random(3))
    assert out["round"] == 1


def test_an_empty_mix_is_not_asked_again_at_once():
    calls = []
    _take(mix=_mixer([], calls))
    deck.forget_leases()
    _take(mix=_mixer([], calls))
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Пропущено подряд — другое звучание (журнал айфона 03–13.12.2026)


def _cloud(path: str) -> int | None:
    """Шесть «облаков» по номеру артиста; совместные треки — без облака."""
    return int(path[1:3]) % 6 if path.startswith("A") else None


STEER_KEY = "playlist:Steer"
STEER_MEMBERS = [r["path"] for r in ROWS]


def _steer_take(**kw):
    return deck.take(STEER_KEY, STEER_MEMBERS, META, "phone", rng=random.Random(3), **kw)


def _heard(path, round_, *, skipped=True, seconds=4.0, key=STEER_KEY):
    deck.heard(
        path,
        started=time.time() - seconds,
        played_seconds=seconds,
        skipped=skipped,
        source_key=key,
        source_round=round_,
    )


def _skip_three(first):
    order = [p for p in first["order"] if p.startswith("A")]
    for path in order[:3]:
        _heard(path, first["round"])
    return order[:3]


def test_three_early_skips_in_a_row_bring_another_sound():
    first = _steer_take(cloud=_cloud)
    skipped = _skip_three(first)
    before = deck._load(STEER_KEY)
    after = _steer_take(cloud=_cloud)
    state = deck._load(STEER_KEY)
    assert after["steered"] is True
    avoid = {_cloud(p) for p in skipped}
    head = after["order"][: deck.STEER_PULL]
    assert all(_cloud(p) is not None and _cloud(p) not in avoid for p in head), head
    # Только перестановка остатка: состав, сыгранное и круг — те же.
    assert sorted(state["order"]) == sorted(before["order"])
    assert state["heard"] == before["heard"] and state["round"] == before["round"]
    # Соседние вытянутые не делят артиста; пропущенные вперёд не вернулись.
    for one, two in zip(head, head[1:], strict=False):
        assert not set(deck.artists_of(META[one])) & set(deck.artists_of(META[two]))
    assert not set(head) & set(skipped)
    # Один раз: следующая выдача — без новой перестановки.
    again = _steer_take(cloud=_cloud)
    assert again["steered"] is False and again["order"] == after["order"]


def test_a_real_listen_between_skips_starts_the_count_again():
    first = _steer_take(cloud=_cloud)
    order = [p for p in first["order"] if p.startswith("A")]
    _heard(order[0], first["round"])
    _heard(order[1], first["round"])
    _heard(order[2], first["round"], skipped=False, seconds=150.0)
    _heard(order[3], first["round"])
    assert _steer_take(cloud=_cloud)["steered"] is False


def test_late_skips_from_the_last_round_do_not_count():
    """Пропуски прошлого круга, дошедшие без сети позже, — не «сейчас»."""
    first = _steer_take(cloud=_cloud)
    order = [p for p in first["order"] if p.startswith("A")]
    for path in order[:3]:
        _heard(path, first["round"] - 1)
    assert "steer" not in deck._load(STEER_KEY)
    assert _steer_take(cloud=_cloud)["steered"] is False


def test_skips_of_tracks_outside_the_deck_do_not_count():
    _steer_take(cloud=_cloud)
    state = deck._load(STEER_KEY)
    for n in range(3):
        _heard(f"Чужое/t{n}.m4a", state["round"])
    assert "steer" not in deck._load(STEER_KEY)


def test_a_take_without_the_sound_space_keeps_the_wish():
    """Служба грузит пространство звучания вне замка колод, только когда
    колода ждёт смены (deck.wants_steer). Выдача без него просьбу не теряет."""
    first = _steer_take(cloud=_cloud)
    assert deck.wants_steer(STEER_KEY) is False
    _skip_three(first)
    assert deck.wants_steer(STEER_KEY) is True
    assert _steer_take()["steered"] is False
    assert deck.wants_steer(STEER_KEY) is True
    assert _steer_take(cloud=_cloud)["steered"] is True
    assert deck.wants_steer(STEER_KEY) is False


def test_skips_in_another_deck_do_not_count_here():
    first = _steer_take(cloud=_cloud)
    order = [p for p in first["order"] if p.startswith("A")]
    for path in order[:3]:
        _heard(path, first["round"], key="playlist:Другая")
    assert _steer_take(cloud=_cloud)["steered"] is False


def test_without_known_sound_nothing_moves_and_the_wish_is_dropped():
    first = _steer_take(cloud=_cloud)
    _skip_three(first)
    before = _steer_take(cloud=lambda path: None)
    assert before["steered"] is False
    assert "steer" not in deck._load(STEER_KEY)
    # И когда звук узнали — старая просьба уже не срабатывает.
    assert _steer_take(cloud=_cloud)["steered"] is False


def test_a_queue_shuffle_brings_another_sound_from_its_own_tracks():
    """Кнопка перемешивания в плеере (only) — так айфон и слушает (журнал
    14.12.2026): звучание меняется и тут, вперёд — только треки очереди."""
    first = _steer_take(cloud=_cloud)
    queue = [p for p in first["order"] if p.startswith("A")][1::2]
    part = _steer_take(cloud=_cloud, only=queue)
    skipped = part["order"][:3]
    for path in skipped:
        _heard(path, part["round"])
    after = _steer_take(cloud=_cloud, only=queue)
    assert after["steered"] is True
    avoid = {_cloud(p) for p in skipped}
    assert all(_cloud(p) not in avoid for p in after["order"][:2]), after["order"][:4]
    # Вытянуты треки очереди: не из неё плеер бы и не сыграл.
    state = deck._load(STEER_KEY)
    heard = set(state["heard"])
    ahead = [p for p in state["order"] if p not in heard]
    assert set(ahead[:2]) <= set(queue), ahead[:2]
    assert _steer_take(cloud=_cloud, only=queue)["steered"] is False


def test_a_short_queue_keeps_the_wish_for_a_take_that_can_do_it():
    """Очередь, где другого звучания меньше двух треков, просьбу не съедает."""
    first = _steer_take(cloud=_cloud)
    skipped = _skip_three(first)
    tiny = _steer_take(cloud=_cloud, only=skipped)
    assert tiny["steered"] is False
    assert deck.wants_steer(STEER_KEY) is True
    assert _steer_take(cloud=_cloud)["steered"] is True


def test_a_real_listen_after_three_skips_drops_the_wish():
    """Выдачи после пропусков не было (без сети), а следующий трек дослушан —
    просьба уже не про «сейчас» и не срабатывает потом невпопад."""
    first = _steer_take(cloud=_cloud)
    order = [p for p in first["order"] if p.startswith("A")]
    _skip_three(first)
    assert deck.wants_steer(STEER_KEY) is True
    _heard(order[3], first["round"], skipped=False, seconds=150.0)
    assert deck.wants_steer(STEER_KEY) is False
    assert _steer_take(cloud=_cloud)["steered"] is False


def test_the_player_hears_about_the_new_sound_through_the_api(client, monkeypatch):
    from adder import app as app_module

    class Space:
        def cloud_of(self, path):
            return _cloud(path)

    monkeypatch.setattr(app_module.sonic, "load_space", lambda rows: Space())
    first = take(client, device="phone")
    tag = {"key": first["key"], "round": first["round"]}
    for path in [p for p in first["order"] if p.startswith("A")][:3]:
        play(client, path, deck_tag=tag, skipped=True)
    after = take(client, device="phone")
    assert after["steered"] is True
    assert take(client, device="phone")["steered"] is False


def test_a_queue_shuffle_hears_about_the_new_sound_through_the_api(client, monkeypatch):
    """Как шлёт айфон: каждая выдача — с путями очереди."""
    from adder import app as app_module

    class Space:
        def cloud_of(self, path):
            return _cloud(path)

    monkeypatch.setattr(app_module.sonic, "load_space", lambda rows: Space())
    queue = [r["path"] for r in ROWS if r["path"].startswith("A")]
    first = take(client, device="phone", paths=queue)
    tag = {"key": first["key"], "round": first["round"]}
    for path in first["order"][:3]:
        play(client, path, deck_tag=tag, skipped=True)
    assert take(client, device="phone", paths=queue)["steered"] is True


# ---------------------------------------------------------------------------
# Тяжёлое — вне общего замка (ревью 14.12.2026, №17; журнал: выдача 5,4 с)
#
# Что должно держаться:
# 1. Пока выдача подбирает похожее, загружает звучание или собирает круг,
#    прослушивание, «убрал» и выдача другой колоды её не ждут.
# 2. Пришедшее за время расчёта не теряется: сыгранное остаётся сыгранным,
#    пропущенное — переставленным, и ответ выдачи это уже знает.
# 3. Два устройства, спросившие разом, не получают одни и те же ближайшие
#    треки и начинают один и тот же круг.
# 4. Выдача кончается, сколько бы раз колоду ни тронули посреди расчёта.
# 5. Подбор похожего из-за чужого события не считается второй раз.
# 6. Переименованная посреди расчёта колода не возвращается под старым именем.

WAIT = 5.0  # с: столько ждёт то, что ждать не должно вовсе


def _aside(work) -> bool:
    """Выполнить ``work`` в другом потоке, как запрос с другого устройства.
    False — не дождались: замок держит идущая выдача."""
    errors = []

    def run():
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 — упавший поток не «успел»
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(WAIT)
    if errors:
        raise errors[0]
    return not thread.is_alive()


def _during(work, pool=OUTSIDERS):
    """Подмес, посреди которого (один раз) случается ``work``."""
    done = []

    def mix(exclude):
        if not done:
            done.append(None)
            done[0] = _aside(work)
        return [p for p in pool if p not in exclude]

    return mix, done


def test_plays_and_other_decks_do_not_wait_for_a_heavy_take():
    first = _take()
    played, skipped, dropped = first["order"][:3]

    def others():
        _heard(played, 1, skipped=False, seconds=170.0, key=PL)
        _heard(skipped, 1, key=PL)
        deck.removed(dropped)
        _steer_take()

    mix, in_time = _during(others)
    after = _take(mix=mix)
    assert in_time == [True]
    assert played not in after["order"]


def test_a_skip_that_arrives_during_a_take_is_not_lost():
    first = _take()
    played, skipped = first["order"][:2]

    def events():
        _heard(played, 1, skipped=False, seconds=170.0, key=PL)
        _heard(skipped, 1, key=PL)

    mix, in_time = _during(events)
    after = _take(mix=mix)
    assert in_time == [True]
    state = deck._load(PL)
    assert state["heard"] == [played]
    assert state["moved"] == [skipped] == after["moved"]
    own = [p for p in after["order"] if p in MEMBERS]
    assert played not in own and after["left"] == len(MEMBERS) - 1
    assert own.index(skipped) >= len(own) // 2 - 1
    # И подмес, ради которого считали, — в ответе и в колоде.
    assert after["extra"] and state["extra"]


def test_two_devices_asking_at_once_do_not_get_the_same_tracks():
    """И колоды ещё нет: оба собирают круг, остаётся один."""
    answers = {}

    def phone():
        answers["phone"] = deck.take(PL, MEMBERS, META, "phone", rng=random.Random(2))

    mix, in_time = _during(phone)
    laptop = _take(mix=mix)
    assert in_time == [True]
    own = [p for p in laptop["order"] if p in MEMBERS]
    assert not set(own[: deck.LEASE_SIZE]) & set(answers["phone"]["order"][: deck.LEASE_SIZE])
    assert laptop["round"] == answers["phone"]["round"] == 1
    # Один круг на двоих: порядок ноутбука — тот же, без брони телефона.
    held = set(answers["phone"]["order"][: deck.LEASE_SIZE])
    assert own == [p for p in answers["phone"]["order"] if p not in held]


def test_mixed_tracks_are_not_handed_to_two_devices_either():
    """Подмешанное из фонотеки бронируется вместе с треками колоды, между
    которыми стоит: раньше оба устройства играли одно и то же пятым треком."""
    head = deck.LEASE_SIZE + deck.LEASE_SIZE // (deck.MIX_EVERY - 1)
    laptop = _take(mix=_mixer(OUTSIDERS, []))
    phone = deck.take(PL, MEMBERS, META, "phone", mix=_mixer(OUTSIDERS, []))
    near = set(laptop["order"][:head])
    assert near & set(OUTSIDERS)
    assert not near & set(phone["order"][:head])
    assert phone["extra"]
    # Своя бронь себе не мешает: сверка отдаёт то же.
    assert _take(mix=_mixer(OUTSIDERS, []))["order"][:head] == laptop["order"][:head]


def test_a_take_ends_even_if_the_deck_is_touched_every_time(monkeypatch):
    """Колоду трогают при каждом расчёте: последний идёт под замком, и ничего
    из сыгранного за это время не теряется."""
    order = _take()["order"]
    real, played, waited = deck._sync, [], []

    def sync(state, members, rng):
        if threading.current_thread() is threading.main_thread() and not (
            waited and not waited[-1]
        ):
            path = order[len(waited)]
            thread = threading.Thread(
                target=_heard,
                args=(path, 1),
                kwargs={"skipped": False, "seconds": 170.0, "key": PL},
            )
            thread.start()
            # Под замком ждать нечего, а занятая машина не должна ронять тест.
            thread.join(WAIT if len(waited) < deck.TRIES else 0.5)
            waited.append(not thread.is_alive())
            played.append((path, thread))
        return real(state, members, rng)

    monkeypatch.setattr(deck, "_sync", sync)
    answer = _take()
    for _, thread in played:
        thread.join(WAIT)
    # TRIES расчётов без замка и последний под ним — его событие ждёт.
    assert waited == [True] * deck.TRIES + [False]
    assert [p for p in order if p not in answer["order"]] == order[: deck.TRIES]
    assert deck._load(PL)["heard"] == [path for path, _ in played]


def test_the_mix_is_not_chosen_again_because_of_a_play():
    first = _take()
    calls = []

    def mix(exclude):
        calls.append(1)
        _aside(lambda: _heard(first["order"][len(calls)], 1, key=PL))
        return list(OUTSIDERS)

    assert _take(mix=mix)["extra"]
    assert len(calls) == 1


def test_a_play_during_a_reshuffle_is_not_lost(monkeypatch):
    first = _take()
    played, in_time = first["order"][0], []
    real = deck.build

    def build(*args, **kwargs):
        if not in_time:
            in_time.append(None)
            in_time[0] = _aside(
                lambda: _heard(played, 1, skipped=False, seconds=170.0, key=PL),
            )
        return real(*args, **kwargs)

    monkeypatch.setattr(deck, "build", build)
    after = deck.reshuffle(PL, MEMBERS, META, "laptop", rng=random.Random(2))
    assert in_time == [True]
    assert deck._load(PL)["heard"] == [played]
    assert sorted(after["order"]) == sorted(set(MEMBERS) - {played})


def test_a_deck_renamed_during_a_take_does_not_come_back_under_the_old_name():
    _take()
    mix, in_time = _during(lambda: deck.rename_playlist("Мой", "Новый"))
    answer = _take(mix=mix)
    assert in_time == [True]
    assert sorted(p for p in answer["order"] if p in MEMBERS) == sorted(MEMBERS)
    assert [r["key"] for r in db.db_query("SELECT key FROM decks")] == [deck.playlist_key("Новый")]


def test_a_play_does_not_wait_for_the_sound_space(client, monkeypatch):
    """Через службу: пространство звучания собирается впервые, а /api/plays
    с другого устройства отвечает."""
    from adder import app as app_module

    (config.LIBRARY / "Мой.m3u").write_text("\n".join(MEMBERS) + "\n", encoding="utf-8")
    client.put("/api/settings", json={"library_mix": False})
    first = take(client, playlist="Мой")
    client.put("/api/settings", json={"library_mix": True})
    path, in_time = first["order"][0], []

    def slow_space(rows):
        if not in_time:
            in_time.append(None)
            in_time[0] = _aside(
                lambda: play(client, path, deck_tag={"key": first["key"], "round": 1})
            )
        return None

    monkeypatch.setattr(app_module.sonic, "load_space", slow_space)
    after = take(client, playlist="Мой")
    assert in_time == [True]
    assert path not in after["order"]


# ---------------------------------------------------------------------------
# «Убрал» и ранний пропуск — во всех колодах, где трек есть (одобрено 14.12.2026)
#
# Что должно держаться:
# 1. Раз за круг — трек во второй половине остатка каждой такой колоды и в её
#    ``moved``; сыгранное и состав колоды не меняются. Второй раз — «сыгран».
# 2. Колоды без этого трека и те, где он уже сыгран, не меняются вовсе.
# 3. Пропущенное до начала круга (дошло без сети позже) этот круг не трогает.
# 4. Серию «три подряд» считает только своя колода.

OTHER = "playlist:Другая"


def _skip(path):
    _heard(path, 1, key=PL)


@pytest.mark.parametrize("push", [_skip, deck.removed], ids=["пропуск", "убрал"])
def test_a_skip_or_removal_moves_the_track_in_every_deck_that_has_it(push):
    _take()
    for key, members in ((OTHER, MEMBERS[:30]), ("playlist:Без него", MEMBERS[1:])):
        deck.take(key, members, META, "laptop", rng=random.Random(5))
    deck.take(deck.LIBRARY_KEY, list(META), META, "laptop", rng=random.Random(6))
    path = MEMBERS[0]
    holders = (PL, OTHER, deck.LIBRARY_KEY)
    for key in holders:  # первым в каждой: сдвиг виден
        state = deck._load(key)
        state["order"].remove(path)
        state["order"].insert(0, path)
        deck._save(key, state)
    before = {key: deck._load(key) for key in holders}
    untouched = deck._stored("playlist:Без него")

    push(path)
    for key in holders:
        state = deck._load(key)
        assert state["moved"] == [path] and state["heard"] == [], key
        assert sorted(state["order"]) == sorted(before[key]["order"])
        assert state["order"].index(path) >= (len(state["order"]) - 1) // 2, key
    assert deck._stored("playlist:Без него") == untouched

    push(path)
    assert all(deck._load(key)["heard"] == [path] for key in holders)
    stored = [deck._stored(key) for key in holders]
    push(path)  # уже сыгран — больше ничего
    assert [deck._stored(key) for key in holders[1:]] == stored[1:]


def test_a_late_skip_does_not_touch_a_round_that_began_after_it():
    _take()
    deck.take(OTHER, MEMBERS, META, "laptop", rng=random.Random(5))
    stored = deck._stored(OTHER)
    deck.heard(
        MEMBERS[0],
        started=time.time() - 3600,
        played_seconds=4.0,
        skipped=True,
        source_key=PL,
        source_round=1,
    )
    assert deck._load(PL)["moved"] == [MEMBERS[0]]
    assert deck._stored(OTHER) == stored


def test_the_skip_streak_belongs_to_one_deck():
    _take()
    deck.take(OTHER, MEMBERS, META, "laptop", rng=random.Random(5))
    for path in MEMBERS[:3]:
        _skip(path)
    assert deck.wants_steer(PL) is True
    assert deck.wants_steer(OTHER) is False
    assert sorted(deck._load(OTHER)["moved"]) == sorted(MEMBERS[:3])


def test_a_removal_reaches_every_deck_through_the_api(client):
    (config.LIBRARY / "Мой.m3u").write_text("\n".join(MEMBERS) + "\n", encoding="utf-8")
    key = take(client, playlist="Мой")["key"]
    path = next(p for p in take(client)["order"] if p in MEMBERS)
    r = client.post("/api/feedback", json={"path": path, "kind": "removed", "deck": key})
    assert r.json()["deck_moved"] is True
    assert take(client)["moved"] == take(client, playlist="Мой")["moved"] == [path]
    # Из умной очереди или радио (без колоды) — только штраф.
    other = next(p for p in MEMBERS if p != path)
    r = client.post("/api/feedback", json={"path": other, "kind": "removed", "mode": "smart"})
    assert r.json()["deck_moved"] is False
    assert take(client)["moved"] == [path]


# ---------------------------------------------------------------------------
# Вторая рецензия 14.12.2026: что меняется, пока выдача считает
#
# Что должно держаться:
# 1. Файл трека заменили или подборку поправили посреди выдачи — её расчёт
#    берёт нынешний набор: «сыграно» остаётся, трек в круге один раз.
# 2. Переименованная посреди расчёта колода под старым именем не заводится, и
#    бронь туда не ложится.
# 3. О досрочном конце круга в журнале одна запись, сколько бы раз ни считали.
# 4. Убранное из подмешанного больше в этом круге не предлагается.
# 5. Заменённый файл остаётся тем же треком и среди подмешанных, и среди
#    убранных из подборки.


def _playlist_file(paths, name="Мой"):
    (config.LIBRARY / f"{name}.m3u").write_text("\n".join(paths) + "\n", encoding="utf-8")


def _once_during(monkeypatch, where: str, work):
    """``work`` в другом потоке — один раз, посреди выдачи: при загрузке
    звучания (``mix``) или при сборке порядка (``build``)."""
    from adder import app as app_module

    target, name = (app_module.sonic, "load_space") if where == "mix" else (deck, "build")
    real, done = getattr(target, name), []

    def wrapped(*args, **kwargs):
        if not done:
            done.append(None)
            done[0] = _aside(work)
        return None if where == "mix" else real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapped)
    return done


def _ask(client, action):
    r = client.post(f"/api/deck/{action}", json={"playlist": "Мой", "device": "laptop"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("action, where", [("take", "mix"), ("reshuffle", "build")])
def test_a_file_replaced_during_a_take_stays_heard(client, monkeypatch, action, where):
    _playlist_file(MEMBERS)
    client.put("/api/settings", json={"library_mix": False})
    first = _ask(client, "take")
    client.put("/api/settings", json={"library_mix": True})
    old, new = first["order"][0], "Новый/путь.m4a"
    play(client, old, deck_tag={"key": PL, "round": 1})

    def replace():  # порядок — как в ingest.swap_into
        _playlist_file([new if p == old else p for p in MEMBERS])
        for row in client.rows:
            if row["path"] == old:
                row["path"] = new
        deck.rename_path(old, new)

    done = _once_during(monkeypatch, where, replace)
    answer = _ask(client, action)
    assert done == [True]
    state = deck._load(PL)
    assert state["heard"] == [new]
    assert old not in state["order"] and state["order"].count(new) == 1
    assert not {old, new} & set(answer["order"])
    assert answer["left"] == len(MEMBERS) - 1


def test_a_track_added_and_heard_during_a_take_stays_heard(client, monkeypatch):
    _playlist_file(MEMBERS)
    client.put("/api/settings", json={"library_mix": False})
    _ask(client, "take")
    client.put("/api/settings", json={"library_mix": True})
    added = OUTSIDERS[0]

    def edit():
        _playlist_file([*MEMBERS, added])
        deck.take(PL, [*MEMBERS, added], META, "phone")
        _heard(added, 1, skipped=False, seconds=170.0, key=PL)

    done = _once_during(monkeypatch, "mix", edit)
    answer = _ask(client, "take")
    assert done == [True]
    assert deck._load(PL)["heard"] == [added]
    assert added not in answer["order"]


@pytest.mark.parametrize("action", ["take", "reshuffle"])
def test_a_renamed_deck_leaves_nothing_under_the_old_name(monkeypatch, action):
    """Переименовали, а до того колоду ещё и тронули — расчёт шёл дважды."""
    first = _take()
    steps = [
        lambda: _heard(first["order"][0], 1, skipped=False, seconds=170.0, key=PL),
        lambda: deck.rename_playlist("Мой", "Новый"),
    ]
    real, in_time = deck._sync, []

    def sync(state, members, rng):
        if steps and threading.current_thread() is threading.main_thread():
            in_time.append(_aside(steps.pop(0)))
        return real(state, members, rng)

    monkeypatch.setattr(deck, "_sync", sync)
    answer = getattr(deck, action)(PL, MEMBERS, META, "laptop", rng=random.Random(4))
    assert in_time == [True, True]
    assert answer["order"]
    new_key = deck.playlist_key("Новый")
    assert [r["key"] for r in db.db_query("SELECT key FROM decks")] == [new_key]
    assert deck._load(new_key)["heard"] == [first["order"][0]]
    assert PL not in deck._LEASES


def test_an_early_end_of_the_round_is_logged_once(caplog):
    rest = _hear_all_but(5, skipped=5)
    tag = {"source_key": PL, "source_round": 1}
    touched = []

    def weight(path):
        if not touched:
            touched.append(None)
            touched[0] = _aside(
                lambda: deck.heard(
                    rest[0], started=time.time() - 5, played_seconds=4, skipped=True, **tag
                )
            )
        return 1.0

    # Вес спрашивают у треков, ещё не пропущенных: один такой и добавим.
    with caplog.at_level("INFO", logger="adder.deck"):
        out = deck.take(PL, [*MEMBERS, OUTSIDERS[0]], META, "laptop", weight=weight)
    assert touched == [True] and out["round"] == 2
    assert sum("closed early" in r.getMessage() for r in caplog.records) == 1


def test_a_removed_mixed_track_is_not_offered_again_this_round():
    out = _take(mix=_mixer(OUTSIDERS, []))
    gone = out["extra"][0]["path"]
    assert PL in deck.removed(gone)
    again = _take(mix=_mixer(OUTSIDERS, []))
    assert again["extra"] and gone not in {e["path"] for e in again["extra"]}
    assert again["left"] == len(MEMBERS)  # курсор круга не сдвинулся
    assert deck.removed(gone) == []


def test_a_replaced_file_is_the_same_track_among_the_mixed_ones():
    out = _take(mix=_mixer(OUTSIDERS, []))
    heard, waiting = (e["path"] for e in out["extra"][:2])
    _heard(heard, 1, skipped=False, seconds=170.0, key=PL)
    dropped = MEMBERS[0]
    deck.take(PL, MEMBERS[1:], META, "laptop")  # убрали из подборки
    for path in (heard, waiting, dropped):
        deck.rename_path(path, "new/" + path)
    state = deck._load(PL)
    assert state["extra_heard"] == ["new/" + heard]
    assert state["extra"][:2] == ["new/" + heard, "new/" + waiting]
    assert state["gone"] == ["new/" + dropped]
