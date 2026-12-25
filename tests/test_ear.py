"""Проверка «слышно ли слово» (adder/ear.py, scripts/ear_check.py).

Модели здесь нет: её числа подставляет каждый тест. Проверяется всё вокруг —
что ждёт проверки, что считать «заглушено», что уходит в поиск, «Слышно»,
просьба после замены по ссылке и ночной запуск с пределом и сводкой.
"""

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from adder import config, db, ear, ingest, library, lyrics, repair, runtime

FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"
TRACK = "Платина/Singles/Гламур.m4a"
OTHER = "Платина/Singles/Тихий.m4a"
LINES = [
    {"at": 10.0, "line": "Всё хорошо"},
    {"at": 14.0, "line": "Курим дурь до утра"},
    {"at": 18.0, "line": "Конец"},
]
# Неслышное слово: модель не слышит «дурь», а соседей — слышит.
SILENT = {"w": "дурь", "line": LINES[1]["line"], "line_at": 14.0, "at": 15.1, "p": -5.0, "lm": -4.5}
STRONG = {**SILENT, "context": 0.8, "heard": 0.2}
AUDIBLE = {**SILENT, "p": -0.2}


def _put(rel, title):
    target = config.LIBRARY / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE, target)
    audio = MP4(target)
    audio["\xa9nam"] = [title]
    audio["\xa9ART"] = ["Платина"]
    audio.save()
    return target


def _lyrics(rel, lines, **extra):
    lyrics._write(rel, {"found": True, "synced": lines, "plain": "", **extra})


@pytest.fixture()
def lib(monkeypatch):
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    db.db_init()
    target = _put(TRACK, "Гламур")
    _lyrics(TRACK, LINES)
    library.invalidate_library_index()
    return target


# --- что проверять ---------------------------------------------------------


def test_only_russian_lines_with_drug_words_are_checked():
    assert ear.suspect_words("Курим дурь до утра") == ["Курим", "дурь"]
    assert ear.suspect_words("Всё хорошо") == []
    assert ear.suspect_words("Smoke weed every day") == []  # модель слушает по-русски


def test_lines_are_grouped_into_pieces_the_model_can_hear_at_once():
    lines = [{"at": float(t), "line": "Курим дурь" if t == 40 else "ля"} for t in range(0, 80, 4)]
    found = ear.groups(lines)
    assert len(found) == 1  # кусков без слова для проверки нет
    group = found[0]
    assert any(lines[k]["line"] == "Курим дурь" for k in group)
    assert ear.line_end(lines, group[-1]) - lines[group[0]]["at"] <= ear.GROUP_SECONDS


def test_lyrics_timed_for_a_different_recording_are_not_used(lib):
    row = library.row_for(TRACK)
    assert ear.synced_for(TRACK, row["duration"])
    _lyrics(TRACK, LINES, matched={"duration": row["duration"] + ear.DURATION_SLACK + 1})
    assert ear.synced_for(TRACK, row["duration"]) == []
    _lyrics(TRACK, LINES, matched={"duration": row["duration"] + ear.DURATION_SLACK - 0.5})
    assert ear.synced_for(TRACK, row["duration"])


# --- что считать «заглушено» -------------------------------------------------


def test_a_word_counts_as_muted_only_past_both_thresholds():
    assert ear.muted(SILENT)
    assert ear.muted({**SILENT, "p": ear.P_LIMIT - 0.01, "lm": ear.P_LIMIT})
    assert not ear.muted({**SILENT, "p": ear.P_LIMIT, "lm": ear.P_LIMIT})  # граница — ещё слышно
    assert not ear.muted({**SILENT, "lm": SILENT["p"] - ear.GAP_LIMIT})  # на тишине не лучше
    assert not ear.muted(AUDIBLE)


def test_a_muted_word_goes_to_the_list_only_when_its_neighbours_were_heard():
    assert ear.strongly_muted(STRONG)
    assert not ear.strongly_muted(SILENT)  # второй проверки не было
    assert not ear.strongly_muted({**STRONG, "context": ear.CONTEXT_MIN - 0.01})  # не слышно всё
    assert not ear.strongly_muted({**STRONG, "heard": ear.HEARD_MAX})  # слово услышано
    assert not ear.strongly_muted({**AUDIBLE, "context": 0.8, "heard": 0.2})


def test_the_second_look_compares_the_line_with_what_was_heard():
    gone = ear.context_and_heard("Курим дурь до утра", "дурь", "курим до утра")
    assert gone["context"] == 1.0 and gone["heard"] < ear.HEARD_MAX
    there = ear.context_and_heard("Курим дурь до утра", "дурь", "курим дурь до утра")
    assert there["heard"] == 1.0
    noise = ear.context_and_heard("Курим дурь до утра", "дурь", "")
    assert noise == {"context": 0.0, "heard": 0.0}


# --- очередь ----------------------------------------------------------------


def test_a_checked_file_waits_until_it_changes(lib):
    assert [j["path"] for j in ear.due()] == [TRACK]
    job = ear.due()[0]
    ear.record(TRACK, job["stamp"], [AUDIBLE])
    assert ear.due() == []
    lib.write_bytes(lib.read_bytes() + b"\0")  # другой файл на том же пути
    assert [j["path"] for j in ear.due()] == [TRACK]


def test_asked_and_changed_tracks_go_first(lib):
    _put(OTHER, "Тихий")
    _lyrics(OTHER, LINES)
    library.invalidate_library_index()
    order = [j["path"] for j in ear.due()]
    assert sorted(order) == sorted([TRACK, OTHER])
    last = order[-1]
    ear.ask(last)
    assert ear.due()[0]["path"] == last


def test_an_asked_track_with_nothing_to_check_does_not_stay_asked(lib):
    _lyrics(TRACK, [{"at": 1.0, "line": "Всё хорошо"}])
    ear.ask(TRACK)
    assert ear.status(TRACK)["state"] == ear.ASKED
    assert ear.due() == []
    # Текст новой записи ещё едет: строки нет — ночь спросит снова, а не «чисто».
    assert ear.status(TRACK)["state"] is None
    _lyrics(TRACK, LINES)
    assert [j["path"] for j in ear.due()] == [TRACK]


# --- список и решения ----------------------------------------------------------


def test_only_confirmed_words_count_and_a_new_file_forgets_the_decision(lib):
    now = ear.stamp(lib)
    assert not ear.record(TRACK, now, [SILENT, AUDIBLE])
    assert ear.unsent() == [] and ear.muted_word(TRACK) is None
    assert ear.record(TRACK, now, [STRONG, AUDIBLE])
    assert ear.unsent() == [TRACK]
    assert ear.muted_word(TRACK) == {"word": "дурь", "at": STRONG["at"], "line": STRONG["line"]}
    assert ear.muted_at(TRACK) == [STRONG["at"]]
    ear.heard(TRACK)
    assert ear.unsent() == [] and ear.muted_word(TRACK) is None
    # Правка тегов: файл другой, услышано то же — решение остаётся.
    assert not ear.record(TRACK, "2:2", [STRONG])
    assert ear.unsent() == []
    other = {**STRONG, "w": "косяк", "line": "Забили косяк"}
    assert ear.record(TRACK, "3:3", [other])  # другие слова — решать заново
    assert ear.unsent() == [TRACK]


def _in_clips():
    return repair.playlist_paths() or []


def test_what_the_night_did_not_hear_goes_to_the_search_once(lib):
    """Два решения про один трек («запикано?» и «заменить?») стали одним."""
    ear.record(TRACK, ear.stamp(lib), [STRONG])
    before = lib.read_bytes()
    assert repair.queue_flagged() == [TRACK]
    assert _in_clips() == [TRACK]
    row = repair._row(TRACK)
    assert (row["status"], row["auto"], row["reason"]) == ("queued", 1, repair.FLAGGED_REASON)
    assert repair.queue_flagged() == []
    repair.keep(TRACK)  # «Оставить» — ночью тот же файл снова не всплывёт
    ear.record(TRACK, ear.stamp(lib), [STRONG])
    assert repair.queue_flagged() == [] and _in_clips() == []
    assert lib.read_bytes() == before


def test_a_track_gone_from_the_library_is_not_searched(lib):
    ear.record(TRACK, "1:1", [STRONG])
    lib.unlink()
    library.invalidate_library_index()
    assert repair.queue_flagged() == [] and _in_clips() == []


def test_heard_stops_the_search_and_needs_a_flagged_track(lib):
    with pytest.raises(ear.Refused):
        ear.heard(TRACK)  # не проверяли
    ear.record(TRACK, ear.stamp(lib), [STRONG])
    repair.queue_flagged()
    ear.heard(TRACK)
    assert repair._row(TRACK)["status"] == "kept" and _in_clips() == []
    with pytest.raises(ear.Refused):
        ear.heard(TRACK)  # второй раз


def test_status_tells_the_page_what_was_heard_after_a_replacement(lib):
    assert ear.status(TRACK)["state"] is None
    ear.ask(TRACK)
    assert ear.status(TRACK)["state"] == ear.ASKED
    now = ear.stamp(lib)
    ear.record(TRACK, now, [AUDIBLE])
    assert ear.status(TRACK) == {"path": TRACK, "state": ear.CLEAN, "muted": [], "heard": ["дурь"]}
    ear.record(TRACK, now, [STRONG])
    assert ear.status(TRACK)["muted"] == [{"word": "дурь", "at": STRONG["at"]}]
    # Файл заменили на месте: итог — про прежний, о новом ничего не сказано.
    lib.write_bytes(lib.read_bytes() + b"\0")
    assert ear.status(TRACK)["state"] is None


# --- замена по ссылке (п. 29) ------------------------------------------------------


def test_a_replacement_by_link_asks_for_an_ear_check(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(cmd))
    monkeypatch.setattr(config, "EAR_UNIT", "")
    _put(OTHER, "Гламур (чистая)")
    library.invalidate_library_index()
    assert ingest.swap_into(TRACK, OTHER)
    assert ear.status(OTHER)["state"] == ear.ASKED
    assert calls == []  # стенд и тесты свою службу не заводят
    monkeypatch.setattr(config, "EAR_UNIT", "music-ear.service")
    ingest.check_by_ear(OTHER)
    assert calls == [["systemctl", "--user", "start", "--no-block", "music-ear.service"]]


# --- адреса ---------------------------------------------------------------------


def test_the_api_decides_and_needs_the_token(lib, monkeypatch):
    from adder.app import app

    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    ear.record(TRACK, ear.stamp(lib), [STRONG])
    anonymous = TestClient(app)
    assert anonymous.get("/api/ear/track", params={"path": TRACK}).status_code == 401
    assert anonymous.post("/api/clean/heard", json={"path": TRACK}).status_code == 401
    client = TestClient(app)
    client.headers.update({"Authorization": "Bearer test-secret"})
    assert client.get("/api/ear/track", params={"path": TRACK}).json()["state"] == ear.FLAGGED
    assert client.post("/api/clean/nope", json={"path": TRACK}).status_code == 422
    assert client.post("/api/clean/heard", json={"path": TRACK}).status_code == 200
    assert client.post("/api/clean/heard", json={"path": TRACK}).status_code == 409


# --- ночной запуск ----------------------------------------------------------------


def _script():
    path = Path(__file__).resolve().parent.parent / "scripts" / "ear_check.py"
    spec = importlib.util.spec_from_file_location("ear_check_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeEar:
    def __init__(self, words):
        self.words = words
        self.seen = []

    def score(self, file, synced):
        self.seen.append(file)
        return self.words, True


def _night(monkeypatch, tmp_path, words, *argv):
    script = _script()
    fake = FakeEar(words)
    notes = []
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: fake)
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr(script, "notify", notes.append)
    monkeypatch.setattr("sys.argv", ["ear_check.py", *argv])
    assert script.main() == 0
    return fake, notes


def test_the_night_run_records_results_and_tells_only_when_something_was_found(
    lib, monkeypatch, tmp_path
):
    fake, notes = _night(monkeypatch, tmp_path, [AUDIBLE])
    assert fake.seen == [str(lib)]
    assert notes == []  # ничего не нашлось — молчит
    assert ear.last_run()["checked"] == 1
    lib.write_bytes(lib.read_bytes() + b"\0")
    fake, notes = _night(monkeypatch, tmp_path, [STRONG])
    assert notes == [
        "Проверено 1 трек, 1 похоже заглушён. Чистые записи ищу сам — экран «Без цензуры»."
    ]
    assert ear.unsent() == [TRACK]


def test_the_night_run_stops_at_its_budget_and_leaves_the_rest(lib, monkeypatch, tmp_path):
    _put(OTHER, "Тихий")
    _lyrics(OTHER, LINES)
    library.invalidate_library_index()
    script = _script()
    clock = iter([0.0, 0.0, 120.0, 120.0, 120.0])
    monkeypatch.setattr(script.time, "monotonic", lambda: next(clock))
    fake = FakeEar([AUDIBLE])
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: fake)
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py", "--budget", "1"])
    assert script.main() == 0
    assert len(fake.seen) == 1
    assert ear.last_run()["left_over"] == 1


def test_a_broken_file_does_not_stop_the_night(lib, monkeypatch, tmp_path):
    class Broken(FakeEar):
        def score(self, file, synced):
            raise RuntimeError("ffmpeg упал")

    script = _script()
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: Broken([]))
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py"])
    assert script.main() == 0
    assert [j["path"] for j in ear.due()] == [TRACK]  # он виноват или модель — ещё раз
    assert script.main() == 0
    assert ear.status(TRACK)["state"] == ear.FAILED
    assert ear.due() == []  # тот же файл не мучаем каждую ночь


def test_a_broken_model_does_not_take_tracks_out_of_the_check(lib, monkeypatch, tmp_path):
    """Ревью 25.12: после неудачного обновления каждую ночь выбывали бы все треки,
    до которых дошли, а прежние слова и решение стирались."""

    class Broken(FakeEar):
        def score(self, file, synced):
            self.seen.append(file)
            raise RuntimeError("PyAV не тот")

    for n in range(5):
        _put(f"Платина/Singles/{n}.m4a", str(n))
        _lyrics(f"Платина/Singles/{n}.m4a", LINES)
    library.invalidate_library_index()
    ear.record(TRACK, "1:1", [STRONG])
    ear.heard(TRACK)
    before = ear.before_check(TRACK)
    waiting = {j["path"] for j in ear.due()}
    script = _script()
    fake = Broken([])
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: fake)
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py"])
    assert script.main() == 0
    assert len(fake.seen) == script.BROKEN  # дальше не мучаем и остальных
    assert {j["path"] for j in ear.due()} == waiting
    assert ear.before_check(TRACK) == before


def test_only_one_check_runs_at_a_time(lib, monkeypatch, tmp_path):
    import fcntl

    lock = tmp_path / "ear.lock"
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        fake, _ = _night(monkeypatch, tmp_path, [AUDIBLE])
    assert fake.seen == []


def test_the_asked_run_checks_only_what_the_service_asked_for(lib, monkeypatch, tmp_path):
    _put(OTHER, "Тихий")
    _lyrics(OTHER, LINES)
    library.invalidate_library_index()
    ear.ask(OTHER)
    fake, notes = _night(monkeypatch, tmp_path, [STRONG], "--asked")
    assert fake.seen == [str(config.LIBRARY / OTHER)]
    assert notes == []  # днём, после замены, ответ — на странице


def test_the_morning_note_speaks_russian_numbers():
    script = _script()
    assert script.morning_note(21, 2).startswith("Проверено 21 трек, 2 похоже заглушены.")
    assert script.morning_note(12, 5).startswith("Проверено 12 треков, 5 похоже заглушены.")
    assert script.morning_note(3, 11).startswith("Проверено 3 трека, 11 похоже заглушены.")


def test_records_are_plain_json(lib):
    ear.record(TRACK, "1:1", [STRONG])
    raw = db.db_query("SELECT words FROM ear_checks WHERE path = ?", (TRACK,))[0]["words"]
    assert json.loads(raw)[0]["w"] == "дурь"


def test_a_track_asked_during_a_run_is_checked_in_the_same_run(lib, monkeypatch, tmp_path):
    """Рецензия 21.12: systemctl start идущей службы ничего не делает."""
    _put(OTHER, "Тихий")
    _lyrics(OTHER, LINES)
    library.invalidate_library_index()
    ear.ask(TRACK)

    class AskingEar(FakeEar):
        def score(self, file, synced):
            if not self.seen:
                ear.ask(OTHER)  # вторая замена, пока слушаем первую
            return super().score(file, synced)

    script = _script()
    fake = AskingEar([AUDIBLE])
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: fake)
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py", "--asked"])
    assert script.main() == 0
    assert fake.seen == [str(lib), str(config.LIBRARY / OTHER)]


def test_without_the_model_the_run_does_nothing_and_does_not_fail(lib, monkeypatch, tmp_path):
    script = _script()
    monkeypatch.setattr(script, "MODELS", tmp_path / "no-models")
    monkeypatch.setattr(script, "Ear", lambda *a, **k: pytest.fail("модель грузить нечего"))
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py"])
    assert script.main() == 0
    assert ear.status(TRACK)["state"] is None


def test_a_run_killed_mid_track_does_not_put_that_track_first_every_night(
    lib, monkeypatch, tmp_path
):
    class Killed(FakeEar):
        def score(self, file, synced):
            raise KeyboardInterrupt  # как SIGKILL по памяти: дальше кода нет

    script = _script()
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: Killed([]))
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py"])
    with pytest.raises(KeyboardInterrupt):
        script.main()
    assert ear.status(TRACK)["state"] == ear.CHECKING
    assert [j["path"] for j in ear.due()] == [TRACK]  # один обрыв — ещё попытка
    with pytest.raises(KeyboardInterrupt):
        script.main()
    assert ear.due() == []  # второй на том же файле — больше не мучаем


def test_a_track_where_no_piece_could_be_heard_is_not_called_clean(lib, monkeypatch, tmp_path):
    class Deaf(FakeEar):
        def score(self, file, synced):
            self.seen.append(file)
            return [], False

    script = _script()
    monkeypatch.setattr(script, "Ear", lambda threads, fetch=False: Deaf([]))
    monkeypatch.setattr(script, "model_ready", lambda: True)
    monkeypatch.setattr(script, "LOCK", tmp_path / "ear.lock")
    monkeypatch.setattr("sys.argv", ["ear_check.py"])
    assert script.main() == 0
    assert ear.status(TRACK)["state"] == ear.SKIPPED


def test_a_word_is_cut_out_of_foreign_punctuation():
    """«кодеине（町のどこかで» — слово показывалось вместе с японской строкой (21.12)."""
    assert ear.clean_word("кодеине（町のどこかで") == "кодеине"
    assert ear.clean_word("«косяк»,") == "косяк"
    assert ear.clean_word("drug-dealer!") == "drug-dealer"
    assert ear.clean_word("—") == ""
