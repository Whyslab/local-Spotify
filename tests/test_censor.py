"""Сверка студийной записи с клипом (adder/censor.py, разбор 19.11.2026).

Звук синтетический: «бас» (синус) + «голос» (шум в полосе 300–3400 Гц). В
«студийной» голос на секунду заглушён — как приглушают слово.
"""

import subprocess
from pathlib import Path

import numpy as np
import pytest

from adder import censor

SR = 16000


def _write(path: Path, x: np.ndarray) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-",
         "-c:a", "pcm_s16le", str(path)],
        input=x.astype(np.float32).tobytes(), check=True,
    )  # fmt: skip
    return path


def _song(seconds=40, seed=1):
    """(бас, голос): в полосе голоса есть и инструменты, но голос в басе не тонет."""
    from scipy.signal import butter, sosfiltfilt

    rng = np.random.default_rng(seed)
    t = np.arange(seconds * SR) / SR
    beat = 0.3 * np.sin(2 * np.pi * 60 * t) * (1 + np.sin(2 * np.pi * 2 * t)) / 2
    beat += 0.05 * (np.sin(2 * np.pi * 440 * t) + np.sin(2 * np.pi * 660 * t))
    sos = butter(4, [400, 3000], btype="band", fs=SR, output="sos")
    voice = sosfiltfilt(sos, rng.normal(0, 1, len(t)))
    voice *= 0.2 / np.sqrt(np.mean(voice**2))
    return beat, voice


def test_a_word_muted_in_the_studio_recording_is_found_in_its_place(tmp_path):
    bass, voice = _song()
    muted = voice.copy()
    muted[20 * SR : 21 * SR] *= 0.05  # слово на 0:20 заглушено
    clip = _write(tmp_path / "clip.wav", bass + voice)
    studio = _write(tmp_path / "studio.wav", bass + muted)

    compared = censor.compare(clip, studio)

    assert compared["overall"] > 0.9
    assert abs(compared["lag"]) < 0.05
    studio_muted = [s for s in compared["spots"] if s[2] == "studio"]
    assert studio_muted, compared["spots"]
    assert all(19 <= s[0] <= 21.5 for s in studio_muted)


def test_the_place_is_told_in_studio_time_when_the_clip_has_an_intro(tmp_path):
    bass, voice = _song()
    muted = voice.copy()
    muted[20 * SR : 21 * SR] *= 0.05
    intro = np.random.default_rng(7).standard_normal(5 * SR) * 0.2  # 5 с сцены в клипе
    clip = _write(tmp_path / "clip.wav", np.concatenate([intro, bass + voice]))
    studio = _write(tmp_path / "studio.wav", bass + muted)

    compared = censor.compare(clip, studio)

    assert 4.9 < compared["lag"] < 5.1
    synced = [{"at": 10.0, "line": "Просто строка"}, {"at": 19.5, "line": "Курим дурь"},
              {"at": 23.0, "line": "Дальше"}]  # fmt: skip
    verdict = censor.judge(compared, synced)
    assert not verdict.take_studio
    assert "курим" in verdict.why.lower() and "0:2" in verdict.why


def _compare(monkeypatch, file_audio, studio_audio):
    """Без файлов: звук отдаётся прямо сверке."""
    decoded = {"file": file_audio.astype(np.float32), "studio": studio_audio.astype(np.float32)}
    monkeypatch.setattr(censor, "decode_mono", lambda path: decoded[path.name])
    return censor.compare(Path("file"), Path("studio"))


def _mute(voice, *spots):
    voice = voice.copy()
    for start, end in spots:
        voice[int(start * SR) : int(end * SR)] *= 0.05
    return voice


def test_words_muted_in_the_file_are_told_from_ones_muted_in_the_studio(monkeypatch):
    beat, voice = _song(30)
    compared = _compare(monkeypatch, beat + _mute(voice, (10, 10.6), (20, 20.4)), beat + voice)
    assert {s[2] for s in compared["spots"]} == {"file"}, compared["spots"]
    assert [int(s[0]) for s in compared["spots"]] == [10, 20]


def test_the_same_sound_has_no_different_places(monkeypatch):
    beat, voice = _song(30)
    compared = _compare(monkeypatch, beat + voice, beat + voice)
    assert compared["spots"] == [] and compared["overall"] == 1.0
    assert (compared["head"], compared["tail"], compared["lag"]) == (0.0, 0.0, 0.0)


def test_an_extra_scene_is_counted_and_silence_around_the_song_is_not(monkeypatch):
    beat, voice = _song(30)
    scene = np.random.default_rng(5).normal(0, 0.1, 6 * SR)
    compared = _compare(monkeypatch, np.concatenate([beat + voice, scene]), beat + voice)
    assert compared["tail"] == pytest.approx(6, abs=0.2)
    padded = np.concatenate([np.zeros(3 * SR), beat + voice, np.zeros(2 * SR)])
    compared = _compare(monkeypatch, padded, beat + voice)
    assert (compared["head"], compared["tail"]) == (0.0, 0.0)


def test_a_different_intro_is_not_a_muted_word(monkeypatch):
    """«Альтуха»: у студийной первые две секунды без голоса — это вступление, а
    не заглушённое слово; такое же место в середине песни — заглушённое."""
    beat, voice = _song(30)
    compared = _compare(monkeypatch, beat + voice, beat + _mute(voice, (0.5, 2)))
    assert {s[2] for s in compared["spots"]} == {"other"}, compared["spots"]
    compared = _compare(monkeypatch, beat + voice, beat + _mute(voice, (12.5, 14)))
    assert {s[2] for s in compared["spots"]} == {"studio"}, compared["spots"]


def test_another_mix_all_the_way_is_not_the_same_recording(monkeypatch):
    """«Манхэттен»: 0,52 в целом, тихие места повсюду — другое сведение."""
    beat, voice = _song(30)
    _, other_voice = _song(30, seed=2)
    compared = _compare(monkeypatch, beat + voice * 0.3, beat + other_voice)
    assert compared["overall"] < censor.SAME_MIX


SPOT = {"overall": 0.95, "lag": 0.0, "spots": [[30.0, 30.5, "studio"]]}
LINES = [{"at": 25.0, "line": "Вступление"}, {"at": 29.5, "line": "Окси переводит меня в слоу"},
         {"at": 33.0, "line": "Конец"}]  # fmt: skip


def test_judge_takes_the_clip_when_the_studio_is_quiet_on_a_drug_line():
    assert not censor.judge(SPOT, LINES).take_studio


def test_judge_takes_the_studio_when_the_quiet_place_has_no_such_word():
    lines = [{**line, "line": "Обычные слова"} for line in LINES]
    assert censor.judge(SPOT, lines).take_studio


def test_judge_takes_the_studio_when_only_the_clip_is_quiet():
    compared = {**SPOT, "spots": [[30.0, 30.5, "file"]]}
    assert censor.judge(compared, LINES).take_studio


def test_judge_leaves_another_mix_to_the_owner():
    verdict = censor.judge({**SPOT, "overall": 0.5}, LINES)
    assert not verdict.take_studio and "проверь" in verdict.why


def test_judge_takes_the_clip_when_the_studio_is_quiet_on_a_swear_word():
    """3 из 13 подтверждённых заглушённых строк — только мат (разбор 19.11.2026)."""
    lines = [{**line, "line": "Но мне похуй вообще"} for line in LINES]
    assert not censor.judge(SPOT, lines).take_studio


def test_a_long_difference_on_a_drug_line_is_left_to_the_owner():
    """Заглушённая фраза длиннее 3 с — место «other», не «studio»."""
    verdict = censor.judge({**SPOT, "spots": [[29.0, 33.5, "other"]]}, LINES)
    assert not verdict.take_studio and "проверь" in verdict.why


def test_a_clip_much_longer_than_the_studio_is_not_kept_unchecked():
    """Клип со сценами на 7:45 не ложится в фонотеку вместо песни на 2:41."""
    compared = {**SPOT, "overall": 0.3, "file_seconds": 465.0, "studio_seconds": 161.0}
    verdict = censor.judge(compared, LINES)
    assert verdict.take_studio and "не сверена" in verdict.why


def test_a_quiet_place_far_after_the_last_line_is_not_its_word():
    lines = [{"at": 10.0, "line": "Вступление"}, {"at": 29.5, "line": "Курим дурь"}]
    assert censor.judge({**SPOT, "spots": [[90.0, 90.5, "studio"]]}, lines).take_studio
