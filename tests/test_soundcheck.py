"""Проверка звука (adder/soundcheck.py): замер, «та же запись», замена, отказ."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

from adder import (  # noqa: E402
    config,
    db,
    enrich,
    ingest,
    library,
    repair,
    runtime,
    soundcheck,
    studio,
)

SR = 48000
SECONDS = 24
TRACK = "Artist/Singles/Song.m4a"
OWN, GOOD, MUTED = "ownownownow", "goodgoodgoo", "mutedmutedm"


def _song(seed: int = 1, seconds: int = SECONDS) -> np.ndarray:
    """Музыка для машины: шум во весь спектр, громкость ходит четыре раза в
    секунду — верх ходит вместе со всем. Каналы разные."""
    rng = np.random.default_rng(seed)
    n = seconds * SR
    common, side = rng.standard_normal(n), rng.standard_normal(n)
    steps = np.repeat(rng.uniform(0.15, 1.0, seconds * 4), SR // 4)
    x = np.stack([common + 0.5 * side, common - 0.5 * side], axis=1) * steps[:, None]
    return (0.08 * x).astype(np.float32)


def _lowpass(x: np.ndarray, hz: float) -> np.ndarray:
    from scipy.signal import butter, sosfiltfilt

    return sosfiltfilt(butter(12, hz, fs=SR, output="sos"), x, axis=0).astype(np.float32)


def _fade(power: float) -> np.ndarray:
    """Затухание последних шести секунд."""
    n = 6 * SR
    tail = np.linspace(1, 0, n, dtype=np.float32) ** power
    return np.concatenate([np.ones(SECONDS * SR - n, np.float32), tail])[:, None]


def _write(x: np.ndarray, path: Path, *codec: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
         *(codec or ("-c:a", "libopus", "-b:a", "160k")), "-f", "mp4", str(path)],
        input=x.tobytes(), check=True,
    )  # fmt: skip
    return path


def _junk(path: Path) -> Path:
    path.write_bytes(b"junk" * 100)
    return path


def _recoded(once: Path, path: Path) -> Path:
    """Как служба до 24.09.2026: Opus с YouTube — в AAC."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(once), "-c:a", "aac", "-b:a", "400k", str(path)],
        check=True,
    )  # fmt: skip
    return path


@pytest.fixture(scope="module")
def sounds(tmp_path_factory):
    """Одна песня в разных видах."""
    root = tmp_path_factory.mktemp("sounds")
    whole = _song()
    muted = whole.copy()
    muted[10 * SR : 10 * SR + SR // 3] *= 0.02  # треть секунды — одно слово
    bright = whole * 1.0
    bright += 0.8 * (whole - _lowpass(whole, 4000))
    painted = _lowpass(whole, 15600)
    hiss = np.random.default_rng(9).standard_normal(whole.shape).astype(np.float32)
    painted += 0.04 * (hiss - _lowpass(hiss, 15900))
    return {
        "whole": _write(whole, root / "whole.m4a"),
        "late": _write(np.concatenate([np.zeros((SR, 2), np.float32), whole]), root / "late.m4a"),
        "cut": _write(_lowpass(whole, 15500), root / "cut.m4a"),
        "mono": _write(np.repeat(whole.mean(1, keepdims=True), 2, axis=1), root / "mono.m4a"),
        "double": _write(whole, root / "double.m4a", "-c:a", "aac", "-b:a", "400k"),
        "twice": _recoded(_write(whole, root / "once.m4a"), root / "twice.m4a"),
        "muted": _write(muted, root / "muted.m4a"),
        "bright": _write(bright, root / "bright.m4a"),
        "painted": _write(painted, root / "painted.m4a"),
        "short": _write(whole[: -3 * SR], root / "short.m4a"),
        "extra": _write(np.concatenate([whole, _song(seed=7, seconds=2)]), root / "extra.m4a"),
        "before": _write(np.concatenate([_song(seed=8, seconds=3), whole]), root / "before.m4a"),
        "junk": _junk(root / "junk.m4a"),
        "other": _write(_song(seed=2), root / "other.m4a"),
        "faded": _write(_lowpass(whole, 15500) * _fade(2), root / "faded.m4a"),
        "slower": _write(whole * _fade(1), root / "slower.m4a"),
    }


# ---------------------------------------------------------------------------
# Замер
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "bad"),
    [("whole", []), ("cut", ["cut"]), ("mono", ["mono"]), ("double", ["double"]), ("muted", [])],
)
def test_the_measurement_names_what_is_wrong(sounds, name, bad):
    assert soundcheck.problems(soundcheck.measure(sounds[name])) == bad


def test_a_file_cut_far_below_is_still_cut(sounds, tmp_path):
    """Обрыв на 11 кГц: между 15 и 17 кГц перепада нет — там уже пусто."""
    file = _write(_lowpass(_song(), 11000), tmp_path / "deep.m4a")
    assert soundcheck.problems(soundcheck.measure(file)) == ["cut"]


def test_too_short_to_judge_is_not_bad(tmp_path):
    file = _write(_song(seconds=3), tmp_path / "jingle.m4a")
    assert soundcheck.problems(soundcheck.measure(file)) == []


def test_an_unreadable_file_is_an_error_not_a_verdict(tmp_path):
    (tmp_path / "bad.m4a").write_bytes(b"not audio")
    with pytest.raises(RuntimeError):
        soundcheck.measure(tmp_path / "bad.m4a")


# ---------------------------------------------------------------------------
# Та же запись и лучше ли она
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("old", ["cut", "mono", "double"])
def test_the_same_recording_is_recognised(sounds, old):
    for new in ("whole", "late"):
        ok, facts = soundcheck.same(sounds[old], sounds[new])
        assert ok, facts


@pytest.mark.parametrize(
    ("new", "why"),
    [
        ("muted", "местами звучит иначе"),  # заглушённое слово — треть секунды
        ("bright", "другой тембр"),
        ("short", "короче: часть песни пропала"),
        ("other", "другая запись"),
        ("extra", "длиннее: есть что-то ещё"),
        ("before", "длиннее: есть что-то ещё"),
    ],
)
def test_another_sound_is_refused(sounds, new, why):
    ok, facts = soundcheck.same(sounds["cut"], sounds[new])
    assert not ok and facts["why"] == why, facts


@pytest.mark.parametrize("mono", [False, True])
def test_a_word_taken_out_from_over_the_music_is_a_difference(tmp_path, mono):
    """Так делают «чистые» версии: слова нет, а музыка под ним идёт дальше."""
    music, voice = _song(seconds=40), _song(seed=11, seconds=40)
    full = music + voice * 10 ** (-6 / 20)
    clean = full.copy()
    for at, length in ((12, 0.2), (27, 0.4)):
        word = slice(at * SR, at * SR + int(length * SR))
        clean[word] = music[word]
    ours = np.repeat(full.mean(1, keepdims=True), 2, axis=1) if mono else _lowpass(full, 15500)
    old = _write(ours, tmp_path / "old.m4a")
    ok, facts = soundcheck.same(old, _write(full, tmp_path / "full.m4a"))
    assert ok, facts
    ok, facts = soundcheck.same(old, _write(clean, tmp_path / "clean.m4a"))
    assert not ok and facts["why"] == "местами звучит иначе"
    assert {12, 27} <= {round(s) for s in facts["spots"]}, facts


@pytest.mark.parametrize(
    ("usual", "there", "loud", "caught"),
    [
        (0.04, 0.24, 1.0, True),  # плохой файл: всё похоже на 0,96, а тут на 0,76
        (0.04, 0.16, 1.0, False),  # в пределах обычного
        (0.0005, 0.1, 1.0, True),  # почти копия — и мерка строже
        (0.0005, 0.02, 1.0, False),
        (0.0005, 0.9, 0.04, True),  # тихое место (−28 дБ) судится по соседям
        (0.0005, 0.9, 0.0005, False),  # а тишина — нет
    ],
)
def test_a_place_is_judged_against_its_surroundings(usual, there, loud, caught):
    """Доля чужого в отрезке — usual везде и there в одном месте."""
    rng = np.random.default_rng(4)
    rate, n = 16000, 40 * 16000
    x, noise = rng.standard_normal(n), rng.standard_normal(n)
    share = np.full(n, usual)
    share[20 * rate : 20 * rate + 4800] = there
    y = np.sqrt(1 - share) * x + np.sqrt(share) * noise
    volume = np.ones(n)
    volume[12 * rate : 28 * rate] = loud
    spots = soundcheck._odd(x * volume, y * volume, rate) / rate
    assert bool(len(spots)) is caught
    assert all(19.8 < s < 20.4 for s in spots), spots


@pytest.mark.parametrize("before", [True, False])
def test_added_silence_is_another_length(sounds, tmp_path, before):
    gap = np.zeros((6 * SR, 2), np.float32)
    longer = np.concatenate([gap, _song()] if before else [_song(), gap])
    ok, facts = soundcheck.same(sounds["cut"], _write(longer, tmp_path / "longer.m4a"))
    assert not ok and facts["why"] == "другая длина", facts


@pytest.mark.parametrize("what", ["silenced", "other", "dropped"])
def test_a_quiet_intro_counts_too(tmp_path, what):
    whole = _song(seconds=40)
    whole[: 10 * SR] *= 10 ** (-20 / 20)
    changed = whole.copy()
    if what == "silenced":
        changed[2 * SR : 8 * SR] = 0
    elif what == "other":
        changed[: 10 * SR] = _song(seed=5, seconds=10) * 10 ** (-20 / 20)
    else:
        changed = whole[10 * SR :]
    old = _write(_lowpass(whole, 15500), tmp_path / "old.m4a")
    assert soundcheck.same(old, _write(whole, tmp_path / "new.m4a"))[0]
    assert not soundcheck.same(old, _write(changed, tmp_path / "changed.m4a"))[0]


def test_a_longer_fade_out_is_the_same_recording(sounds):
    """«Знаешь, Таня»: у копии конец затихает медленнее. Обратное — потеря звука."""
    ok, facts = soundcheck.same(sounds["faded"], sounds["slower"])
    assert ok, facts
    ok, facts = soundcheck.same(sounds["slower"], sounds["faded"])
    assert not ok and facts["why"] == "местами звучит иначе", facts


def test_a_muted_word_in_our_own_file_is_also_a_difference(sounds):
    """Заглушено у нас, а у кандидата слово есть: запись не та же — решит человек."""
    ok, facts = soundcheck.same(sounds["muted"], sounds["whole"])
    assert not ok and 9.8 < facts["spots"][0] < 10.5, facts


def test_a_part_of_a_sample_is_made_up_for():
    """Полсотчёта у 4 кГц — четверть периода: без поправки та же запись теряла
    до 2 % сходства и пять верных замен из двадцати двух не проходили."""
    rng = np.random.default_rng(3)
    spectrum = np.fft.rfft(rng.standard_normal(1 << 16))
    spectrum[len(spectrum) // 2 :] = 0
    turn = np.arange(len(spectrum)) * 2j * np.pi / (1 << 16)
    x = np.fft.irfft(spectrum)
    for late in (0.45, -0.3, 0.0):
        y = np.fft.irfft(spectrum * np.exp(-turn * late))
        assert soundcheck._fraction(x, y) == pytest.approx(late, abs=0.03)
        back = soundcheck._shifted(y, soundcheck._fraction(x, y))
        assert np.corrcoef(x, back)[0, 1] > 0.9995


def test_better_means_fewer_faults_and_a_live_top(sounds):
    m = {name: soundcheck.measure(path) for name, path in sounds.items() if name != "junk"}
    assert all(soundcheck.better(m[bad], m["whole"]) for bad in ("cut", "mono", "double"))
    assert not soundcheck.better(m["whole"], m["whole"])  # нечего исправлять
    assert not soundcheck.better(m["cut"], m["mono"])  # один изъян на другой
    assert soundcheck.problems(m["painted"]) == []  # по спектру верх есть…
    assert not soundcheck.better(m["cut"], m["painted"])  # …но он не от этой музыки


def test_better_is_by_a_margin_and_at_no_cost():
    good = {"codec": "opus", "kbps": 140, "edge": 6.0, "top": -25.0, "side": -12.0, "alive": 0.9}
    cut, mono = {**good, "edge": 40.0}, {**good, "side": -60.0}
    double = {**good, "codec": "aac", "kbps": 400}
    assert all(soundcheck.better(old, good) for old in (cut, mono, double))
    # На волосок от границы — то же самое.
    assert not soundcheck.better({**good, "edge": 30.1}, {**good, "edge": 29.9})
    assert not soundcheck.better({**good, "side": -42.1}, {**good, "side": -41.9})
    # Одно исправлено, другое потеряно, хоть до «изъяна» и не дошло.
    assert not soundcheck.better(double, {**good, "side": -41.0})
    assert not soundcheck.better(double, {**good, "edge": 29.0})
    assert not soundcheck.better(cut, {**good, "side": -30.0})


# ---------------------------------------------------------------------------
# Трек фонотеки: от замера до замены и отката
# ---------------------------------------------------------------------------


@pytest.fixture
def track(sounds, monkeypatch):
    """Плохой файл в фонотеке, а на YouTube — версии ``offers``: {id: звук}."""
    db.db_init()
    offers: dict = {}
    asked: list[str] = []

    def put(name: str, source: str = OWN) -> None:
        target = config.LIBRARY / TRACK
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(sounds[name].read_bytes())
        ingest.write_tags(
            target, enrich.TrackInfo(album="Song", artists=["Artist"]), "Song", None, None
        )
        if source:
            ingest.write_source(target, f"https://www.youtube.com/watch?v={source}")
        library.invalidate_library_index()

    def download(found, into: Path) -> Path:
        asked.append(found.video_id)
        what = offers[found.video_id]
        if isinstance(what, Exception):
            raise what
        into.mkdir(parents=True, exist_ok=True)
        file = into / f"{found.video_id}.m4a"
        file.write_bytes(sounds[what].read_bytes())
        return file

    # Проверка появилась давно: трек из теста — новый.
    db.db_exec("INSERT INTO settings(key, value) VALUES ('sound_checks_since', '1')")
    monkeypatch.setattr(soundcheck, "REST", 0.0)
    monkeypatch.setattr(repair, "_download", download)
    monkeypatch.setattr(
        studio,
        "candidates",
        lambda artist, title: [
            studio.Found(i, "Song", ("Artist",), None, "upload") for i in offers if i != OWN
        ],
    )
    put.offers, put.asked = offers, asked
    return put


def _state() -> str:
    return (soundcheck._row(TRACK) or {}).get("state", "")


def _bytes() -> bytes:
    return (config.LIBRARY / TRACK).read_bytes()


def _steps() -> None:
    for _ in range(5):
        if not soundcheck.step():
            return


def test_a_good_track_is_left_alone(track):
    track("whole")
    _steps()
    assert _state() == "ok" and track.asked == []


def test_a_bad_track_gets_the_same_recording_and_can_be_returned(track):
    track("cut")
    was, before = _bytes(), library.row_for(TRACK)
    track.offers.update({MUTED: "muted", GOOD: "whole"})
    _steps()
    assert _state() == "replaced" and track.asked == [MUTED, GOOD]
    assert soundcheck.problems(soundcheck.measure(config.LIBRARY / TRACK)) == []
    after = library.row_for(TRACK)
    assert (after["title"], after["artist"], after["added"]) == (
        before["title"], before["artist"], before["added"],
    )  # fmt: skip
    assert GOOD in after["source"]
    shown = soundcheck.listing()
    assert shown["bad"] == [] and shown["fixed"][0]["was"] == ["срезан верх"]
    # Старый звук цел до байта, а возвращённый больше не трогается.
    assert (repair.BACKUP_DIR / TRACK).read_bytes() == was
    repair.undo(TRACK)
    track.asked.clear()
    _steps()
    assert _state() == "kept" and track.asked == []
    assert soundcheck.listing()["fixed"] == []
    assert soundcheck.listing()["bad"][0]["problems"] == ["срезан верх"]


def test_nothing_better_changes_nothing_and_waits_a_month(track):
    track("cut")
    was = _bytes()
    track.offers.update({MUTED: "muted", "bbbbbbbbbbb": "cut", "ccccccccccc": "other"})
    _steps()
    assert _state() == "none" and _bytes() == was
    assert len(track.asked) == 3
    row = soundcheck._row(TRACK)
    assert 29 * 86400 < row["next_at"] - time.time() <= 30 * 86400
    assert db.db_query("SELECT * FROM repair_swaps") == []
    # Через месяц — только новое: проверенное второй раз не качается.
    db.db_exec("UPDATE sound_checks SET next_at = 0")
    track.asked.clear()
    track.offers[GOOD] = "whole"
    _steps()
    assert track.asked == [GOOD] and _state() == "replaced"


def test_what_was_here_before_the_check_waits_to_be_asked(track):
    track("cut")
    track.offers[GOOD] = "whole"
    db.db_exec(
        "UPDATE settings SET value = ? WHERE key = 'sound_checks_since'", (str(time.time() + 60),)
    )
    _steps()
    assert _state() == "old" and track.asked == []
    assert soundcheck.listing()["bad"][0]["state"] == "old"
    assert soundcheck.search_old() == {"queued": 1}
    _steps()
    assert _state() == "replaced"


def test_editing_tags_does_not_start_the_search_again(track):
    track("cut")
    _steps()
    assert _state() == "none"
    due = soundcheck._row(TRACK)["next_at"]
    ingest.write_source(config.LIBRARY / TRACK, f"https://youtu.be/{OWN}")
    library.invalidate_library_index()
    _steps()
    assert _state() == "none" and soundcheck._row(TRACK)["next_at"] == due


def test_a_new_file_on_the_same_path_is_measured_anew(track):
    track("cut")
    _steps()
    track("whole")
    _steps()
    assert _state() == "ok"
    track("mono")
    _steps()
    assert json.loads(soundcheck._row(TRACK)["problems"]) == ["mono"]


def test_a_file_not_from_youtube_is_only_marked(track):
    track("cut", source="")
    track.offers[GOOD] = "whole"
    _steps()
    assert _state() == "own" and track.asked == []
    assert soundcheck.listing()["bad"][0]["state"] == "own"


def test_a_rich_aac_of_ones_own_is_not_a_fault(track):
    track("double", source="")
    _steps()
    assert _state() == "ok"


def test_our_own_old_recoding_is_known_without_a_link(track):
    """До сентября 2026 ссылку в файл не писали: пережатое выдаёт стена Opus."""
    track("twice", source="")
    track.offers[GOOD] = "whole"
    _steps()
    assert track.asked == [GOOD] and _state() == "replaced"


def test_the_twice_compressed_is_taken_again_from_its_own_video(track):
    track("double")
    track.offers[OWN] = "whole"
    _steps()
    assert track.asked == [OWN] and _state() == "replaced"


def test_a_track_being_repaired_is_not_touched(track):
    track("cut")
    track.offers[GOOD] = "whole"
    repair._insert(TRACK, "queued")
    _steps()
    assert track.asked == [] and _state() == "search"


def test_a_ban_stops_the_search_and_forgets_nothing(track, monkeypatch):
    track("cut")
    track.offers[GOOD] = ingest.YtDlpError("ERROR: HTTP Error 429: Too Many Requests")
    _steps()
    assert _state() == "search" and repair._users_turn()
    row = soundcheck._row(TRACK)
    assert json.loads(row["tried"]) == [] and row["next_at"] > time.time()


def test_when_the_search_is_silent_it_is_not_a_no(track, monkeypatch):
    track("cut")
    monkeypatch.setattr(studio, "candidates", lambda artist, title: None)
    _steps()
    assert _state() == "search"


def test_a_failed_swap_leaves_the_track_for_tomorrow(track, monkeypatch):
    track("cut")
    was = _bytes()
    track.offers[GOOD] = "whole"

    def broken(*args, **kwargs):
        raise OSError("диск полон")

    monkeypatch.setattr(repair, "_swap_in_place", broken)
    _steps()
    assert _state() == "search" and _bytes() == was
    assert json.loads(soundcheck._row(TRACK)["tried"]) == []


def test_a_named_video_is_tried_first_by_the_same_rules(track):
    track("cut")
    _steps()
    assert _state() == "none"
    track.offers.update({MUTED: "muted", GOOD: "whole"})
    soundcheck.suggest(TRACK, GOOD)
    track.asked.clear()
    _steps()
    assert track.asked == [GOOD] and _state() == "replaced"
    with pytest.raises(repair.Refused):
        soundcheck.suggest(TRACK, GOOD)  # хорошему треку замена не нужна


def test_adding_tracks_comes_first(track):
    track("cut")
    runtime.PROCESSING_URLS.add("https://youtu.be/x")
    try:
        assert soundcheck.step() is False and _state() == ""
    finally:
        runtime.PROCESSING_URLS.discard("https://youtu.be/x")


def test_a_deleted_track_is_forgotten(track):
    track("cut")
    soundcheck.check(library.row_for(TRACK))
    db.db_exec("INSERT INTO sound_checks(path, state) VALUES ('gone.m4a', 'none')")
    _steps()
    assert [r["path"] for r in db.db_query("SELECT path FROM sound_checks")] == [TRACK]


def _again() -> None:
    """Прошло время: всё отложенное — пора."""
    db.db_exec("UPDATE sound_checks SET next_at = 0, unread_until = 0")
    _steps()


def test_a_failed_reading_does_not_cancel_the_decision(track, monkeypatch):
    """Откатил замену, поправил теги, а файл один раз не прочёлся — решение в силе."""
    track("cut")
    track.offers[GOOD] = "whole"
    _steps()
    repair.undo(TRACK)
    _steps()
    assert _state() == "kept"
    ingest.write_source(config.LIBRARY / TRACK, f"https://youtu.be/{OWN}")
    library.invalidate_library_index()
    real = soundcheck.measure

    def broken(path):
        raise RuntimeError("не читается")

    monkeypatch.setattr(soundcheck, "measure", broken)
    _steps()
    assert _state() == "kept" and soundcheck._row(TRACK)["unread_until"] > time.time()
    monkeypatch.setattr(soundcheck, "measure", real)
    track.asked.clear()
    _again()
    assert _state() == "kept" and track.asked == []


def test_a_swap_whose_ending_was_not_written_is_still_ours(track, monkeypatch):
    """Служба остановилась между заменой и записью о ней: трек — в списке
    заменённых, а откат — решение навсегда."""
    track("cut")
    track.offers[GOOD] = "whole"
    real = soundcheck._put

    def locked(path, **fields):
        if fields.get("state") == "replaced":
            raise RuntimeError("database is locked")
        real(path, **fields)

    with monkeypatch.context() as m:
        m.setattr(soundcheck, "_put", locked)
        soundcheck.step()
        soundcheck.step()
    assert _state() == "swapping"
    _steps()
    assert _state() == "replaced" and len(soundcheck.listing()["fixed"]) == 1
    repair.undo(TRACK)
    track.asked.clear()
    _again()
    assert _state() == "kept" and track.asked == []


def test_a_failure_right_after_the_exchange_keeps_the_way_back(track, monkeypatch):
    """Файл уже новый, а запись об откате не закрылась (диск полон)."""
    track("cut")
    track.offers[GOOD] = "whole"
    real = repair._close_swap

    def broken(swap):
        raise OSError("диск полон")

    with monkeypatch.context() as m:
        m.setattr(repair, "_close_swap", broken)
        soundcheck.step()
        soundcheck.step()
    assert repair._close_swap is real and _state() == "swapping"
    track.asked.clear()
    _steps()
    assert _state() == "replaced" and repair.undoable() == [TRACK]
    repair.undo(TRACK)
    _again()
    assert _state() == "kept" and track.asked == []


def test_a_track_back_from_the_trash_keeps_its_decision(track):
    track("cut")
    track.offers[GOOD] = "whole"
    _steps()
    repair.undo(TRACK)
    _steps()
    file, aside = config.LIBRARY / TRACK, config.LIBRARY.parent / "aside.m4a"
    ingest.write_source(config.LIBRARY / TRACK, f"https://youtu.be/{OWN}")
    file.rename(aside)
    other = config.LIBRARY / "Artist/Singles/Other.m4a"
    other.write_bytes(aside.read_bytes())
    library.invalidate_library_index()
    soundcheck.step()
    aside.rename(file)
    other.unlink()
    library.invalidate_library_index()
    track.asked.clear()
    _again()
    assert _state() == "kept" and track.asked == []


def test_a_named_video_does_not_wait_for_the_first_round(track):
    track("cut")
    track.offers[GOOD] = "whole"
    soundcheck.suggest(TRACK, GOOD)
    second = config.LIBRARY / "Artist/Singles/Second.m4a"
    second.write_bytes((config.LIBRARY / TRACK).read_bytes())
    library.invalidate_library_index()
    soundcheck.step()
    assert _state() == "replaced" and soundcheck._row("Artist/Singles/Second.m4a") is None


def test_a_swap_that_did_not_happen_is_tried_again(track):
    track("cut")
    soundcheck.check(library.row_for(TRACK))
    row = soundcheck._row(TRACK)
    good = json.dumps({**json.loads(row["numbers"]), "edge": 1.0})
    soundcheck._put(
        TRACK, state="swapping", stamp="", numbers=good, was_numbers=row["numbers"]
    )  # fmt: skip
    track.offers[GOOD] = "whole"
    _steps()
    assert _state() == "replaced" and track.asked == [GOOD]


def test_a_broken_download_does_not_hide_the_good_one(track):
    track("cut")
    track.offers.update({"junkjunkjun": "junk", GOOD: "whole"})
    _steps()
    assert track.asked == ["junkjunkjun", GOOD] and _state() == "replaced"


def test_a_video_that_never_downloads_is_left_for_a_month(track):
    track("cut")
    track.offers[GOOD] = ingest.YtDlpError(
        "ERROR: unable to download video data: HTTP Error 403: Forbidden"
    )
    waits = []
    for _ in range(4):
        _again()
        waits.append(round((soundcheck._row(TRACK)["next_at"] - time.time()) / 3600))
    assert waits == [1, 6, 24, 720] and _state() == "none" and len(track.asked) == 4


def test_a_ban_is_not_an_attempt(track, monkeypatch):
    track("cut")
    track.offers[GOOD] = ingest.YtDlpError("ERROR: HTTP Error 429: Too Many Requests")
    monkeypatch.setattr(repair, "_users_turn", lambda: False)
    for _ in range(6):
        _again()
    assert _state() == "search" and soundcheck._row(TRACK)["attempts"] == 0


def test_a_library_out_of_sight_stops_the_round(track, monkeypatch):
    track("cut")
    soundcheck.check(library.row_for(TRACK))
    db.db_exec("INSERT INTO sound_checks(path, state) VALUES ('kept.m4a', 'kept')")
    monkeypatch.setattr(library, "library_index", lambda: [])
    assert soundcheck.step() is False
    assert len(db.db_query("SELECT path FROM sound_checks")) == 2


def test_a_file_that_is_there_but_not_in_the_index_keeps_its_decision(track):
    track("cut")
    (config.LIBRARY / "kept.m4a").write_bytes(b"not read now")
    db.db_exec("INSERT INTO sound_checks(path, state) VALUES ('kept.m4a', 'kept')")
    _steps()
    assert soundcheck._row("kept.m4a")["state"] == "kept"


def test_a_named_video_is_tried_even_if_not_measured_or_tried_before(track):
    track("cut")
    track.offers[MUTED] = "muted"
    soundcheck.suggest(TRACK, MUTED)  # ещё не измерен — измерит сам
    _steps()
    assert track.asked == [MUTED] and _state() == "none"
    soundcheck.suggest(TRACK, MUTED)
    _steps()
    assert track.asked == [MUTED, MUTED] and _state() == "none"


def test_a_video_named_during_the_search_is_not_lost(track, monkeypatch):
    track("cut")
    track.offers[MUTED] = "muted"
    real = repair._download

    def meanwhile(found, into):
        if found.video_id == MUTED:
            soundcheck._put(TRACK, hint=GOOD)
        return real(found, into)

    monkeypatch.setattr(repair, "_download", meanwhile)
    soundcheck.step()
    soundcheck.step()
    assert _state() == "search" and soundcheck._row(TRACK)["hint"] == GOOD


def test_asking_for_old_tracks_covers_the_unmeasured(track):
    track("cut")
    track.offers[GOOD] = "whole"
    db.db_exec(
        "UPDATE settings SET value = ? WHERE key = 'sound_checks_since'", (str(time.time() + 60),)
    )
    soundcheck.search_old()
    _steps()
    assert _state() == "replaced"


def test_new_rules_judge_the_old_sound_again(track, monkeypatch):
    track("cut")
    with monkeypatch.context() as m:
        m.setattr(soundcheck, "problems", lambda found: [])
        _steps()
    assert _state() == "ok"
    monkeypatch.setattr(soundcheck, "VERSION", soundcheck.VERSION + 1)
    soundcheck.step()
    assert _state() == "search"


def test_a_compilation_is_not_decoded(tmp_path, monkeypatch):
    file = _write(_song(seconds=6), tmp_path / "long.m4a")
    monkeypatch.setattr(soundcheck, "LONGEST", 5)
    monkeypatch.setattr(soundcheck, "_pieces", lambda *a: pytest.fail("раскодировал"))
    assert soundcheck.problems(soundcheck.measure(file)) == []
