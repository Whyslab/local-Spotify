"""Вернуть заглушённое слово из чистой записи (adder/splice.py).

Песня здесь придуманная: шумовые «слоги» в полосе голоса поверх аккордов. Она
не повторяется, поэтому места двух записей находятся так же, как у настоящей.
"""

import json
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

from scipy.io import wavfile  # noqa: E402
from scipy.signal import butter, sosfiltfilt  # noqa: E402

from adder import analysis, clean_search, splice  # noqa: E402

RATE = 44100
SECONDS = 60
WORD = (30.0, 30.6)
OTHER_WORD = (45.0, 45.5)


def _song(seed: int):
    """(музыка, голос) — порознь, чтобы глушить только голос."""
    rng = np.random.default_rng(seed)
    t = np.arange(SECONDS * RATE) / RATE
    music = np.zeros(len(t))
    for start in np.arange(0, SECONDS, 0.5):
        part = slice(int(start * RATE), int((start + 0.5) * RATE))
        for note in rng.uniform(80, 1200, 3):
            music[part] += 0.03 * np.sin(2 * np.pi * note * t[part])
    noise = sosfiltfilt(
        butter(4, (300, 3000), "band", fs=RATE, output="sos"), rng.normal(size=len(t))
    )
    syllables = np.repeat(rng.uniform(0.5, 1.0, SECONDS * 5), RATE // 5)
    return music, 0.12 * noise / noise.std() * syllables


@pytest.fixture(scope="module")
def songs(tmp_path_factory):
    folder = tmp_path_factory.mktemp("songs")
    music, voice = _song(1)

    def save(name, x):
        wavfile.write(folder / f"{name}.wav", RATE, (x * 20000).clip(-32767, 32767).astype("int16"))
        return folder / f"{name}.wav"

    def muted(*places):
        quiet = voice.copy()
        for start, end in places:
            quiet[int(start * RATE) : int(end * RATE)] = 0
        return music + quiet

    clean = music + voice
    n = len(clean)
    faster = np.interp(np.arange(0, n - 1, 1.03), np.arange(n), clean)
    return {
        "file": save("file", muted(WORD, OTHER_WORD)),
        # тише, и вступление на 0,7 с длиннее
        "clean": save("clean", np.concatenate([np.zeros(int(0.7 * RATE)), clean * 0.6])),
        "tape": save("tape", faster),
        "same": save("same", muted(WORD, OTHER_WORD) * 0.8),
        "another": save("another", sum(_song(2))),
    }


def _loud(path: Path, start: float, end: float) -> float:
    x = splice.decode(path, RATE)[int(start * RATE) : int(end * RATE)]
    band = sosfiltfilt(butter(4, (300, 3000), "band", fs=RATE, output="sos"), x)
    return float(20 * np.log10(band.std() + 1e-9))


@pytest.mark.parametrize("donor", ["clean", "tape"])
def test_the_word_comes_back_and_the_rest_stays(songs, tmp_path, donor):
    out = tmp_path / "out.m4a"
    done = splice.rescue(songs["file"], songs[donor], out, [(29.9, 30.9)], [])
    assert len(done["places"]) == 1 and done["grade"] == splice.AT_WORD
    start, end = done["places"][0]
    assert WORD[0] - 0.5 < start < WORD[0] + 0.1 and WORD[1] - 0.1 < end < WORD[1] + 0.5
    assert _loud(out, 30.1, 30.5) > _loud(songs["file"], 30.1, 30.5) + 6
    assert abs(_loud(out, 30.1, 30.5) - _loud(songs["file"], 28, 29.5)) < 4  # не громче соседних
    a, b = splice.decode(songs["file"], RATE), splice.decode(out, RATE)
    assert abs(len(a) - len(b)) < 0.1 * RATE
    for at in (5, 20, 40, 55):  # вне вставки — тот же звук на том же месте
        x, y = (v[at * RATE : (at + 2) * RATE] for v in (a, b))
        assert np.corrcoef(x, y)[0, 1] > 0.98
    # Второе заглушённое место никто не называл — его и не тронули.
    assert abs(_loud(out, 45.1, 45.4) - _loud(songs["file"], 45.1, 45.4)) < 1
    assert not list(tmp_path.glob("*.flac"))


def test_a_line_of_the_lyrics_is_enough_to_look_there(songs, tmp_path):
    done = splice.rescue(songs["file"], songs["clean"], tmp_path / "o.m4a", [], [(44.0, 48.0)])
    assert [round(s) for s, _ in done["places"]] == [45] and done["grade"] == splice.IN_LINE


def test_nothing_known_takes_every_gap_and_says_it_is_not_sure(songs, tmp_path):
    done = splice.rescue(songs["file"], songs["clean"], tmp_path / "o.m4a", [], [])
    assert [round(s) for s, _ in done["places"]] == [30, 45] and done["grade"] == splice.SOMEWHERE


def test_a_word_named_at_a_wrong_place_is_found_where_the_voice_drops(songs, tmp_path):
    """Модель слуха ошибается местом: у пяти песен из двенадцати слово
    пропадало не там, где она показала, и годная версия отбрасывалась (25.12)."""
    wrong, line, out = [(10.0, 11.0)], [(44.0, 48.0)], tmp_path / "o.m4a"
    done = splice.rescue(songs["file"], songs["clean"], out, wrong, line)
    assert [round(s) for s, _ in done["places"]] == [45] and done["grade"] == splice.IN_LINE
    done = splice.rescue(songs["file"], songs["clean"], out, wrong, [])
    assert [round(s) for s, _ in done["places"]] == [30, 45] and done["grade"] == splice.SOMEWHERE


@pytest.mark.parametrize(
    ("donor", "words", "why"),
    [
        ("another", [(29.9, 30.9)], "другая запись"),
        ("same", [(29.9, 30.9)], "не слышно и в этой"),
        ("same", [], "не слышно и в этой"),
    ],
)
def test_no_word_no_file(songs, tmp_path, donor, words, why):
    out = tmp_path / "out.m4a"
    with pytest.raises(splice.Failed, match=why):
        splice.rescue(songs["file"], songs[donor], out, words, [])
    assert list(tmp_path.iterdir()) == []


def test_the_service_runs_it_as_a_process(songs, tmp_path, monkeypatch):
    seen = []

    def bounded(command):
        seen.append(command)
        return command

    monkeypatch.setattr(analysis, "bounded", bounded)
    out = tmp_path / "out.m4a"
    done = clean_search.splice(songs["file"], songs["clean"], out, [(29.9, 30.9)], [])
    assert len(done["places"]) == 1 and out.is_file() and len(seen) == 1
    refused = clean_search.splice(songs["file"], songs["another"], out, [], [])
    assert "другая запись" in refused["why"] and not out.exists()
    broken = clean_search.splice(songs["file"], tmp_path / "нет.m4a", out, [], [])
    assert "why" in broken and json.dumps(broken)


def test_a_hair_of_speed_is_evened_out_and_noise_is_not():
    """0,04 % к двухсотой секунде — 80 мс мимо; у одинаковых записей замер
    расходится до 0,00002 — их не пересчитывать."""
    assert splice.Speed(1.0004, 0.0, 1.0, 1.0).changed
    assert not splice.Speed(1.00002, 0.0, 1.0, 1.0).changed
