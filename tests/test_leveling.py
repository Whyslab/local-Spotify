"""Ровная громкость (adder/leveling.py): кривая подъёма тихих мест."""

import random
import subprocess

import pytest
from fastapi.testclient import TestClient

from adder import config, db, leveling, library, loudness, runtime
from adder.app import app

AUTH = {"Authorization": f"Bearer {config.API_TOKEN}"}


def _song(seed: int, n: int = 200) -> list[float]:
    """Громкость по секундам: куски по несколько секунд, от тишины до громкого."""
    rng = random.Random(seed)
    out: list[float] = []
    while len(out) < n:
        out += [rng.choice([-120.0, -45, -33, -28, -20, -14, -9, -7])] * rng.randint(1, 25)
    return [x + rng.uniform(-1, 1) for x in out[:n]]


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("gain", [-12.3, -9.0, -2.5, -0.2, 0.0, 4.0, None])
def test_what_is_always_true_of_a_curve(seed, gain):
    levels = _song(seed)
    curve = leveling.boost_curve(levels, gain)
    assert len(curve) == len(levels)
    allowed = min(leveling.BOOST_MAX, max(0.0, -(gain or 0.0)))
    for k, x in enumerate(curve):
        # Не громче записанного в файле и не больше потолка; тише не делает.
        assert 0 <= x <= allowed + 1e-9
        # Громкому месту и секунде рядом с ним подъёма нет.
        near = max(levels[max(0, k - 1) : k + 2]) + (gain or 0.0)
        if near >= leveling.FLOOR:
            assert x == 0
        # Поднятое не обгоняет порог: тихое не становится громче громкого.
        assert x == 0 or near + x <= leveling.FLOOR + 1e-9
        if k:
            assert x - curve[k - 1] <= leveling.RISE + 1e-9
            assert curve[k - 1] - x <= leveling.FALL + 1e-9


def test_a_quiet_opening_is_lifted_and_the_drop_is_not():
    levels = [-18.0] * 12 + [-8.0] * 60  # после поправки −10: −28 и −18
    curve = leveling.boost_curve(levels, -10.0)
    assert curve[0] == 6.0  # 0,8 · 8 дБ, но не больше потолка
    assert curve[11] == 0 and max(curve[12:]) == 0  # к удару уже снят


def test_a_short_pause_before_the_drop_stays_a_pause():
    levels = [-8.0] * 20 + [-40.0] + [-8.0] * 20
    assert max(leveling.boost_curve(levels, -10.0)) == 0


def test_the_written_curve_never_exceeds_the_measured_one():
    curve = leveling.boost_curve(_song(3), -9.3)
    text = leveling.encode(curve)
    assert not text.endswith("0")
    for k, x in enumerate(curve):
        written = (int(text[k], 36) if k < len(text) else 0) * leveling.STEP_DB
        assert x - leveling.STEP_DB < written <= x + 1e-6
    assert leveling.encode([0.0] * 30) == ""


def _tone(path, quiet: float):
    """10 с тихо, 10 с громко."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=1000:d=20:r=48000",
         "-af", f"volume='if(lt(t,10),{quiet},1)':eval=frame,volume=12dB", "-ac", "2",
         "-c:a", "aac", "-b:a", "192k", str(path)],
        check=True,
    )  # fmt: skip


@pytest.fixture()
def song(tmp_path, monkeypatch):
    root = tmp_path / "library"
    monkeypatch.setattr(config, "LIBRARY", root)
    path = root / "Artist" / "Singles" / "Song.m4a"
    _tone(path, 0.2)  # −14 дБ
    loudness.write(path, -9.0, 0.9)
    library.invalidate_library_index()
    db.db_init()
    yield path
    library.invalidate_library_index()


def test_seconds_are_measured_where_they_are(song):
    levels = leveling.second_levels(song)
    assert 20 <= len(levels) <= 21
    # Граница — на десятой секунде, без размазывания окна ebur128.
    assert levels[19] - levels[9] == pytest.approx(14, abs=0.5)
    assert levels[10] == pytest.approx(levels[15], abs=0.5)
    assert levels[0] == pytest.approx(levels[5], abs=0.5)


def test_the_library_is_measured_once_and_again_after_a_change(song):
    rel = "Artist/Singles/Song.m4a"
    assert leveling.backfill() == (1, 0)
    assert leveling.backfill() == (0, 0)
    first = leveling.fresh()[rel]
    assert first.startswith("c")  # шесть дБ с первой секунды

    # Звук заменили на том же месте: старая кривая больше не отдаётся.
    _tone(song, 1.0)
    loudness.write(song, -9.0, 0.9)
    library.invalidate_library_index()
    assert leveling.fresh() == {}
    assert leveling.backfill() == (1, 0)
    assert leveling.fresh() == {}  # ровный трек — поднимать нечего

    song.unlink()
    library.invalidate_library_index()
    other = song.with_name("Other.m4a")
    _tone(other, 1.0)
    library.invalidate_library_index()
    leveling.backfill()
    assert [r["path"] for r in db.db_query("SELECT path FROM levels")] == [
        "Artist/Singles/Other.m4a"
    ]


def test_waiting_downloads_go_first(song):
    """Загрузки ждут — обход уступает: процессор у сервера один на всех."""
    runtime.TASK_QUEUE.put((0, "give_way"))
    try:
        assert leveling.backfill() == (0, 0)
    finally:
        runtime.TASK_QUEUE.get_nowait()
    assert leveling.backfill() == (1, 0)


def test_an_unreadable_file_is_not_tried_every_ten_minutes(song, monkeypatch):
    monkeypatch.setattr(leveling, "second_levels", lambda path: None)
    assert leveling.backfill() == (1, 1)
    assert leveling.backfill() == (0, 0)
    assert leveling.fresh() == {}


def test_a_missing_ffmpeg_does_not_switch_a_track_off_for_good(song, monkeypatch):
    """Ревью 25.12: сбой запуска записывался как «кривой нет», и файл больше не меряли."""
    with monkeypatch.context() as m:
        m.setattr(leveling.subprocess, "run", _no_ffmpeg)
        assert leveling.backfill() == (0, 1)
    assert leveling.backfill() == (1, 0)
    assert leveling.fresh()


def _no_ffmpeg(*args, **kwargs):
    raise FileNotFoundError("ffmpeg")


def test_a_measurement_that_times_out_is_left_for_the_next_start(song, monkeypatch):
    calls = []

    def slow(command, **kwargs):
        calls.append(command)
        raise subprocess.TimeoutExpired(command, 120)

    monkeypatch.setattr(leveling, "_slow", set())
    monkeypatch.setattr(leveling.subprocess, "run", slow)
    assert leveling.backfill() == (0, 1)
    assert leveling.backfill() == (0, 0) and len(calls) == 1
    assert not db.db_query("SELECT * FROM levels")


def test_the_page_gets_the_curves_and_304_when_nothing_changed(song):
    leveling.backfill()
    client = TestClient(app)
    assert client.get("/api/levels").status_code == 401
    r = client.get("/api/levels", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["step"] == 0.5
    assert list(r.json()["curves"]) == ["Artist/Singles/Song.m4a"]
    again = client.get("/api/levels", headers={**AUTH, "If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and not again.content
