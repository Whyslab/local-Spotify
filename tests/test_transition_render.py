"""scripts/render_transition.py: связка перехода «как диджей».

Главное свойство связки — её края. Плеер находит, где играет трек A, по
началу связки и подводит трек B под её конец; если края хоть немного не тот
звук, переход «заикнётся». Поэтому края сверяются с самими треками, а выбор
способа перехода — числами.

Треки здесь искусственные: ровный бас-барабан в известном темпе, тарелка и
аккорд. На них librosa находит удары без сомнений, и тест проверяет сведение,
а не чутьё librosa на настоящей музыке (его слышно в пробе, а не в тесте).
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("librosa")
pytest.importorskip("scipy")
pytest.importorskip("soundfile")

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "render_transition.py"
spec = importlib.util.spec_from_file_location("render_transition", SCRIPT)
assert spec and spec.loader
rt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rt)

SR = rt.SR


def make_track(
    path: Path,
    tempo: float,
    seconds: float,
    intro: float = 0.0,
    level: float = 0.3,
    soft: float = 0.0,
    fade_out: float = 0.0,
    silence: float = 0.0,
):
    """Бас-барабан на каждую долю с ``intro`` секунды, до неё — один аккорд.

    soft — первые столько секунд вчетверо тише (вступление, которое B играет
    под A); fade_out — столько секунд в конце трек затихает до нуля; silence —
    столько секунд пустоты дописано после конца музыки."""
    rng = np.random.default_rng(int(tempo * 10 + intro))
    n = int(seconds * SR)
    t = np.arange(n) / SR
    pad = 0.15 * (np.sin(2 * np.pi * 220 * t) + np.sin(2 * np.pi * 277 * t + 1)) * level
    x = pad.copy()
    beat = 60.0 / tempo
    k = int(0.12 * SR)
    kick = np.sin(2 * np.pi * 55 * np.arange(k) / SR) * np.exp(-np.arange(k) / (0.03 * SR))
    # Хвост гаснет до нуля: обрезанный на 0,12 с щёлкал, и с новыми numpy и
    # librosa щелчок проходил порог «удара» — трек стучал там, где бочки нет.
    tail = int(0.03 * SR)
    kick[-tail:] *= np.linspace(1.0, 0.0, tail)
    hat = rng.standard_normal(int(0.01 * SR)) * np.hanning(int(0.01 * SR)) * 0.3
    at = intro
    while at < seconds - 0.2:
        i = int(at * SR)
        x[i : i + k] += kick[: n - i] * 2.5 * level
        x[i : i + len(hat)] += hat[: n - i] * level
        at += beat
    if soft:
        x[: int(soft * SR)] *= 0.25
    if fade_out:
        m = int(fade_out * SR)
        x[-m:] *= np.linspace(1.0, 0.0, m)
    x *= min(1.0, 0.98 / np.abs(x).max())  # громкий трек — у самого предела, но не за ним
    x = np.concatenate([x, np.zeros(int(silence * SR))])
    stereo = np.stack([x, x * 0.9], axis=1).astype(np.float32)
    raw = path.with_suffix(".wav")
    import soundfile as sf

    sf.write(raw, stereo, SR, subtype="FLOAT")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-c:a", "aac", "-b:a", "256k", str(path)],
        check=True,
    )
    raw.unlink()
    return path


def lag_and_residual(x, y):
    """Сдвиг y относительно x (отсчёты) и остаток после совмещения, дБ.

    Связка читает трек с перемоткой после -i (с начала файла), как и проверка,
    поэтому сдвиг должен быть ровно 0."""
    a, b = x[:, 0].astype(np.float64), y[:, 0].astype(np.float64)
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    m = 2000
    c = np.fft.irfft(np.fft.rfft(a, 2 * n) * np.conj(np.fft.rfft(b, 2 * n)))
    c = np.concatenate([c[-m:], c[: m + 1]])
    lag = int(np.argmax(c)) - m
    if lag >= 0:
        a, b = a[lag:], b[: n - lag]
    else:
        a, b = a[: n + lag], b[-lag:]
    resid = a - b
    return lag, 20 * np.log10(np.sqrt(np.mean(resid**2)) / np.sqrt(np.mean(a**2)) + 1e-12)


NEAR = 0  # края — те же отсчёты, без сдвига


def whole(path, start, length):
    """Кусок трека, прочитанного целиком с начала — без перемотки внутри AAC."""
    x = rt.decode(path, 0.0, start + length + 1.0)
    return x[int(round(start * SR)) : int(round((start + length) * SR))]


@pytest.fixture(scope="module")
def tracks(tmp_path_factory):
    d = tmp_path_factory.mktemp("tracks")
    return {
        "a120": make_track(d / "a120.m4a", 120, 70),
        "b123": make_track(d / "b123.m4a", 123, 60),
        "b123_intro": make_track(d / "b123i.m4a", 123, 60, intro=8.0),
        "b150": make_track(d / "b150.m4a", 150, 60),
        # Аккорд с первой секунды, первый удар — через 0,3 с: затакт.
        "b150_pickup": make_track(d / "b150p.m4a", 150, 60, intro=0.3),
        "b150_late": make_track(d / "b150l.m4a", 150, 60, intro=6.0),
        "loud": make_track(d / "loud.m4a", 123, 60, level=1.0),
        "b123_soft": make_track(d / "b123s.m4a", 123, 60, soft=10.0),
        "a120_fade": make_track(d / "a120f.m4a", 120, 70, fade_out=12.0),
        # Темп далеко от A, первые 20 с — тихо: под коротким стыком был бы провал.
        "b150_quiet": make_track(d / "b150q.m4a", 150, 60, soft=20.0),
    }


def render(tracks, a, b, parts=None, **extra):
    job = {"a": str(tracks[a]), "b": str(tracks[b]), "tempo_a": None, "tempo_b": None, **extra}
    return rt.render(job, parts=parts)


# ---------------- Выбор способа (числа) ----------------


def test_a_beatless_intro_is_played_whole_without_stretching():
    d = rt.choose(120, 123, True, True, first_beat_b=8.0, voice_b=12.0)
    assert d["case"] == "intro"
    # A уходит раньше голоса и барабана (за четверть секунды), не дольше 16 ударов.
    assert d["fade"] == pytest.approx(min(16 * 0.5, rt.INTRO_MAX, 8.0 - 0.25))


def test_the_overlap_lasts_until_b_comes_in_full_but_not_past_its_voice():
    # Удар 0.5 с. B входит в силу на 8,5 с: 16 ударов от первого (+2) — влезает 16.
    d = rt.choose(120, 120, True, True, first_beat_b=0.5, voice_b=None, rise_b=8.5)
    assert (d["case"], d["beats"]) == ("beatmatch", 16)
    # Тихое вступление длинное — 32 удара (16 с), но не дольше BLEND_MAX.
    assert rt.choose(120, 120, True, True, 0.5, None, rise_b=20.0)["beats"] == 32
    assert rt.choose(60, 60, True, True, 0.5, None, rise_b=60.0)["beats"] == 16
    # Голос раньше: от первого удара до голоса 6 с = 12 ударов — влезает 8.
    assert rt.choose(120, 120, True, True, 0.5, 6.5, rise_b=20.0)["beats"] == 8
    # B сразу в полную силу — короткое наложение, 4 удара.
    assert rt.choose(120, 120, True, True, 0.5, None, rise_b=0.5)["beats"] == 4
    # Где B входит в силу, неизвестно: 8 ударов.
    assert rt.choose(120, 120, True, True, 0.5, None)["beats"] == 8


def test_a_voice_right_away_gets_a_short_cut():
    d = rt.choose(120, 120, True, True, first_beat_b=0.3, voice_b=1.0)
    assert (d["case"], d["together"], d["reason"]) == ("cut", 1, "voice")


def test_tempos_too_far_apart_are_not_stretched():
    d = rt.choose(112, 144, True, True, first_beat_b=0.3, voice_b=20.0)
    assert (d["case"], d["factor"], d["reason"]) == ("cut", 1.0, "tempo")


def test_a_short_cut_in_close_tempo_still_matches_the_tempo():
    """Голос у B сразу — стык короткий, но и на нём удары не должны расходиться."""
    d = rt.choose(120, 123, True, True, first_beat_b=0.3, voice_b=1.0)
    assert d["case"] == "cut" and d["factor"] == pytest.approx(123 / 120)


def test_double_and_half_tempo_count_as_close():
    d = rt.choose(80, 161, True, True, first_beat_b=0.3, voice_b=None)
    assert d["case"] == "beatmatch"
    assert d["tempo_b"] == pytest.approx(80.5)


# ---------------- Сведение (звук) ----------------


@pytest.mark.parametrize(
    ("b", "case"), [("b123", "beatmatch"), ("b123_intro", "intro"), ("b150", "cut")]
)
def test_the_edges_of_the_bridge_are_the_tracks_themselves(tracks, b, case):
    bridge, plan = render(tracks, "a120", b)
    assert plan["case"] == case
    lead = int(plan["lead"] * SR)
    a = whole(tracks["a120"], plan["a_from"], plan["lead"])
    lag, resid = lag_and_residual(a[:lead], bridge[:lead])
    assert abs(lag) <= NEAR and resid < -30, (lag, resid)
    solo = round(plan["b_solo_at"] * SR)
    # Первые 20 мс — шов после растянутого куска; дальше — сам B.
    skip = int(0.03 * SR)
    b_ref = whole(tracks[b], plan["b_from"] + skip / SR, 4.0)
    lag, resid = lag_and_residual(b_ref, bridge[solo + skip : solo + skip + len(b_ref)])
    assert abs(lag) <= NEAR and resid < -30, (lag, resid)
    assert plan["length"] == pytest.approx(len(bridge) / SR, abs=1e-5)


def test_the_tempo_of_b_is_matched_only_while_they_overlap(tracks):
    _, plan = render(tracks, "a120", "b123")
    assert plan["stretch"] == pytest.approx(123 / 120, rel=0.01)
    assert plan["beats"] in (4, 8, 16, 32)


def test_the_beatless_intro_plays_under_a_from_the_start_of_the_mix(tracks):
    """Вступление B без барабана звучит под A с первого отсчёта перехода, и
    наложение не короче 4 с. С самого начала файла — не обязательно: длинное
    вступление v3 укорачивает, чтобы наложение кончалось на первом ударе B."""
    parts = {}
    _, plan = render(tracks, "a120", "b123_intro", parts=parts)
    assert plan["case"] == "intro"
    assert plan["b_solo_at"] - plan["lead"] >= 4.0, plan
    head = parts["b"][: SR // 2]
    assert np.sqrt(np.mean(head**2)) > 1e-3


def test_the_overlap_ends_before_the_voice(tracks):
    # Голос B на 7-й секунде, а вступление тихое 10 с: наложение — до голоса.
    _, plan = render(tracks, "a120", "b123_soft", voice_b=7.0)
    assert plan["case"] == "beatmatch"
    # Наложение кончается к голосу (не позже) и не раньше чем за 8 ударов до него:
    # число ударов — из ряда 32/16/8/4, остаток ряда уходит в запас.
    assert -0.01 <= plan["solo_before_voice"] <= 8 * 60 / 123 + 0.01, plan


def test_replaygain_is_in_the_bridge(tracks):
    bridge, plan = render(tracks, "a120", "b123", gain_a=-6.0)
    lead = int(plan["lead"] * SR)
    a = rt.decode(tracks["a120"], plan["a_from"], plan["lead"])
    ratio = np.sqrt(np.mean(bridge[:lead] ** 2)) / np.sqrt(np.mean(a[:lead] ** 2))
    assert ratio == pytest.approx(10 ** (-6 / 20), rel=0.01)
    # Поправка вверх не применяется — как в плеере.
    assert rt.gain_factor(4.0) == 1.0


def test_two_loud_tracks_together_do_not_clip(tracks):
    bridge, plan = render(tracks, "loud", "loud")
    lead, solo = int(plan["lead"] * SR), int(plan["b_solo_at"] * SR)
    assert np.abs(bridge[lead:solo]).max() <= rt.CEILING + 1e-6
    # Края не тронуты ограничителем — по ним плеер стыкуется.
    lead = int(plan["lead"] * SR)
    a = rt.decode(tracks["loud"], plan["a_from"], plan["lead"])
    assert lag_and_residual(a[:lead], bridge[:lead])[1] < -30


def test_the_script_writes_flac_and_prints_the_plan(tracks, tmp_path):
    out = tmp_path / "x.flac"
    job = {"a": str(tracks["a120"]), "b": str(tracks["b123"]), "out": str(out)}
    run = subprocess.run(
        [sys.executable, str(SCRIPT)], input=json.dumps(job), capture_output=True, text=True
    )
    assert run.returncode == 0, run.stdout + run.stderr
    plan = json.loads(run.stdout)
    assert plan["version"] == rt.VERSION and out.stat().st_size > 10_000
    import soundfile as sf

    info = sf.info(out)
    assert info.samplerate == SR and info.frames == round(plan["length"] * SR)


def test_a_failure_is_one_json_line_and_a_nonzero_exit(tmp_path):
    job = {"a": str(tmp_path / "missing.m4a"), "b": str(tmp_path / "x.m4a"), "out": "x"}
    run = subprocess.run(
        [sys.executable, str(SCRIPT)], input=json.dumps(job), capture_output=True, text=True
    )
    assert run.returncode == 1
    assert "error" in json.loads(run.stdout)


def _kicks(part, offset=0.0, rel=0.3):
    """Секунды атак бас-барабана в части перехода (A или B порознь — их
    отдаёт render(parts=...)), от начала связки: offset — где часть в ней."""
    from scipy.signal import butter, sosfiltfilt

    sos = butter(4, 100, btype="lowpass", fs=SR, output="sos")
    low = np.abs(sosfiltfilt(sos, part[:, 0].astype(np.float64)))
    hop = int(0.002 * SR)
    env = low[: len(low) // hop * hop].reshape(-1, hop).max(axis=1)
    above = env > env.max() * rel
    rises = np.nonzero(above[1:] & ~above[:-1])[0] + 1
    return [offset + r * hop / SR for r in rises]


@pytest.mark.parametrize("voice_b", [None, 0.6], ids=["together4", "voice-right-away"])
def test_the_first_beat_of_b_lands_on_a_beat_of_a(tracks, voice_b):
    """15.11.2026, «заикание»: B входил в сетку A первым звуком, и затакт
    (0,3 с до первого удара) сдвигал его удары мимо ударов A."""
    parts = {}
    bridge, plan = render(tracks, "a120", "b150_pickup", parts=parts, voice_b=voice_b)
    assert plan["case"] == "cut"
    (first, *_) = _kicks(parts["b"], plan["lead"])
    # Удары A в его файле — ровно каждые 0,5 с; в связке время A = a_from + t.
    phase = (plan["a_from"] + first) % 0.5
    assert min(phase, 0.5 - phase) < 0.02, (first, phase)
    # И звук B до удара (аккорд затакта) в связке есть, а не срезан: B
    # звучит в связке с (b_solo_at − b_from) — за 0,3 с до своего удара.
    b_sound = plan["b_solo_at"] - plan["b_from"]
    assert abs(first - b_sound - 0.3) < 0.03, (first, b_sound)


def test_a_long_start_without_drums_is_not_cut_off_for_the_beat(tracks):
    """Первый удар B на 6-й секунде, голос сразу: подвести удар под удар A
    можно, только срезав начало B — а с ним первые слова. Тогда B входит
    первым звуком, как раньше (рецензент 15.11)."""
    bridge, plan = render(tracks, "a120", "b150_late", voice_b=0.6)
    assert plan["case"] == "cut"
    # Из B в переходе сыграно меньше секунды — с самого его начала.
    assert plan["b_from"] < 1.0, plan


def test_a_track_without_beats_still_gets_a_bridge(tracks):
    """Без ударов librosa отвечает темпом 0: сведение не делит на него, а
    просто не подгоняет темп."""
    import numpy as np

    def no_beats(x, prior):
        return 0.0, np.array([])

    job = {"a": str(tracks["a120"]), "b": str(tracks["b123"]), "tempo_a": None, "tempo_b": None}
    bridge, plan = rt.render(job, beats_hook=no_beats)
    assert plan["stretch"] == 1.0
    assert plan["length"] == pytest.approx(len(bridge) / SR, abs=1e-5)


# ---------------- Аудит 23.11.2026: что слышалось на 150 парах ----------------


def test_the_start_of_a_cut_keeps_the_bass_of_a_no_click(tracks):
    """Басы A срезались фильтром разом на первом отсчёте перехода — щелчок в
    60 из 102 «cut». Теперь басы A в начале перехода — его же басы, а уходят
    они плавно на первом ударе B."""
    parts = {}
    bridge, plan = render(tracks, "a120", "b150", parts=parts)
    assert plan["case"] == "cut"
    lead = int(plan["lead"] * SR)
    a = whole(tracks["a120"], plan["a_from"] + plan["lead"], 0.3)
    low = rt.low_band
    lag, resid = lag_and_residual(low(a), low(parts["a"][: len(a)]))
    assert abs(lag) <= NEAR and resid < -30, (lag, resid)
    step = abs(float(bridge[lead, 0] - bridge[lead - 1, 0]))
    typical = float(np.median(np.abs(np.diff(bridge[lead - 2000 : lead + 2000, 0]))))
    assert step < 8 * typical + 1e-4, (step, typical)


def test_the_fade_out_of_a_is_replaced_by_b(tracks):
    """Связка в затухание A проваливалась по громкости: переход — до него."""
    _, plan = render(tracks, "a120_fade", "b123")
    a_len = rt.duration(tracks["a120_fade"])
    mix_end = plan["a_from"] + plan["b_solo_at"]  # где по A кончается переход
    # Из 12 с затухания громким (до −9 дБ от обычного) остаётся ~4,5 с.
    assert plan["a_dropped"] >= 5.0, plan
    assert mix_end <= a_len - 5.0, (mix_end, a_len)


def test_two_tracks_together_are_not_louder_than_either(tracks):
    """«Сначала громко, потом тихо»: сумма двух треков на стыке была громче
    обоих на 2–7 LU. Теперь — не громче прямой между ними (+1 LU допуск)."""
    bridge, plan = render(tracks, "loud", "loud")
    lead, solo = int(plan["lead"] * SR), int(plan["b_solo_at"] * SR)
    before = float(rt.lufs(rt.power_curve(bridge[lead - 3 * SR : lead], 3.0))[0])
    after = float(rt.lufs(rt.power_curve(bridge[solo : solo + 3 * SR], 3.0))[0])
    level = rt.lufs(rt.power_curve(bridge[lead:solo], 1.0))
    assert level.max() <= max(before, after) + 1.5, (level.max(), before, after)


def test_kicks_stay_together_through_a_long_overlap(tracks):
    """Галоп: удары B уплывали от ударов A к концу наложения (медиана 39 мс).
    На 16+ ударах каждый удар B — рядом с ударом A."""
    parts = {}
    _, plan = render(tracks, "a120", "b123_soft", parts=parts)
    assert plan["case"] == "beatmatch" and plan["beats"] >= 16, plan
    # Удары A в его файле — ровно каждые 0,5 с; часть B начинается в связке на
    # lead. Удары B — по тарелке на каждой доле: басы B входят лишь посередине.
    import librosa

    mono = parts["b"].mean(axis=1)
    env = librosa.onset.onset_strength(y=mono, sr=SR, hop_length=128)
    frames = librosa.onset.onset_detect(onset_envelope=env, sr=SR, hop_length=128, backtrack=False)
    # Порог отсекает тихие ранние доли вступления: проверяется громкая часть.
    frames = frames[env[frames] >= 0.4 * env[frames].max()]
    kb = librosa.frames_to_time(frames, sr=SR, hop_length=128) + plan["a_from"] + plan["lead"]
    assert len(kb) >= 8, kb
    phase = kb % 0.5
    worst = float(np.max(np.minimum(phase, 0.5 - phase)))
    assert worst < 0.012, (worst, kb)


def _job(tracks, a, b, **extra):
    return {"a": str(tracks[a]), "b": str(tracks[b]), "tempo_a": None, "tempo_b": None, **extra}


def test_a_skipped_quiet_start_enters_b_on_its_beat(tracks):
    """Пропуск тихого начала B (как AutoMix, решение пользователя 23.11): B
    входит на долю (удары каждые 0,4 с с нуля), за 20 мс до неё; края связки —
    сам B с новой позиции."""
    job = _job(tracks, "a120", "b150_quiet", voice_b=16.0)
    bridge, plan, _, _ = rt._render(job, None, {}, 2.0)
    assert plan["b_skip"] > 2.0, plan
    phase = (plan["b_skip"] + 0.02) % 0.4
    assert min(phase, 0.4 - phase) < 0.03, plan
    solo = round(plan["b_solo_at"] * SR)
    b_ref = whole(tracks["b150_quiet"], plan["b_from"] + 0.03, 3.0)
    lag, resid = lag_and_residual(b_ref, bridge[solo + int(0.03 * SR) :])
    assert lag == 0 and resid < -30, (lag, resid)


def test_the_skip_never_cuts_into_the_voice(tracks):
    job = _job(tracks, "a120", "b150_quiet", voice_b=9.0)
    _, plan, _, _ = rt._render(job, None, {}, 2.0)
    assert 0 < plan["b_skip"] <= 9.0 - 2 * 0.4 + 1e-6, plan
    assert plan["voice_b"] == pytest.approx(9.0, abs=0.01)


def test_the_skip_is_taken_only_where_it_fills_a_hole(tracks, monkeypatch):
    """Второй вариант (с пропуском) — только при провале в переходе глубже
    HOLE_DB, и только если провал стал мельче на 3 дБ: пропуск вслепую делал
    хуже в 10 парах из 34 (аудит 23.11)."""
    calls = []

    def fake(holes):
        def _render(job, hook, parts, keep):
            calls.append(keep)
            hole = holes[0] if keep is None else holes[1]
            return np.zeros((1, 2)), {"b_skip": 0.0 if keep is None else 5.0}, hole, 3.0

        return _render

    for holes, taken, tries in [
        ((4.0, 0.0), False, 1),
        ((9.0, 7.0), False, 2),
        ((9.0, 2.0), True, 2),
    ]:
        calls.clear()
        monkeypatch.setattr(rt, "_render", fake(holes))
        _, plan = rt.render({"a": "x", "b": "y"})
        assert (plan["b_skip"] > 0) == taken and len(calls) == tries, (holes, plan, calls)


def test_without_a_known_voice_the_start_of_b_is_never_skipped(tracks):
    _, plan, _, _ = rt._render(_job(tracks, "a120", "b150_quiet"), None, {}, 2.0)
    assert plan["b_skip"] == 0, plan


def test_a_quiet_start_covered_by_a_long_overlap_is_kept(tracks):
    """Где длинное наложение и так накрывает тихое начало, пропускать нечего."""
    _, plan = render(tracks, "a120", "b123_soft")
    assert plan["b_skip"] == 0, plan


# ---------------- 02.12.2026: «эхо-уход» A при далёких темпах ----------------


def test_far_tempos_echo_out_a_then_b_alone(tracks):
    """Жалоба «резко»: при далёких темпах A не обрывается на первом ударе B, а
    уходит повторами в своём темпе — каждый тише, и к концу стыка их нет."""
    parts = {}
    _, plan = render(tracks, "a120", "b150", parts=parts)
    assert plan["case"] == "cut" and plan["reason"] == "tempo"
    assert plan["echo"] is True
    top = parts["a"] - rt.low_band(parts["a"])
    half = int(0.25 * SR)  # полудоля при 120
    entry = len(top) - 8 * half  # первый удар B — за 4 удара до конца стыка

    def db(lo, hi):
        return 20 * np.log10(float(np.sqrt(np.mean(top[lo:hi] ** 2))) + 1e-12)

    dry = db(max(0, entry - 2 * half), entry)  # стык бывает на пару отсчётов короче
    after = [db(entry + k * half, entry + (k + 1) * half) for k in range(1, 6)]
    assert -15 < after[0] - dry < -3, (dry, after)  # эхо слышно, но тише A
    assert after[0] > -60
    assert all(b <= a + 1.0 for a, b in zip(after, after[1:], strict=False)), after
    assert float(np.abs(parts["a"][-int(0.01 * SR) :]).max()) < 1e-4


def test_no_echo_without_a_beat_grid_or_in_close_tempo(tracks):
    """Без найденных ударов темп выдуман — эхо повторяло бы случайный кусок."""

    def no_beats(x, prior):
        return 0.0, np.array([])

    job = {"a": str(tracks["a120"]), "b": str(tracks["b150"]), "tempo_a": None, "tempo_b": None}
    _, plan = rt.render(job, beats_hook=no_beats)
    assert plan["echo"] is False
    _, plan = render(tracks, "a120", "b123")
    assert plan["echo"] is False


# ---------------- Оценка связки: мерки аудита переходов ----------------
#
# Служба пишет её в журнал для каждой сведённой связки (adder/transitions.py):
# провал, всплеск, щелчок — как у стенда 150 пар. Здесь связки искусственные:
# ровный шум, в который подложена одна известная беда.

QPLAN = {"lead": 4.0, "b_solo_at": 10.0, "case": "intro"}


def noise_bridge(seconds=20.0, level=0.2, seed=7):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal((int(seconds * SR), 2)) * level).astype(np.float32)


def test_a_steady_bridge_is_clean():
    q = rt.assess(noise_bridge(), QPLAN, {})
    assert q["flags"] == [], q
    assert abs(q["dip"]) < 1.5 and abs(q["bump"]) < 1.5 and abs(q["jump"]) < 1.0, q


def test_a_hole_in_the_overlap_is_a_dip():
    x = noise_bridge()
    x[int(6 * SR) : int(8 * SR)] *= 0.05  # −26 дБ на две секунды посреди наложения
    q = rt.assess(x, QPLAN, {})
    assert "dip" in q["flags"] and q["dip"] > 10, q
    assert "bump" not in q["flags"], q


def test_an_overlap_louder_than_both_tracks_is_a_bump():
    x = noise_bridge()
    x[int(5 * SR) : int(9 * SR)] *= 2.0  # +6 дБ
    q = rt.assess(x, QPLAN, {})
    assert "bump" in q["flags"] and q["bump"] > 4, q
    assert "dip" not in q["flags"], q


def test_a_step_at_the_start_of_the_mix_is_a_click():
    x = noise_bridge(level=0.01)
    x[int(4 * SR) :, :] += 0.4  # отсчёт прыгает на шве — щелчок
    q = rt.assess(x, QPLAN, {})
    assert "click" in q["flags"] and q["click"] > rt.CLICK_BAD, q


def test_a_real_bridge_carries_its_quality(tracks):
    _, plan = render(tracks, "a120", "b123")
    q = plan["quality"]
    assert isinstance(q["flags"], list) and "error" not in q, q
    for name in ("dip", "bump", "jump", "click", "peak"):
        assert isinstance(q[name], float), q
    # Синтетические треки ровные: сведение без провала и щелчка.
    assert "dip" not in q["flags"] and "click" not in q["flags"], q


def test_a_failed_assessment_does_not_fail_the_bridge(tracks, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("сломано")

    monkeypatch.setattr(rt, "assess", broken)
    bridge, plan = render(tracks, "a120", "b123")
    assert len(bridge) > 0
    assert plan["quality"]["flags"] == [] and "сломано" in plan["quality"]["error"]


@pytest.mark.parametrize("silence", [40.0, 64.0, 130.0])
def test_emptiness_at_the_end_of_the_file_is_not_played(tmp_path, tracks, silence):
    """«Yamakasi» (15.12.2026): после музыки 64 с пустоты, и переход ждал конца
    файла. Теперь он там же, где у этого трека без пустоты."""
    padded = make_track(tmp_path / "padded.m4a", 120, 70, silence=silence)
    job = {"b": str(tracks["b123"]), "tempo_a": None, "tempo_b": None}
    _, plan = rt.render({**job, "a": str(padded)})
    _, plain = rt.render({**job, "a": str(tracks["a120"])})
    assert plan["a_from"] + plan["lead"] < 70.0, plan
    assert abs(plan["a_from"] - plain["a_from"]) < 1.0, (plan["a_from"], plain["a_from"])
    assert plan["quality"]["jump"] < 20, plan["quality"]


def test_the_end_of_sound_is_found_in_a_wholly_silent_file(tmp_path):
    empty = make_track(tmp_path / "empty.m4a", 120, 5, level=0.0, silence=90.0)
    assert rt.audible_end(empty, 95.0) == 95.0
