"""scripts/quality_audit.py: срезанные частоты, клиппинг и сбои чтения."""

import importlib.util
from pathlib import Path

from mutagen.mp4 import MP4

FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tagged(path: Path, artist: str, title: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(FIXTURE.read_bytes())
    audio = MP4(path)
    audio["\xa9ART"] = [artist]
    audio["\xa9nam"] = [title]
    audio.save()
    return path


def _ffmpeg(*args):
    import subprocess

    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def test_quality_audit_flags_16khz_cutoff_and_clipping(tmp_path):
    """Три трека: целый шум (Opus в .m4a, как фонотека), шум со стеной на
    16 кГц (как AAC с YouTube) и перегруженный синус (срезанные пики)."""
    import pytest

    pytest.importorskip("scipy")
    quality_audit = _load("quality_audit")
    lib = tmp_path / "lib"
    (lib / "A" / "Singles").mkdir(parents=True)
    noise = "anoisesrc=d=40:c=pink:r=48000:a=0.3:seed=1"
    _ffmpeg("-f", "lavfi", "-i", noise, "-ac", "2", "-c:a", "libopus", "-b:a", "160k",
            "-f", "mp4", str(lib / "A" / "Singles" / "full.m4a"))  # fmt: skip
    _ffmpeg("-f", "lavfi", "-i", noise, "-af", "firequalizer=gain='if(gt(f,16000),-120,0)'",
            "-ac", "2", "-c:a", "aac", "-b:a", "128k", str(lib / "A" / "Singles" / "cut.m4a"))  # fmt: skip
    _ffmpeg("-f", "lavfi", "-i", "sine=f=220:d=40:r=48000", "-af", "volume=12",
            "-ac", "2", "-c:a", "flac", "-sample_fmt", "s16",
            str(lib / "A" / "Singles" / "loud.flac"))  # fmt: skip

    # Громкий мастер после сжатия: выше предела, но без плоских верхушек — не клиппинг.
    _ffmpeg("-f", "lavfi", "-i", noise, "-af", "volume=8", "-ac", "2", "-c:a", "libopus", "-sample_fmt", "flt",
            "-b:a", "160k", "-f", "mp4", str(lib / "A" / "Singles" / "hot.m4a"))  # fmt: skip

    report = {row["path"]: row for row in quality_audit.audit(lib)}
    hot = report["A/Singles/hot.m4a"]
    assert hot["peak"] > 1.0 and hot["over_full_scale"] > 0 and hot["flags"] == [], hot

    full = report["A/Singles/full.m4a"]
    assert full["codec"] == "opus" and full["sample_rate"] == 48000
    assert full["flags"] == []
    cut = report["A/Singles/cut.m4a"]
    assert cut["codec"] == "aac"
    assert "cut16" in cut["flags"] and cut["above16_db"] < quality_audit.CUT_DB
    assert cut["advice"] == "upgrade_audio.py"
    loud = report["A/Singles/loud.flac"]
    assert "clipped" in loud["flags"] and loud["clipped_samples"] >= quality_audit.CLIP_SAMPLES
    assert "clipped" not in full["flags"] and "clipped" not in cut["flags"]
    # Только чтение: файлы те же.
    assert sorted(p.name for p in lib.rglob("*.*")) == [
        "cut.m4a",
        "full.m4a",
        "hot.m4a",
        "loud.flac",
    ]


def test_quality_audit_hears_a_soft_cut(tmp_path):
    """Верх срезан на 35 дБ, а не до нуля: средняя полоса этого не видит."""
    import pytest

    pytest.importorskip("scipy")
    qa = _load("quality_audit")
    soft = "firequalizer=gain='if(gt(f,15800),-35,0)'"
    _ffmpeg("-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:r=48000:a=0.3:seed=3", "-af", soft,
            "-ac", "2", "-c:a", "libopus", "-b:a", "160k", "-f", "mp4", str(tmp_path / "soft.m4a"))  # fmt: skip
    row = qa.check(tmp_path / "soft.m4a", tmp_path)
    assert row["above16_db"] > qa.CUT_DB and row["edge_db"] >= qa.EDGE_DB
    assert "cut16" in row["flags"] and row["advice"] == "other source"


def test_quality_audit_clipping_numbers_and_odd_files(tmp_path):
    """Рецензия 09.10: чистый басовый синус у предела в 16 битах — не обрезка;
    обрезанный и потом приглушённый мастер — обрезка; обрезка в одном канале
    считается; спектр белого шума даёт расчётные числа; короткий и битый файл
    не роняют проход, у битого — причина от ffmpeg."""
    import json

    import pytest

    pytest.importorskip("scipy")
    qa = _load("quality_audit")
    lib = tmp_path / "lib"
    (lib / "A").mkdir(parents=True)
    a = lib / "A"
    s16 = ["-c:a", "flac", "-sample_fmt", "s16"]
    _ffmpeg("-f", "lavfi", "-i", "anoisesrc=d=30:c=white:r=48000:a=0.3:seed=2",
            "-ac", "1", *s16, str(a / "white.flac"))  # fmt: skip
    _ffmpeg("-f", "lavfi", "-i", "sine=f=40:d=60:r=48000", "-af", "volume=7.96",
            "-ac", "1", *s16, str(a / "subbass.flac"))  # fmt: skip
    _ffmpeg("-f", "lavfi", "-i", "sine=f=220:d=20:r=48000",
            "-af", "volume=12,aformat=sample_fmts=s16,volume=0.891",
            "-ac", "1", *s16, str(a / "lowered.flac"))  # fmt: skip
    _ffmpeg("-f", "lavfi", "-i", "sine=f=220:d=20:r=48000,volume=12",
            "-f", "lavfi", "-i", "sine=f=330:d=20:r=48000,volume=4",
            "-filter_complex", "[0][1]join=inputs=2:channel_layout=stereo",
            *s16, str(a / "left.flac"))  # fmt: skip
    _ffmpeg("-f", "lavfi", "-i", "sine=f=440:d=3:r=48000", *s16, str(a / "short.flac"))
    (a / "broken.mp3").write_bytes(b"not audio at all" * 100)
    out = tmp_path / "report.jsonl"

    assert qa.main([str(lib), "--json", str(out)]) == 0
    report = {row["path"]: row for row in map(json.loads, out.read_text().splitlines())}
    assert len(report) == 6

    white = report["A/white.flac"]
    # Полосы 16.5-19 и 19.5-21 кГц против 1-16 кГц у ровного спектра: 2.5/15 и 1.5/15.
    assert white["above16_db"] == pytest.approx(-7.8, abs=1.0)
    assert white["above19_db"] == pytest.approx(-10.0, abs=1.0)
    assert white["flags"] == []
    assert report["A/subbass.flac"]["clipped_samples"] == 0
    assert report["A/subbass.flac"]["flags"] == []
    assert "clipped" in report["A/lowered.flac"]["flags"]
    left = report["A/left.flac"]
    assert "clipped" in left["flags"] and left["channels"] == 2
    assert (
        report["A/short.flac"]["flags"] == [] and report["A/short.flac"]["above16_db"] is not None
    )
    broken = report["A/broken.mp3"]
    assert broken["flags"] == ["unreadable"]
    assert "returned non-zero" not in broken["error"] and broken["error"].strip()


def test_quality_audit_refuses_a_missing_library_and_keeps_rows_on_a_crash(tmp_path, monkeypatch):
    import json

    import pytest

    pytest.importorskip("scipy")
    qa = _load("quality_audit")
    assert qa.main([str(tmp_path / "nowhere"), "--json", str(tmp_path / "r.jsonl")]) == 2
    (tmp_path / "empty").mkdir()
    assert qa.main([str(tmp_path / "empty")]) == 2
    with pytest.raises(SystemExit):
        qa.main([str(tmp_path / "empty"), "--limit", "0"])

    lib = tmp_path / "lib"
    for name in ("a", "b"):
        _tagged(lib / "X" / f"{name}.m4a", "X", name)
    real = qa.check
    calls = []

    def check(path, root):
        calls.append(path)
        if len(calls) == 2:
            raise KeyboardInterrupt  # остановили посреди прохода
        return real(path, root)

    monkeypatch.setattr(qa, "check", check)
    out = tmp_path / "r.jsonl"
    with pytest.raises(KeyboardInterrupt):
        qa.main([str(lib), "--json", str(out)])
    assert [json.loads(line)["path"] for line in out.read_text().splitlines()] == ["X/a.m4a"]
