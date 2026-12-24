"""scripts/fcensor_audit.py: reading F_ckCensor's data, matching names, verdicts.

Offline: the README rows and list entries are small hand-made copies of the
real shapes (fetched 29.11.2026).
"""

import argparse
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

spec = importlib.util.spec_from_file_location(
    "fcensor_audit", Path(__file__).resolve().parents[1] / "scripts" / "fcensor_audit.py"
)
audit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = audit  # dataclasses look their module up
spec.loader.exec_module(audit)


@pytest.fixture(autouse=True)
def _no_real_folders(monkeypatch, tmp_path):
    """Every folder of the run is a real one by default; tests write to tmp."""
    for name in ("DATA", "STATE", "BACKUP", "WORK", "KEEP", "CLIPS", "LRC", "CACHE", "REPORT",
                 "LOCK"):  # fmt: skip
        monkeypatch.setattr(audit, name, tmp_path / "real-guard" / name.lower())
    monkeypatch.setattr(audit.ua, "BACKUP", tmp_path / "ua-backup")
    monkeypatch.setattr(audit.lyrics, "CACHE_DIR", tmp_path / "lyrics-cache")


README = """# Список замен

## Подменяемые треки

| | Название | Исполнители |
|:-:|---|---|
|  | Антидепрессант |  |
| <img src="x"> | [С\\*кси Брюнетка](https://music.yandex.ru/track/137804024) | [!nnoluvv](https://music.yandex.ru/artist/23210208) |
| <img src="x"> | [BADMAN (feat. UNEEK, Kai Angel)](https://music.yandex.ru/track/119890671) | [9mice](https://music.yandex.ru/artist/1), [UNEEK](https://music.yandex.ru/artist/2), [Kai Angel](https://music.yandex.ru/artist/3) |
| <img src="x"> | [ТРОЙНАЯ ЭСС](https://music.yandex.ru/track/555) | [163ONMYNECK](https://music.yandex.ru/artist/4) |
| <img src="x"> | [Веном](https://music.yandex.ru/track/601) | [Платина](https://music.yandex.ru/artist/5) |
| <img src="x"> | [Веном](https://music.yandex.ru/track/602) | [Платина](https://music.yandex.ru/artist/5) |

## Подменяемые альбомы

| | Название | Исполнители |
|:-:|---|---|
| <img src="x"> | [Альбом](https://music.yandex.ru/track/999) | [Кто-то](https://music.yandex.ru/artist/9) |
"""  # noqa: E501

TPL = "raw.githubusercontent.com/fcensor-data/FkCensorData_01/refs/heads/main/tracks/%%"
LISTING = {
    "sources": [
        {
            "tracksStorages": [
                {
                    "urlTemplate": TPL,
                    "trackIds": [
                        {"id": 137804024, "durationMs": 150000},
                        119890671,
                        555,
                        {"id": 601, "durationMs": 120000},
                        {"id": 602, "durationMs": 200000},
                        600000001000087,  # a restored track: no name in the README
                    ],
                },
                {"urlTemplate": "evil.example.com/%%", "trackIds": [999]},
            ],
            "tracks": {
                "119890671": {
                    "__fckCensor": {
                        "lyrics": "raw.githubusercontent.com/fcensor-data/FkCensorData/refs/heads/main/lyrics/119890671.lrc?v=1"
                    }
                },
                "555": {"__fckCensor": {"lyrics": "https://evil.example.com/x.lrc"}},
            },
        }
    ]
}


def entries():
    return audit.load_entries(LISTING, audit.parse_readme(README))


def test_readme_rows_keep_titles_artists_and_skip_albums():
    names = audit.parse_readme(README)
    assert names["137804024"] == ("С*кси Брюнетка", ["!nnoluvv"])
    assert names["119890671"][1] == ["9mice", "UNEEK", "Kai Angel"]
    assert "999" not in names  # the album table
    assert len(names) == 5  # the row without a link has no ID


def test_addresses_only_from_their_owner():
    assert audit.safe_url(TPL.replace("%%", "1")) == "https://" + TPL.replace("%%", "1")
    assert audit.safe_url("https://evil.example.com/x") is None
    assert audit.safe_url("raw.githubusercontent.com/someone-else/x") is None
    assert audit.safe_url("raw.githubusercontent.com/fcensor-data/../../x") is None
    assert audit.safe_url("raw.githubusercontent.com/fcensor-data/%2e%2e/x") is None
    assert audit.safe_url("raw.githubusercontent.com/fcensor-data/a/x.lrc?v=17") is not None
    assert audit.safe_url("raw.githubusercontent.com/fcensor-data/a/x?u=https://evil") is None
    found = entries()
    assert found["555"].lyrics is None
    evil = {
        "sources": [{"tracksStorages": [{"urlTemplate": "evil.example.com/%%", "trackIds": [555]}]}]
    }
    assert audit.load_entries(evil, audit.parse_readme(README))["555"].audio is None
    assert found["119890671"].lyrics.startswith(audit.ALLOWED)


def test_entries_carry_length_and_leave_unnamed_ones_out():
    found = entries()
    assert found["137804024"].seconds == 150.0
    assert found["119890671"].seconds is None
    assert "600000001000087" not in found


def test_fetch_refuses_foreign_addresses(tmp_path):
    with pytest.raises(ValueError):
        audit.fetch("https://evil.example.com/a.mp3", tmp_path / "a.mp3")


@pytest.mark.parametrize(
    ("artist", "title", "wanted"),
    [
        ("!nnoluvv", "Секси Брюнетка", "137804024"),  # an asterisk stands for letters
        ("9mice • UNEEK • Kai Angel", "BADMAN (БЕЗ МАТА)", "119890671"),
        ("163ONMYNECK", "ТРОЙНАЯ ЭСС (Альбом «NO OFFENCE», 2022)", "555"),
        ("163ONMYNECK", "ТРОЙНАЯ ЭСС prod. by Someone", "555"),
        ("163ONMYNECK", "ТРОЙНАЯ ЭСС ( , 2021)", "555"),
    ],
)
def test_names_match_through_the_uploaders_tails(artist, title, wanted):
    found = audit.find_entry(list(entries().values()), artist, title, None)
    assert [e.id for e in found][:1] == [wanted]


def test_no_match_for_another_artist_or_another_song():
    pool = list(entries().values())
    assert audit.find_entry(pool, "Кто-то другой", "BADMAN", None) == []
    assert audit.find_entry(pool, "!nnoluvv", "Брюнетка", None) == []
    assert audit.find_entry(pool, "!nnoluvv", "Сосиски Брюнетка", None) == []


def test_two_ids_for_one_song_the_closest_length_first():
    found = audit.find_entry(list(entries().values()), "Платина", "Веном", 199.0)
    assert [e.id for e in found] == ["602", "601"]


def test_marked_titles():
    assert audit.is_marked(Path("x/BADMAN (БЕЗ МАТА).m4a"), "BADMAN (БЕЗ МАТА)")
    assert audit.is_marked(Path("x/a.m4a"), "Мне по*уй")
    assert not audit.is_marked(Path("x/a.m4a"), "По кайфу (Без Цензуры)")


def compared(spots, overall=0.95, file_seconds=150.0, studio_seconds=150.0):
    return {"spots": spots, "overall": overall, "file_seconds": file_seconds,
            "studio_seconds": studio_seconds, "lag": 0.0}  # fmt: skip


@pytest.mark.parametrize(
    ("spots", "overall", "group"),
    [
        ([], 0.95, "same"),
        ([[40.0, 40.5, "file"]], 0.95, "muted"),  # censored only with a word in the text
        ([[40.0, 40.5, "studio"]], 0.95, "theirs-muted"),
        ([[40.0, 40.5, "file"], [60.0, 60.5, "studio"]], 0.95, "listen"),
        ([[10.0, 12.0, "other"], [20.0, 22.0, "other"]], 0.95, "listen"),
        ([[40.0, 40.5, "file"]], 0.5, "other-mix"),
    ],
)
def test_verdict(spots, overall, group):
    assert audit.verdict(compared(spots, overall))[0] == group


def write_cache(rel, payload):
    path = audit.lyrics._key(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_censored_text():
    assert audit.censored_text("none/at/all.m4a")  # nothing cached yet
    write_cache("a.m4a", {"found": True, "plain": "мне по*уй на всё"})
    assert audit.censored_text("a.m4a")
    write_cache("b.m4a", {"found": True, "plain": "чистый текст"})
    assert not audit.censored_text("b.m4a")
    write_cache("c.m4a", {"found": False})
    assert audit.censored_text("c.m4a")
    write_cache("d.m4a", {"found": True, "chosen": True, "plain": "свой текст"})
    assert not audit.censored_text("d.m4a")  # chosen by hand stays
    # «Текст убран» as the service writes it: the owner's decision.
    write_cache("e.m4a", {"found": False, "chosen": True, "removed": True})
    assert not audit.censored_text("e.m4a")
    # Synced only: the service keeps the words under "line".
    write_cache("f.m4a", {"found": True, "plain": "", "synced": [{"at": 1.0, "line": "бл***ь"}]})
    assert audit.censored_text("f.m4a")


def test_apply_lyrics_stores_a_chosen_text_and_keeps_a_clean_one():
    audit.LRC.mkdir(parents=True)
    (audit.LRC / "1.lrc").write_text("[00:01.00] раз\n[00:02.00] два\n[00:03.00] три\n", "utf-8")
    write_cache("clean.m4a", {"found": True, "plain": "уже чистый"})
    state = {
        "starred.m4a": {"lyrics_ready": True, "id": "1", "title": "T", "artist": "A"},
        "clean.m4a": {"lyrics_ready": True, "id": "1", "title": "T", "artist": "A"},
    }
    audit.apply_lyrics(state, argparse.Namespace(skip=None, only=None))
    stored = json.loads(audit.lyrics._key("starred.m4a").read_text("utf-8"))
    assert stored["chosen"] and stored["via"] == "fcensor" and len(stored["synced"]) == 3
    assert state["starred.m4a"]["lyrics_done"]
    assert json.loads(audit.lyrics._key("clean.m4a").read_text("utf-8"))["plain"] == "уже чистый"


def test_apply_leaves_a_changed_or_unapproved_file(tmp_path):
    root = tmp_path / "lib"
    (root / "A" / "Singles").mkdir(parents=True)
    track = root / "A" / "Singles" / "x.m4a"
    track.write_bytes(b"not really audio")
    audit.KEEP.mkdir(parents=True)
    (audit.KEEP / "7.mp3").write_bytes(b"also not audio")
    state = {
        "A/Singles/x.m4a": {"group": "censored", "id": "7", "stamp": [0, 0, 0, 0]},
    }
    args = argparse.Namespace(skip=None, only=None, db=tmp_path / "no.db")
    audit.apply(root, state, args)  # the stamp differs: changed since the check
    assert state["A/Singles/x.m4a"]["group"] == "censored"
    assert track.read_bytes() == b"not really audio"
    state["A/Singles/x.m4a"]["stamp"] = list(audit.ua._stamp(track.stat()))
    audit.apply(root, state, argparse.Namespace(skip=["A/Singles/x.m4a"], only=None, db=args.db))
    assert track.read_bytes() == b"not really audio"


def test_an_edit_cut_together_anew_is_found_chunk_by_chunk(monkeypatch):
    """«BADMAN (БЕЗ МАТА)»: 30 ms gone in the middle moves everything after it."""
    np = pytest.importorskip("numpy")
    rate = audit.LOCAL_RATE
    rng = np.random.default_rng(3)
    theirs = rng.standard_normal(40 * rate).astype(np.float32)
    cut = int(0.03 * rate)
    mine = np.concatenate([theirs[: 20 * rate], theirs[20 * rate + cut :]])
    sounds = {"mine": mine, "theirs": theirs}
    monkeypatch.setattr(audit.censor, "decode_mono", lambda path, rate=0: sounds[path.name])
    chunks = audit.local_alignment(Path("mine"), Path("theirs"))
    assert all(c[2] > 0.99 for c in chunks)
    before = [round(c[1], 3) for c in chunks if c[0] + audit.CHUNK_SECONDS <= 20]
    after = [round(c[1], 3) for c in chunks if c[0] >= 20]
    assert set(before) == {0.0}
    assert set(after) == {-0.03}  # the file's t is theirs' t + 0.03


def test_a_muted_place_counts_only_with_a_word_on_its_line():
    synced = [
        {"at": 10.0, "line": "обычная строка"},
        {"at": 20.0, "line": "тут сука слово"},
        {"at": 30.0, "line": "опять обычная"},
    ]
    spots = [[12.0, 12.5, "file"], [21.5, 22.0, "file"]]
    assert audit.words_at(spots, synced, lambda t: 0.0) == ["", "сука"]
    # The text is timed to their recording: the file's 25 s is their 21 s.
    assert audit.words_at([[25.0, 25.5, "file"]], synced, lambda t: 4.0) == ["сука"]


def test_apply_respects_what_was_decided_in_the_player(tmp_path, monkeypatch):
    database = tmp_path / "adder.db"
    assert audit.decided_to_keep(database) == set()
    con = sqlite3.connect(database)
    assert audit.decided_to_keep(database) == set()  # no such table yet
    con.execute("CREATE TABLE uncensored_decisions(path TEXT, decision TEXT)")
    con.executemany(
        "INSERT INTO uncensored_decisions VALUES (?, ?)",
        [("mine.m4a", "kept"), ("done.m4a", "replaced")],
    )
    con.commit()
    con.close()
    touched = []
    monkeypatch.setattr(audit, "to_m4a", lambda kept, staged: None)
    monkeypatch.setattr(audit.ua, "swap", lambda path, *rest, **kw: touched.append(path.name))
    audit.KEEP.mkdir(parents=True)
    state = {}
    for number, name in enumerate(("mine.m4a", "other.m4a")):
        (tmp_path / name).write_bytes(b"not really audio")
        (audit.KEEP / f"{number}.mp3").write_bytes(b"also not audio")
        stamp = list(audit.ua._stamp((tmp_path / name).stat()))
        state[name] = {"group": "censored", "id": str(number), "stamp": stamp}
    audit.apply(tmp_path, state, argparse.Namespace(skip=None, only=None, db=database))
    assert touched == ["other.m4a"]


def test_the_excerpt_of_an_edit_keeps_the_sound_of_their_recording(tmp_path, monkeypatch):
    """24.12.2026: отрывок «перемонтированной» песни резался из черновика для
    сверки (16 кГц, моно) — чистая версия звучала как телефон."""
    rate = 44100
    rng = np.random.default_rng(7)
    song = rng.normal(0, 0.1, (rate * 40, 2)).astype(np.float32)
    envelope = np.repeat(rng.uniform(0.2, 1.0, 160), rate // 4)[: len(song), None]
    song *= envelope.astype(np.float32)
    # Их монтаж: со второй половины всё на 0,6 с позже.
    gap = rng.normal(0, 0.05, (int(rate * 0.6), 2)).astype(np.float32)
    theirs = np.concatenate([song[: rate * 20], gap, song[rate * 20 :]])

    def write(path, sound):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(rate), "-ac", "2",
             "-i", "-", "-b:a", "320k", str(path)],
            input=sound.tobytes(), check=True, timeout=60,
        )  # fmt: skip
        return path

    mine = write(tmp_path / "mine.mp3", song)
    source = write(tmp_path / "source.mp3", theirs)
    monkeypatch.setattr(audit, "fetch", lambda _url, to: Path(shutil.copy2(source, to)))
    spots = [(8.0, 8.5, "other"), (30.0, 30.5, "other")]
    real = audit.censor.compare
    first = []

    def compare(path, other):
        # Первая сверка — «другое сведение», вторая — уже по разложенной копии.
        found = real(path, other)
        first.append(1)
        return {**found, "overall": 0.5 if len(first) == 1 else 0.9, "spots": spots}

    monkeypatch.setattr(audit.censor, "compare", compare)
    entry = audit.Entry(id="1", title="T", artists=["A"], seconds=40.0, audio="x", lyrics=None)
    result = audit.audit_one(
        "A/T.m4a", mine, {"duration": 40.0, "artist": "A", "title": "T"}, entry
    )
    assert result["group"] == "edited"
    assert len(result["clips"]) == 2
    for name in result["clips"]:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(audit.CLIPS / name), "-f", "f32le",
             "-ac", "2", "-ar", str(rate), "-"],
            capture_output=True, check=True, timeout=60,
        ).stdout  # fmt: skip
        clip = np.frombuffer(raw, np.float32).reshape(-1, 2)
        half = int(5.5 * rate)
        yours, other = clip[: half - 4000], clip[half + int(0.6 * rate) :][: half - 4000]
        n = min(len(yours), len(other))

        def high(sound, n=n):
            power = np.abs(np.fft.rfft(sound[:n, 0])) ** 2
            hz = rate / n
            return power[int(9000 / hz) : int(14000 / hz)].sum() / power.sum()

        assert high(other) > 0.5 * high(yours)  # верх на месте
        assert np.corrcoef(other[:, 0], other[:, 1])[0, 1] < 0.5  # и стерео
        # То же место песни: иначе сравнивать нечего.
        a, b = yours[:n].mean(1), other[:n].mean(1)
        cross = np.fft.irfft(np.fft.rfft(a, 2 * n) * np.conj(np.fft.rfft(b, 2 * n)))
        at = int(np.argmax(cross))
        assert min(at, 2 * n - at) < 0.05 * rate
