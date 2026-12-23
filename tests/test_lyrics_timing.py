"""Бегущие строки для текстов без времени (adder/lyrics_timing.py, п. 28)."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from adder import censor, config, ear, library, lyrics, lyrics_timing

PATH = "A/Singles/a.m4a"
LINES = [
    "Первая строчка этой песни",
    "Вторая идёт следом за ней",
    "Третья строка ничего не ждёт",
    "Четвёртая знает куда идти",
    "Пятая любит долгие ночи",
    "Шестая закроет эту дверь",
    "Седьмая вернётся домой",
    "Восьмая последняя в песне",
]


def sung(lines, start=10.0, every=4.0, word=0.4):
    """Что услышит модель, если всё расслышит."""
    out = []
    for i, line in enumerate(lines):
        for k, w in enumerate(line.split()):
            at = start + every * i + word * k
            out.append((" " + w, at, at + word))
    return out


def without(heard, *numbers):
    """Строк с этими номерами модель не расслышала."""
    dropped = set(numbers)
    return [h for h in heard if int((h[1] - 10.0 + 0.01) // 4) not in dropped]


@pytest.fixture()
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(lyrics, "CACHE_DIR", tmp_path / "lyrics")
    monkeypatch.setattr(config, "LIBRARY", tmp_path / "lib")
    sound = tmp_path / "lib" / PATH
    sound.parent.mkdir(parents=True)
    sound.write_bytes(b"sound")
    rows = [{"path": PATH, "artist": "A", "title": "a", "duration": 60.0, "added": 1}]
    monkeypatch.setattr(library, "library_index", lambda: rows)

    def put(**kw):
        entry = {"found": True, "synced": [], "plain": "\n".join(LINES), "rules": 2, **kw}
        lyrics._write(PATH, entry)

    def get():
        return json.loads(lyrics._key(PATH).read_text(encoding="utf-8"))

    put()
    return type(
        "Cache",
        (),
        {"put": staticmethod(put), "get": staticmethod(get), "rows": rows, "sound": sound},
    )


def test_every_line_gets_the_time_its_first_word_was_heard():
    synced, quality = lyrics_timing.fit(LINES, sung(LINES), 60)
    assert [s["line"] for s in synced] == LINES
    assert [s["at"] for s in synced] == pytest.approx([10 + 4 * i for i in range(8)])
    assert quality == {"lines": 1.0, "words": 1.0, "gap": 0, "first": True}


def test_misheard_and_extra_words_do_not_move_the_lines():
    heard = [(w.replace("строчка", "сточка"), s, e) for w, s, e in sung(LINES)]
    heard = [(" ага", 2.0, 2.4), (" эй", 9.0, 9.4), *heard, (" субтитры", 50.0, 51.0)]
    synced, _ = lyrics_timing.fit(LINES, heard, 60)
    assert [s["at"] for s in synced] == pytest.approx([10 + 4 * i for i in range(8)])


def test_a_line_heard_from_the_middle_starts_before_that_word():
    heard = [h for h in sung(LINES) if h[1] != pytest.approx(18.0)]  # «Третья» не расслышана
    synced, _ = lyrics_timing.fit(LINES, heard, 60)
    assert 17.9 < synced[2]["at"] < 18.4


def test_unheard_lines_stand_between_the_heard_ones():
    synced, quality = lyrics_timing.fit(LINES, without(sung(LINES), 0, 3), 60)
    at = [s["at"] for s in synced]
    assert quality["lines"] == 0.75 and at[1] == pytest.approx(14)
    assert at[0] == pytest.approx(10) and 18 < at[3] < 26
    assert at == sorted(at)


def test_too_little_heard_leaves_the_text_without_times():
    synced, quality = lyrics_timing.fit(LINES, without(sung(LINES), 1, 3, 5), 60)
    assert synced == [] and quality["lines"] < lyrics_timing.LINES_MIN
    assert lyrics_timing.fit(LINES, [], 60)[0] == []
    assert lyrics_timing.fit([], sung(LINES), 60)[0] == []
    assert lyrics_timing.fit(LINES[:3], sung(LINES[:3]), 60)[0] == []


def test_a_long_silence_in_the_middle_is_not_guessed():
    many = [f"слово{i} строка{i} конец{i}" for i in range(60)]
    heard = sung(many)
    hole = [h for h in heard if not 20 <= int((h[1] - 10.01 + 0.02) // 4) < 20 + 13]
    assert lyrics_timing.fit(many, hole, 400)[1]["gap"] == 13
    assert lyrics_timing.fit(many, hole, 400)[0] == []


def test_times_stay_inside_the_track_and_in_order():
    heard = [(w, s + 25, e + 25) for w, s, e in sung(LINES)]  # конец — за краем трека
    synced, _ = lyrics_timing.fit(LINES, heard, 50)
    at = [s["at"] for s in synced]
    assert all(0 <= t <= 50 for t in at)
    assert all(a < b for a, b in zip(at, at[1:], strict=False))
    early = [(w, max(s - 10, 0), e) for w, s, e in without(sung(LINES), 0)]
    first = lyrics_timing.fit(LINES, early, 50)[0]
    assert first[0]["at"] >= 0


def test_marks_and_empty_lines_are_not_sung():
    text = "[Припев]\nПервая\n\n[Куплет 1: A] Вторая\n—\n"
    assert lyrics_timing.text_lines(text) == ["Первая", "[Куплет 1: A] Вторая"]


@pytest.mark.parametrize(
    ("text", "code"),
    [("Отакої, знову її їжа", "uk"), ("Это ты и мы", "ru"), ("Only you and я", "en")],
)
def test_the_model_is_told_the_language(text, code):
    assert lyrics_timing.language(text) == code


def test_a_track_is_listened_to_once(cache):
    (job,) = lyrics_timing.due()
    assert job["language"] == "ru" and job["duration"] == 60.0
    assert lyrics_timing.apply(job, []) is not None
    assert cache.get()["timing"]["ok"] is False and cache.get()["synced"] == []
    assert cache.get()["plain"] == "\n".join(LINES)
    assert lyrics_timing.due() == []
    # Звук заменили — lyrics.forget стёр текст; нашёлся снова — слушать снова.
    lyrics.forget(PATH)
    cache.put()
    assert len(lyrics_timing.due()) == 1


def test_an_interrupted_track_is_started_once_more_not_every_night(cache):
    (job,) = lyrics_timing.due()
    assert lyrics_timing.begin(job) is True
    (again,) = lyrics_timing.due()
    lyrics_timing.begin(again)
    assert lyrics_timing.due() == []
    assert lyrics_timing.apply(again, sung(LINES))["ok"] is True


def test_a_text_chosen_by_hand_is_not_touched(cache):
    """Свои пометки и пустые строки пропали бы: страница рисует строки со временем."""
    (job,) = lyrics_timing.due()
    cache.put(chosen=True)
    assert lyrics_timing.due() == []
    assert lyrics_timing.apply(job, sung(LINES)) is None and cache.get()["synced"] == []


def test_times_of_the_old_sound_are_not_written_to_the_new(cache):
    (job,) = lyrics_timing.due()
    cache.sound.write_bytes(b"another sound")
    assert lyrics_timing.apply(job, sung(LINES)) is None and cache.get()["synced"] == []
    assert len(lyrics_timing.due()) == 1
    cache.sound.unlink()
    assert lyrics_timing.due() == [] and lyrics_timing.begin(job) is False


def test_verses_that_are_not_in_the_recording_are_not_guessed():
    many = [f"слово{i} строка{i} конец{i}" for i in range(30)]
    heard = sung(many)
    assert lyrics_timing.fit(many, heard[: 20 * 3], 400)[0] == []  # десять подряд в конце
    assert lyrics_timing.fit(many, heard[10 * 3 :], 400)[0] == []  # и в начале
    # Конец в четыре строки: место до конца трека есть — и его нет.
    assert len(lyrics_timing.fit(many, heard[: 26 * 3], 400)[0]) == 30
    assert lyrics_timing.fit(many, heard[: 26 * 3], 10 + 25 * 4 + 5)[0] == []
    # Куплет из середины не спет: соседи стоят вплотную.
    middle = heard[: 10 * 3] + [(w, s - 40, e - 40) for w, s, e in heard[20 * 3 :]]
    assert lyrics_timing.fit(many, middle, 400)[0] == []
    assert len(lyrics_timing.fit(many, heard[: 10 * 3] + heard[20 * 3 :], 400)[0]) == 30
    # И четыре строки в начале, а поют с самого начала трека.
    early = [(w, s - 55, e - 55) for w, s, e in heard[4 * 3 + 9 * 3 :]]
    assert lyrics_timing.fit(many[9:], early, 400)[0] == []


def test_guessed_lines_do_not_accuse_the_track(cache):
    words = [*LINES]
    words[3] = "Кокаин знает куда идти"
    cache.put(plain="\n".join(words))
    (job,) = lyrics_timing.due()
    lyrics_timing.apply(job, sung(words))
    assert ear.groups(ear.synced_for(PATH, 60.0))
    drugs = censor.drug_hits
    assert censor.word_in_lines(cache.get()["synced"], 22, 25, drugs)
    cache.put(plain="\n".join(words))
    lyrics_timing.apply(job, without(sung(words), 3))
    got = ear.synced_for(PATH, 60.0)
    assert [i for i, s in enumerate(got) if s.get("guess")] == [3]
    assert ear.groups(got) == [] and censor.word_in_lines(got, 22, 25, drugs) is None


def test_a_mark_that_did_not_reach_the_disk_is_reported(cache, monkeypatch):
    (job,) = lyrics_timing.due()
    monkeypatch.setattr(lyrics, "_write", lambda rel, result: result)  # полный диск
    assert lyrics_timing.begin(job) is False
    assert lyrics_timing.apply(job, sung(LINES)) is None


def test_the_cache_is_locked_between_processes(cache):
    code = (
        "import fcntl,sys\n"
        "try: fcntl.flock(open(sys.argv[1], 'w'), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except OSError: print('занято')\n"
        "else: print('свободно')\n"
    )
    file = str(lyrics.CACHE_DIR / ".lock")

    def other():
        run = subprocess.run([sys.executable, "-c", code, file], capture_output=True, text=True)
        return run.stdout.strip()

    with lyrics._store_lock:
        assert other() == "занято"
    assert other() == "свободно"


def test_the_times_reach_the_player_and_the_ear_check(cache):
    cache.put(matched={"id": 5, "duration": 71.0})
    (job,) = lyrics_timing.due()
    assert lyrics_timing.apply(job, sung(LINES))["ok"] is True
    got = lyrics.for_track(PATH)
    assert [s["line"] for s in got["synced"]] == LINES
    assert got["matched"]["id"] == 5
    # Каталожная запись была длиннее, но время строк — уже этого файла.
    assert len(ear.synced_for(PATH, 60.0)) == len(LINES)
    assert lyrics_timing.due() == []


def test_a_guessed_first_line_is_not_called_the_start_of_the_voice(cache):
    """Переход «как диджей» кладёт новый трек до начала голоса: догадка — не начало."""
    (job,) = lyrics_timing.due()
    lyrics_timing.apply(job, sung(LINES))
    assert not any("guess" in s for s in cache.get()["synced"])
    assert lyrics.first_voice(PATH) == pytest.approx(10)
    cache.put()
    lyrics_timing.apply(job, without(sung(LINES), 0))
    assert len(cache.get()["synced"]) == len(LINES)
    assert lyrics.first_voice(PATH) is None
    cache.put(synced=[{"at": 7.0, "line": "из каталога"}])
    assert lyrics.first_voice(PATH) == 7.0


def test_a_text_changed_meanwhile_is_left_alone(cache):
    (job,) = lyrics_timing.due()
    cache.put(plain="Совсем другой текст", chosen=True)
    assert lyrics_timing.apply(job, sung(LINES)) is None
    assert cache.get()["synced"] == [] and "timing" not in cache.get()
    cache.put(synced=[{"at": 1.0, "line": "своё"}])
    assert lyrics_timing.apply(job, sung(LINES)) is None
    assert cache.get()["synced"] == [{"at": 1.0, "line": "своё"}]


def test_tracks_that_have_times_or_no_text_are_not_asked(cache):
    cache.put(synced=[{"at": 1.0, "line": "своё"}])
    assert lyrics_timing.due() == []
    cache.put(found=False, plain="")
    assert lyrics_timing.due() == []
    cache.put()
    cache.rows[0]["duration"] = None
    assert lyrics_timing.due() == []


@pytest.fixture()
def script(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "scripts" / "time_lyrics.py"
    spec = importlib.util.spec_from_file_location("time_lyrics_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_night_goes_on_after_a_broken_file_and_stops_in_time(cache, script, monkeypatch):
    other = {**cache.rows[0], "path": "B/Singles/b.m4a", "added": 2}
    long = {**cache.rows[0], "path": "C/Singles/c.m4a", "duration": 5000.0, "added": 3}
    cache.rows += [other, long]
    for row in (other, long):
        lyrics._write(row["path"], cache.get())
        file = config.LIBRARY / row["path"]
        file.parent.mkdir(parents=True)
        file.write_bytes(b"x")
    asked = []

    def listen(model, file, language):
        asked.append(Path(file).name)
        rel = str(Path(file).relative_to(config.LIBRARY))
        now = json.loads(lyrics._key(rel).read_text(encoding="utf-8"))
        assert now["timing"]["unfinished"] is True  # убьют посреди — второй раз не начнём
        if file.endswith("b.m4a"):
            raise RuntimeError("битый файл")
        return sung(LINES)

    monkeypatch.setattr(script, "listen", listen)
    clock = [0.0]
    monkeypatch.setattr(script.time, "monotonic", lambda: clock[0])
    assert script.run(30, None) == (2, 1, 1)
    assert asked == ["b.m4a", "a.m4a"]  # свежие первыми; часовой не слушаем
    assert len(cache.get()["synced"]) == len(LINES)

    # Битый файл — ещё одна попытка, после нового, хоть тот и старше.
    cache.put()
    assert [Path(j["path"]).name for j in lyrics_timing.due()] == ["a.m4a", "b.m4a"]
    lyrics_timing.apply(lyrics_timing.due()[0], sung(LINES))
    assert [j["path"] for j in lyrics_timing.due()] == ["B/Singles/b.m4a"]
    lyrics_timing.begin(lyrics_timing.due()[0])  # вторая попытка — и хватит
    assert lyrics_timing.due() == []

    cache.put()
    monkeypatch.setattr(script, "listen", lambda *a: clock.__setitem__(0, clock[0] + 9999) or [])
    lyrics._write(other["path"], {**cache.get()})
    assert script.run(30, None) == (1, 0, 1)


def test_a_broken_ffmpeg_does_not_write_off_the_library(cache, script, monkeypatch):
    for i in range(6):
        row = {**cache.rows[0], "path": f"N/Singles/{i}.m4a", "added": 10 + i}
        cache.rows.append(row)
        lyrics._write(row["path"], cache.get())
        file = config.LIBRARY / row["path"]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"x")

    def broken(*_a):
        raise OSError("ffmpeg")

    monkeypatch.setattr(script, "listen", broken)
    for _night in range(4):
        assert script.run(30, None) == (0, 0, 7)
    assert len(lyrics_timing.due()) == 7
    monkeypatch.setattr(script, "listen", lambda *a: sung(LINES))
    assert script.run(30, None) == (7, 7, 0)


def test_a_batch_of_broken_files_does_not_close_the_queue(cache, script, monkeypatch):
    for i in range(3):
        row = {**cache.rows[0], "path": f"N/Singles/bad{i}.m4a", "added": 10 + i}
        cache.rows.append(row)
        lyrics._write(row["path"], cache.get())
        file = config.LIBRARY / row["path"]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"x")

    def listen(_model, file, _language):
        if "bad" in file:
            raise RuntimeError("битый файл")
        return sung(LINES)

    monkeypatch.setattr(script, "listen", listen)
    assert script.run(30, None) == (0, 0, 4)
    assert script.run(30, None)[:2] == (1, 1)


def test_one_new_track_survives_weeks_of_broken_ffmpeg(cache, script, monkeypatch):
    def broken(*_a):
        raise OSError("ffmpeg")

    monkeypatch.setattr(script, "listen", broken)
    for _night in range(5):
        assert script.run(30, None) == (0, 0, 1)
    assert len(lyrics_timing.due()) == 1
