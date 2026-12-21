"""«Клипы» — очередь на починку (adder/repair.py).

Сети нет: выдачу YouTube Music, скачивание, сравнение и текст подставляет
каждый тест. Звук — настоящий файл (tests/fixtures/tone.m4a), чтобы замена
на месте проверялась по байтам и тегам.
"""

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from adder import app as app_module
from adder import censor, config, db, library, playlists, repair, runtime, studio, uncensored

FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"
TRACK = "PHARAOH Boulevard Depo/Singles/Champagne Squirt.m4a"
LINES = [
    {"at": 10.0, "line": "Всё хорошо"},
    {"at": 29.5, "line": "Курим дурь до утра"},
    {"at": 33.0, "line": "Конец"},
]
CLEAN_LINES = [{"at": 10.0, "line": "Всё хорошо"}, {"at": 33.0, "line": "Конец"}]


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)
    db.db_init()
    target = config.LIBRARY / TRACK
    target.parent.mkdir(parents=True)
    shutil.copy(FIXTURE, target)
    audio = MP4(target)
    audio["\xa9nam"] = ["Champagne Squirt"]
    audio["\xa9ART"] = ["PHARAOH, Boulevard Depo"]
    audio["\xa9cmt"] = ["мои теги"]
    audio.save()
    library.invalidate_library_index()
    return target


def found(video_id, kind, duration, explicit=False, title="Champagne Squirt"):
    return studio.Found(video_id, title, ("PHARAOH",), duration, kind, explicit)


def compared(overall=0.95, lag=0.0, spots=(), head=0.0, tail=0.0, file_s=233.0, cand_s=234.0):
    return {"overall": overall, "lag": lag, "spots": [list(s) for s in spots], "head": head,
            "tail": tail, "file_seconds": file_s, "studio_seconds": cand_s}  # fmt: skip


# ---------------------------------------------------------------------------
# Что качать
# ---------------------------------------------------------------------------


def test_candidates_are_the_explicit_studio_a_clip_and_uploads_of_its_length():
    chosen = repair.choose(
        [
            found("clean", "studio", 234),
            found("explicit", "studio", 234, explicit=True),
            found("mine", "upload", 234),  # из него скачан файл
            found("clip", "clip", 250),
            found("far", "upload", 228),  # на 6 с длиннее — другая версия
            found("near", "upload", 236),
            found("near2", "upload", 233),
        ],
        current_id="mine",
        reference=234,
    )
    assert [c.video_id for c in chosen] == ["explicit", "clip", "near"]


def test_an_hour_long_clip_is_never_downloaded():
    """П. 33: такой «клип» при сравнении занял бы всю память."""
    versions = [
        found("album", "clip", 3600),
        found("edge", "studio", repair.VERSION_MAX_SECONDS),
        found("unknown", "clip", None),
    ]
    assert [c.video_id for c in repair.choose(versions, "", 200)] == ["edge", "unknown"]
    # Сам трек длинный (микс на 40 минут) — его версии такой же длины годятся.
    long = [found("mix", "studio", 2500), found("day", "clip", 4000)]
    assert [c.video_id for c in repair.choose(long, "", 2400)] == ["mix"]


def test_without_a_studio_two_uploads_are_taken():
    chosen = repair.choose(
        [found("u1", "upload", 230), found("u2", "upload", 231), found("c", "clip", 300)],
        current_id="",
        reference=231,
    )
    assert [c.video_id for c in chosen] == ["c", "u1", "u2"]


# ---------------------------------------------------------------------------
# Разбор
# ---------------------------------------------------------------------------


def test_words_muted_in_the_file_make_an_upload_the_best():
    """Champagne Squirt: файл — подцензурная студийная, оригинал — старая загрузка."""
    result = repair.assess(
        233.0,
        [
            {
                "video_id": "s",
                "kind": "studio",
                "duration": 234,
                "compared": compared(0.99, spots=[]),
            },
            {
                "video_id": "u",
                "kind": "upload",
                "duration": 234,
                "compared": compared(0.93, spots=[(30.0, 30.5, "file")]),
            },
        ],  # fmt: skip
        LINES,
    )
    assert [p["kind"] for p in result["problems"]] == ["words"]
    assert "курим" in result["problems"][0]["text"].lower()
    assert result["best"] == "u" and result["better"]
    assert result["place"] == {"at": 29.0, "candidate_at": 29.0}


def test_a_candidate_muted_on_a_word_is_never_the_best():
    result = repair.assess(
        233.0,
        [
            {
                "video_id": "s",
                "kind": "studio",
                "duration": 234,
                "compared": compared(0.97, spots=[(30.0, 30.5, "studio")]),
            },
            {"video_id": "c", "kind": "clip", "duration": 236, "compared": compared(0.9)},
        ],  # fmt: skip
        LINES,
    )
    studio_row = next(c for c in result["candidates"] if c["video_id"] == "s")
    assert studio_row["muted"] == [{"at": 30.0, "word": "Курим"}]
    assert result["best"] == "c"


def test_a_clip_with_scenes_is_named_and_a_studio_preferred():
    result = repair.assess(
        290.0,
        [
            {
                "video_id": "s",
                "kind": "studio",
                "duration": 234,
                "compared": compared(0.9, lag=40.0, head=40.0, tail=16.0, file_s=290),
            }
        ],  # fmt: skip
        LINES,
    )
    assert [p["kind"] for p in result["problems"]] == ["scenes"]
    assert result["best"] == "s" and result["better"]
    assert result["place"]["at"] == 36.0  # за 3 с до начала песни, ещё 1 с запаса
    assert result["place"]["candidate_at"] == 0.0


def test_a_shorter_file_is_named():
    result = repair.assess(
        200.0,
        [
            {
                "video_id": "s",
                "kind": "studio",
                "duration": 234,
                "compared": compared(0.95, file_s=200, cand_s=234),
            }
        ],  # fmt: skip
        LINES,
    )
    assert [p["kind"] for p in result["problems"]] == ["shorter"]


def test_nothing_wrong_means_no_better_version():
    result = repair.assess(
        233.0,
        [{"video_id": "s", "kind": "studio", "duration": 234, "compared": compared(0.99)}],
        LINES,
    )
    assert result["problems"] == [] and not result["better"]
    assert result["best"] == "s"  # предложить всё равно можно — решает человек


def test_a_recording_matching_no_version_is_another_recording():
    result = repair.assess(
        240.0,
        [
            {
                "video_id": "s",
                "kind": "studio",
                "duration": 234,
                "compared": compared(0.2, file_s=240),
            }
        ],  # fmt: skip
        LINES,
    )
    assert [p["kind"] for p in result["problems"]] == ["other"]


def test_a_quiet_place_without_a_word_is_no_muted_word():
    """Урок DEVO4KA: тихое место само ничего не доказывает."""
    result = repair.assess(
        233.0,
        [
            {
                "video_id": "u",
                "kind": "upload",
                "duration": 234,
                "compared": compared(0.95, spots=[(11.0, 11.5, "file")]),
            }
        ],  # fmt: skip
        LINES,
    )
    assert result["problems"] == []


# ---------------------------------------------------------------------------
# Очередь и подборка
# ---------------------------------------------------------------------------


def _klipy():
    path = playlists.playlist_path(repair.PLAYLIST)
    return [e.path for e in playlists.read(repair.PLAYLIST).entries] if path.exists() else []


def _row(path=TRACK):
    rows = db.db_query("SELECT * FROM repairs WHERE path = ?", (path,))
    return dict(rows[0]) if rows else None


def test_a_track_put_in_klipy_is_queued_and_forgotten_when_taken_out(lib):
    playlists.create(repair.PLAYLIST, [TRACK])
    repair.refresh()
    assert _row()["status"] == "queued" and _row()["auto"] == 0

    current = playlists.read(repair.PLAYLIST)
    playlists.write(repair.PLAYLIST, [], current.revision)
    repair.refresh()
    assert _row() is None


@pytest.fixture()
def examined(lib, monkeypatch):
    """«Клипы» с одним треком; YouTube Music находит студийную и загрузку,
    загрузка — без цензуры, файл — заглушён на «дурь»."""
    playlists.create(repair.PLAYLIST, [TRACK])
    monkeypatch.setattr(
        studio, "candidates",
        lambda artist, title: [found("stud", "studio", 1, explicit=True),
                               found("upl", "upload", 1)],
    )  # fmt: skip
    downloads = []

    def download(cand, into):
        downloads.append(cand.video_id)
        into.mkdir(parents=True, exist_ok=True)
        target = into / f"{cand.video_id}.m4a"
        shutil.copy(FIXTURE, target)
        return target

    monkeypatch.setattr(repair, "_download", download)
    monkeypatch.setattr(censor, "available", lambda: True)

    def compare(file, cand):
        if cand.stem == "upl":
            return compared(0.93, spots=[(30.0, 30.5, "file")], file_s=1, cand_s=1)
        return compared(0.99, file_s=1, cand_s=1)

    monkeypatch.setattr(censor, "compare", compare)
    monkeypatch.setattr(censor, "synced_lyrics", lambda artist, title, duration: LINES)
    monkeypatch.setattr(
        repair, "_cut", lambda source, at, target: (target.write_bytes(b"mp3"), True)[1]
    )
    repair.refresh()
    assert repair.process_one()
    return downloads


def test_a_queued_track_is_examined_and_shown(examined):
    assert examined == ["stud", "upl"]
    assert _row()["status"] == "ready"
    listing = repair.listing()
    item = listing["items"][0]
    assert listing["ready"] == 1
    assert item["best"] == "upl" and item["better"]
    assert item["problems"][0]["kind"] == "words"
    assert item["listen"] == {"current": True, "candidate": True}
    assert repair.excerpt(TRACK, "candidate").read_bytes() == b"mp3"
    # Не лучший больше не нужен: «Заменить» берёт лучший.
    assert not (repair._work_dir(TRACK) / "stud.m4a").exists()


def test_replace_puts_the_best_on_the_same_path_with_the_old_tags(examined, lib):
    before = lib.stat()
    original = lib.read_bytes()

    result = repair.replace(TRACK, "upl")

    assert result["replaced"]
    assert lib.exists() and lib.read_bytes() != original
    tags = MP4(lib).tags
    assert tags["\xa9cmt"] == ["мои теги"]
    assert tags["----:com.apple.iTunes:SOURCE_URL"][0].decode().endswith("v=upl")
    assert lib.stat().st_mtime_ns == before.st_mtime_ns  # дата добавления та же
    assert (repair.BACKUP_DIR / TRACK).read_bytes() == original
    assert _klipy() == []
    assert _row()["status"] == "done"
    assert not repair._work_dir(TRACK).exists()
    assert [r["path"] for r in repair.replaced_since(0)] == [TRACK]
    # Сделанное не возвращается в очередь.
    repair.refresh()
    assert _row()["status"] == "done"


def test_a_file_changed_after_the_examination_is_not_overwritten(examined, lib):
    audio = MP4(lib)
    audio["\xa9cmt"] = ["поправлено в панели"]
    audio.save()
    edited = lib.read_bytes()

    with pytest.raises(repair.Refused, match="изменился"):
        repair.replace(TRACK, "upl")

    assert lib.read_bytes() == edited
    assert _row()["status"] == "queued"
    assert _klipy() == [TRACK]


def test_keep_takes_it_out_of_klipy_for_good(examined):
    repair.keep(TRACK)
    assert _klipy() == []
    repair.refresh()
    assert _row()["status"] == "kept"
    assert not repair._work_dir(TRACK).exists()


def test_put_back_after_keep_it_is_examined_again(examined):
    repair.keep(TRACK)
    current = playlists.read(repair.PLAYLIST)
    playlists.write(repair.PLAYLIST, [TRACK], current.revision)
    repair.refresh()
    assert _row()["status"] == "queued"


def test_a_replacement_by_link_takes_it_out_of_klipy(examined):
    repair.after_replacement(TRACK, "Other/Singles/New.m4a")
    assert _klipy() == []
    assert _row()["status"] == "done"


def _same_everywhere(monkeypatch):
    """Все найденные версии звучат как файл."""
    monkeypatch.setattr(studio, "candidates", lambda a, t: [found("stud", "studio", 1)])
    monkeypatch.setattr(repair, "_download", lambda cand, into: (
        into.mkdir(parents=True, exist_ok=True) or shutil.copy(FIXTURE, into / "stud.m4a")
        and into / "stud.m4a"))  # fmt: skip
    monkeypatch.setattr(censor, "available", lambda: True)
    monkeypatch.setattr(censor, "compare", lambda f, c: compared(0.99, file_s=1, cand_s=1))
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: LINES)
    monkeypatch.setattr(repair, "_cut", lambda *a: True)


def test_an_auto_queued_track_found_fine_leaves_klipy_by_itself(lib, monkeypatch):
    _same_everywhere(monkeypatch)
    repair.queue_auto(TRACK, "проверь")
    assert _klipy() == [TRACK]
    repair.process_one()

    assert _klipy() == []
    assert _row()["status"] == "kept"


def test_a_word_muted_in_every_version_is_not_all_right(lib, monkeypatch):
    """П. 8: версии одинаковы — и одинаково заглушены. Раньше «Клипы» говорили
    «проблем не нашлось» и сами убирали трек."""
    from adder import ear

    _same_everywhere(monkeypatch)
    word = {"w": "дурь", "p": -5.0, "lm": -5.2, "context": 1.0, "heard": 0.2}
    ear.record(TRACK, ear.stamp(lib), [{**word, "at": 61.0, "line": "Курим дурь"}])

    repair.queue_auto(TRACK, "проверь")
    repair.process_one()

    assert _klipy() == [TRACK]
    item = repair.listing()["items"][0]
    assert item["status"] == "ready" and not item["better"]
    assert [p["kind"] for p in item["problems"]] == ["ear"]
    assert "«дурь» (1:01)" in item["problems"][0]["text"]
    assert "чистой версии не нашлось" in item["problems"][0]["text"]

    # «Слышно» — человек решил иначе; другой файл — проверка была не о нём.
    db.db_exec("UPDATE ear_checks SET decided = ?", (ear.HEARD,))
    assert repair.listing()["items"][0]["problems"] == []
    db.db_exec("UPDATE ear_checks SET decided = NULL, stamp = '1:1'")
    assert repair.listing()["items"][0]["problems"] == []


def test_an_auto_queued_track_with_nothing_to_compare_stays(lib, monkeypatch):
    monkeypatch.setattr(studio, "candidates", lambda a, t: [])
    repair.queue_auto(TRACK, "проверь")
    repair.process_one()
    assert _klipy() == [TRACK]
    assert _row()["status"] == "ready"


def test_a_probe_with_drug_words_goes_to_klipy(lib, monkeypatch):
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: LINES)
    repair.probe_later(TRACK, "студийная без сверки")
    assert _klipy() == []

    repair.process_one()

    assert _klipy() == [TRACK]
    assert _row()["status"] == "queued" and _row()["auto"] == 1


def test_a_probe_without_such_words_is_forgotten(lib, monkeypatch):
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: [{"at": 1.0, "line": "Привет"}])
    repair.probe_later(TRACK, "студийная без сверки")
    repair.process_one()
    assert _klipy() == [] and _row() is None


def test_a_probe_waits_when_the_lyrics_catalogue_is_down(lib, monkeypatch):
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: None)
    repair.probe_later(TRACK, "студийная без сверки")
    repair.process_one()
    row = _row()
    assert row["status"] == "probe" and row["next_at"] > time.time()
    assert not repair.process_one()  # до next_at — нечего делать


def test_youtube_music_down_retries_later(lib, monkeypatch):
    monkeypatch.setattr(studio, "candidates", lambda a, t: None)
    playlists.create(repair.PLAYLIST, [TRACK])
    repair.refresh()
    repair.process_one()
    row = _row()
    assert row["status"] == "queued" and row["next_at"] > time.time()
    assert "не ответил" in row["error"]


# ---------------------------------------------------------------------------
# Пределы YouTube
# ---------------------------------------------------------------------------


def test_downloads_wait_for_the_users_queue_and_the_pause(monkeypatch):
    waits = []
    monkeypatch.setattr(runtime, "PROCESSING_URLS", {"https://youtu.be/mine"})
    repair._last_download = time.monotonic()

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            runtime.PROCESSING_URLS.clear()
        else:
            repair._last_download = 0.0
        return False

    event = threading.Event()  # другой тест мог оставить общий взведённым
    monkeypatch.setattr(event, "wait", wait)
    monkeypatch.setattr(runtime, "shutdown_event", event)
    repair._wait_for_turn()
    assert len(waits) == 2
    assert 1.0 <= waits[0] <= repair.PAUSE_SECONDS


def test_the_hourly_limit_holds_downloads(monkeypatch):
    now = time.monotonic()
    repair._downloads.extend([now - 10] * repair.DOWNLOADS_PER_HOUR)
    waits = []

    def wait(seconds):
        waits.append(seconds)
        repair._downloads.clear()
        return False

    event = threading.Event()  # другой тест мог оставить общий взведённым
    monkeypatch.setattr(event, "wait", wait)
    monkeypatch.setattr(runtime, "shutdown_event", event)
    repair._wait_for_turn()
    assert waits == [30.0]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _client(monkeypatch):
    from adder.app import app

    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    client = TestClient(app)
    client.headers.update({"Authorization": "Bearer test-secret"})
    return client


def test_the_api_lists_plays_and_replaces(examined, lib, monkeypatch):
    client = _client(monkeypatch)
    listing = client.get("/api/repairs").json()
    assert listing["items"][0]["path"] == TRACK
    sound = client.get("/api/repairs/listen", params={"path": TRACK, "which": "current"})
    assert sound.status_code == 200 and sound.headers["content-type"] == "audio/mpeg"
    assert client.get("/api/repairs/listen",
                      params={"path": TRACK, "which": "../x"}).status_code == 409  # fmt: skip

    done = client.post("/api/repairs/replace", json={"path": TRACK, "video_id": "upl"})
    assert done.status_code == 200, done.text
    again = client.post("/api/repairs/replace", json={"path": TRACK, "video_id": "upl"})
    assert again.status_code == 409
    replaced = client.get("/api/library/replaced", params={"since": 0}).json()
    assert [r["path"] for r in replaced["replaced"]] == [TRACK]


def test_the_api_needs_the_token(lib):
    from adder.app import app

    assert TestClient(app).get("/api/repairs").status_code in (401, 403)


def test_a_result_is_json_with_the_file_stamp(examined, lib):
    result = json.loads(_row()["result"])
    assert result["stamp"] == repair._stamp(lib)


def test_a_version_that_does_not_match_the_file_is_not_the_best():
    """Champagne Squirt, живой разбор 19.11.2026: загрузка со сходством 0,06
    стала «лучшей», а клип со сходством 0,98, отличающийся от файла на словах
    про наркотики, и был оригиналом."""
    result = repair.assess(
        233.0,
        [
            {"video_id": "upl", "kind": "upload", "duration": 234, "compared": compared(0.057)},
            {
                "video_id": "clip",
                "kind": "clip",
                "duration": 234,
                "compared": compared(0.976, spots=[(30.0, 30.5, "file"), (31.0, 31.5, "other")]),
            },
        ],  # fmt: skip
        LINES,
    )
    assert result["best"] == "clip" and result["better"]
    assert [p["kind"] for p in result["problems"]] == ["words"]


def test_when_no_version_matches_none_is_called_better():
    """BLESSED: клип 2:35, все три версии 1:55, звук не совпал ни с одной."""
    result = repair.assess(
        155.0,
        [
            {
                "video_id": "s",
                "kind": "studio",
                "duration": 115,
                "compared": compared(0.022, file_s=155, cand_s=115),
            },
            {
                "video_id": "u",
                "kind": "upload",
                "duration": 115,
                "compared": compared(0.021, file_s=155, cand_s=115),
            },
        ],  # fmt: skip
        LINES,
    )
    assert not result["better"]
    assert "Длиннее песни (2:35 против 1:55)" in result["problems"][0]["text"]


# ---------------------------------------------------------------------------
# После review 19.11.2026 (critic, code-reviewer)
# ---------------------------------------------------------------------------


def test_a_reupload_of_the_same_censored_audio_is_not_the_best():
    """Перезалив того же подцензурного клипа отличий от файла не даёт — это не
    «чисто». Лучшая — версия, у которой слово на месте тишины слышно."""
    result = repair.assess(
        233.0,
        [
            {"video_id": "copy", "kind": "upload", "duration": 234, "compared": compared(0.97)},
            {
                "video_id": "orig",
                "kind": "upload",
                "duration": 234,
                "compared": compared(0.93, spots=[(30.0, 30.5, "file")]),
            },
        ],  # fmt: skip
        LINES,
    )
    assert result["best"] == "orig" and result["better"]


def test_without_a_studio_a_file_of_the_lyrics_length_reads_words_in_its_own_time():
    """Файл — студийная из YouTube Music (её видео в кандидаты не берётся),
    кандидат — клип с 20-секундным вступлением: слово ищется по времени файла,
    а не по сдвигу клипа."""
    result = repair.assess(
        213.0,
        [
            {
                "video_id": "clip",
                "kind": "clip",
                "duration": 234,
                "compared": compared(
                    0.95, lag=-20.0, spots=[(30.0, 30.5, "file")], file_s=213, cand_s=234
                ),
            }
        ],  # fmt: skip
        LINES,
        lyrics_seconds=213.0,
    )
    assert [p["kind"] for p in result["problems"]] == ["words"]
    assert "курим" in result["problems"][0]["text"].lower()


def test_an_auto_queued_track_without_lyrics_is_not_dropped(lib, monkeypatch):
    """Положен за слова про наркотики — без текста слова не сверены: остаётся
    карточкой, а не уходит из «Клипов» молча."""
    monkeypatch.setattr(studio, "candidates", lambda a, t: [found("stud", "studio", 1)])
    monkeypatch.setattr(repair, "_download", lambda cand, into: (
        into.mkdir(parents=True, exist_ok=True) or shutil.copy(FIXTURE, into / "stud.m4a")
        and into / "stud.m4a"))  # fmt: skip
    monkeypatch.setattr(censor, "available", lambda: True)
    monkeypatch.setattr(censor, "compare", lambda f, c: compared(0.99, file_s=1, cand_s=1))
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: [])
    monkeypatch.setattr(repair, "_cut", lambda *a: True)

    repair.queue_auto(TRACK, "в тексте слова про наркотики — не сверена")
    repair.process_one()

    assert _klipy() == [TRACK]
    assert _row()["status"] == "ready"


def test_when_every_download_fails_it_is_a_failure_not_a_verdict(lib, monkeypatch):
    monkeypatch.setattr(studio, "candidates", lambda a, t: [found("stud", "studio", 1)])

    def broken(cand, into):
        raise RuntimeError("ERROR: Sign in to confirm your age")

    monkeypatch.setattr(repair, "_download", broken)
    monkeypatch.setattr(censor, "available", lambda: True)
    playlists.create(repair.PLAYLIST, [TRACK])
    repair.refresh()
    repair.process_one()
    row = _row()
    assert row["status"] == "failed" and "ни одну версию" in row["error"]


def test_a_rate_limit_silences_the_background_for_an_hour(lib, monkeypatch):
    monkeypatch.setattr(studio, "candidates", lambda a, t: [found("stud", "studio", 1)])

    def limited(cand, into):
        raise RuntimeError("HTTP Error 429: Too Many Requests")

    monkeypatch.setattr(repair, "_download", limited)
    monkeypatch.setattr(censor, "available", lambda: True)
    monkeypatch.setattr(runtime, "pause_youtube", lambda seconds: None)
    playlists.create(repair.PLAYLIST, [TRACK])
    repair.refresh()
    repair.process_one()
    assert repair._banned_until - time.monotonic() > 3000
    assert repair._users_turn()


def test_a_job_cut_by_a_restart_is_queued_again(lib):
    db.db_exec(
        "INSERT INTO repairs(path, status, auto, attempts, next_at, updated_at)"
        " VALUES (?, 'working', 0, 0, 0, ?)",
        (TRACK, time.time()),
    )
    repair._reset_working()
    assert _row()["status"] == "queued"


def test_a_playlist_that_cannot_be_read_keeps_the_examinations(examined, monkeypatch):
    def broken(name):
        raise OSError("диск занят")

    monkeypatch.setattr(playlists, "read", broken)
    repair.refresh()
    assert _row()["status"] == "ready"
    assert repair._work_dir(TRACK).exists()


def test_a_probe_track_the_user_puts_in_klipy_is_theirs(lib):
    repair.probe_later(TRACK, "студийная без сверки")
    playlists.create(repair.PLAYLIST, [TRACK])
    repair.refresh()
    assert _row()["status"] == "queued" and _row()["auto"] == 0


def test_a_new_studio_on_a_path_repaired_before_is_probed(examined):
    repair.replace(TRACK, "upl")
    repair.probe_later(TRACK, "моя ссылка при замене — студийная")
    assert _row()["status"] == "probe"


def test_a_change_that_keeps_mtime_and_size_still_stops_the_replace(examined, lib):
    """Правка тегов на месте сохраняет mtime и часто размер; ctime — нет."""
    lib.chmod(0o640)
    with pytest.raises(repair.Refused, match="изменился"):
        repair.replace(TRACK, "upl")


def test_replace_drops_the_old_loudness_tags(examined, lib, monkeypatch):
    from adder import loudness

    audio = MP4(lib)
    audio["----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"] = [b"-9.00 dB"]
    audio.save()
    monkeypatch.setattr(loudness, "apply", lambda path: None)  # замер не вышел
    repair.retry(TRACK)
    repair.process_one()
    repair.replace(TRACK, "upl")
    assert "----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN" not in MP4(lib).tags


def test_without_a_studio_a_cut_file_is_still_named_shorter():
    """Повторный review: без студийной длина песни — не длина файла, иначе
    «короче» не срабатывает никогда, а любая полная версия — «со сценами»."""
    result = repair.assess(
        190.0,
        [
            {
                "video_id": "u",
                "kind": "upload",
                "duration": 210,
                "compared": compared(0.95, file_s=190, cand_s=210),
            }
        ],  # fmt: skip
        LINES,
        lyrics_seconds=190.0,
        song_seconds=None,
    )
    assert [p["kind"] for p in result["problems"]] == ["shorter"]
    assert result["best"] == "u" and result["better"]


def test_a_version_with_only_one_of_two_muted_words_is_not_better():
    lines = [*LINES, {"at": 60.0, "line": "Снова курим"}, {"at": 64.0, "line": "Всё"}]
    result = repair.assess(
        233.0,
        [
            {
                "video_id": "half",
                "kind": "upload",
                "duration": 234,
                "compared": compared(0.95, spots=[(30.0, 30.5, "file")]),
            },
            {
                "video_id": "full",
                "kind": "clip",
                "duration": 234,
                "compared": compared(0.95, spots=[(30.0, 30.5, "file"), (61.0, 61.5, "file")]),
            },
        ],  # fmt: skip
        lines,
    )
    assert result["best"] == "full" and result["better"]


# ---------------------------------------------------------------------------
# «Откатить замену»
# ---------------------------------------------------------------------------


def _samples(file) -> bytes:
    """Сам звук, без тегов."""
    done = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(file), "-map", "0:a", "-c", "copy", "-f", "md5", "-"],
        capture_output=True,
        check=True,
    )
    return done.stdout


def _kept_sounds() -> list[bytes]:
    return [_samples(f) for f in repair.BACKUP_DIR.rglob("*.m4a")]


def _other_sound(target: Path, hertz: int = 900) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={hertz}:duration=2"]
        + ["-c:a", "aac", str(target)],
        check=True,
    )
    return target


def test_undo_brings_the_old_sound_back_with_todays_tags(lib, tmp_path):
    original = lib.read_bytes()
    old_sound = _samples(lib)
    assert repair.undoable() == []
    with pytest.raises(repair.Refused, match="нечего"):
        repair.undo(TRACK)  # не заменяли
    assert lib.read_bytes() == original

    new = _other_sound(tmp_path / "new.m4a")
    repair.swap_for(TRACK, new, "https://youtu.be/new", repair._stamp(lib))
    replaced_sound = _samples(lib)
    assert replaced_sound != old_sound
    assert repair.undoable() == [TRACK]
    audio = MP4(lib)
    audio["\xa9cmt"] = ["поправлено после замены"]
    audio.save()
    before = lib.stat()
    marked = repair.replaced_since(0)[0]["at"]

    repair.undo(TRACK)

    assert _samples(lib) == old_sound
    tags = MP4(lib).tags
    assert tags["\xa9cmt"] == ["поправлено после замены"]
    assert "----:com.apple.iTunes:SOURCE_URL" not in tags  # ссылка была от снятой версии
    assert lib.stat().st_mtime_ns == before.st_mtime_ns
    # Ничего не потеряно: оригинал на месте, снятая версия рядом.
    assert (repair.BACKUP_DIR / TRACK).read_bytes() == original
    assert replaced_sound in _kept_sounds()
    # Телефон перекачает, а второй раз откатывать нечего.
    assert repair.replaced_since(0)[0]["at"] > marked
    assert repair.undoable() == []
    with pytest.raises(repair.Refused):
        repair.undo(TRACK)
    assert not list(lib.parent.glob(".*"))


def test_a_track_put_back_to_klipy_after_undo_is_examined_again(lib, tmp_path):
    new = _other_sound(tmp_path / "new.m4a")
    repair.swap_for(TRACK, new, "", repair._stamp(lib))
    repair.undo(TRACK)
    repair.refresh()
    assert _row() is None  # в «Клипах» его не было
    playlists.create("Клипы", [TRACK])
    repair.refresh()
    assert _row()["status"] == "queued"


def test_undo_refuses_a_path_outside_the_library(lib):
    with pytest.raises(repair.Refused):
        repair.undo("../../etc/passwd")


# ---------------------------------------------------------------------------
# «Без цензуры»: решение по каждому треку (adder/uncensored.py)
# ---------------------------------------------------------------------------


@pytest.fixture()
def audited(lib):
    # «Заменить все» помнит ход в памяти модуля: прошлый тест не должен в нём остаться.
    uncensored._all.update(running=False, done=0, total=0, failed=[], finished=None)
    # Другие тесты оставляют поднятым флаг остановки службы — «Заменить все»
    # тогда честно встаёт на первом же треке.
    runtime.shutdown_event.clear()
    for name in ("keep", "clips"):
        (uncensored.DATA / name).mkdir(parents=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=700:duration=2"]
        + [str(uncensored.DATA / "keep" / "777.mp3")],
        check=True,
    )
    (uncensored.DATA / "clips" / "a.mp3").write_bytes(b"clip")
    st = lib.stat()
    entry = {
        "id": "777",
        "group": "censored",
        "stamp": [st.st_mtime_ns, st.st_size, 1, 1],
        "clips": ["a.mp3", "../state.json"],
        "why": "у вас тише: 0:26",
        "title": "Champagne Squirt",
        "artist": "PHARAOH",
    }
    state = {
        TRACK: entry,
        "PHARAOH Boulevard Depo/Singles/Нет файла.m4a": entry,
        "Другой/Singles/Совпал.m4a": {**entry, "group": "same"},
    }
    (uncensored.DATA / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return lib


def _waiting():
    return [i["path"] for i in uncensored.listing()["items"]]


def test_uncensored_lists_only_what_can_be_decided(audited):
    assert _waiting() == [TRACK]
    assert uncensored.clip(TRACK, 0).read_bytes() == b"clip"
    for wrong in (1, 2, -1):  # чужая папка, за краем
        with pytest.raises(repair.Refused):
            uncensored.clip(TRACK, wrong)
    copy = uncensored.DATA / "keep" / "777.mp3"
    copy.rename(copy.with_suffix(".нет"))
    assert _waiting() == []  # менять не на что
    copy.with_suffix(".нет").rename(copy)
    audited.write_bytes(audited.read_bytes() + b"0")  # файл уже другой — сверка не про него
    assert _waiting() == []
    with pytest.raises(repair.Refused):
        uncensored.replace(TRACK)


def test_uncensored_keep_leaves_the_file_and_can_be_taken_back(audited):
    original = audited.read_bytes()
    uncensored.keep(TRACK)
    assert _waiting() == [] and audited.read_bytes() == original
    with pytest.raises(repair.Refused):
        uncensored.replace(TRACK)
    assert uncensored.again(TRACK)["waiting"]
    assert _waiting() == [TRACK]


def test_uncensored_replaces_one_track_and_it_can_be_undone(audited):
    original, old_sound = audited.read_bytes(), _samples(audited)
    uncensored.replace(TRACK)
    assert _samples(audited) != old_sound
    tags = MP4(audited).tags
    assert tags["\xa9cmt"] == ["мои теги"]
    assert tags["----:com.apple.iTunes:SOURCE_URL"][0].decode().endswith("/track/777")
    assert (repair.BACKUP_DIR / TRACK).read_bytes() == original
    assert _waiting() == [] and not list(repair.DIR.glob("*"))
    assert repair.undoable() == [TRACK]
    repair.undo(TRACK)
    assert _samples(audited) == old_sound
    assert _waiting() == []  # решение принято: сам в список не вернётся


def test_uncensored_copy_that_does_not_play_changes_nothing(audited):
    original = audited.read_bytes()
    (uncensored.DATA / "keep" / "777.mp3").write_bytes(b"not audio")
    with pytest.raises(repair.Refused, match="не тронут"):
        uncensored.replace(TRACK)
    assert audited.read_bytes() == original
    assert _waiting() == [TRACK] and not list(repair.DIR.glob("*"))


def _second_track(lib, name: str, group: str) -> str:
    """Ещё один трек фонотеки и его строка сверки в группе ``group``."""
    path = f"Другой/Singles/{name}.m4a"
    target = config.LIBRARY / path
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(lib, target)
    library.invalidate_library_index()
    state_file = uncensored.DATA / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    st = target.stat()
    state[path] = {**state[TRACK], "group": group, "stamp": [st.st_mtime_ns, st.st_size, 1, 1]}
    state_file.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_uncensored_also_lists_what_needs_an_ear_after_the_ready_ones(audited):
    """Ревью 20.12, п. 9: 75 «послушать самому» и 4 перемонтированных никуда
    не попадали. Теперь — в том же списке, после готовых, со своей пометкой."""
    listen = _second_track(audited, "А сначала по алфавиту", "listen")
    edit = _second_track(audited, "Перемонтирован", "censored-edit")
    _second_track(audited, "Совсем другой", "other-mix")
    items = uncensored.listing()["items"]
    assert [(i["path"], i["kind"]) for i in items] == [
        (TRACK, "ready"),
        (edit, "edit"),
        (listen, "listen"),
    ]
    assert uncensored.counts()["ready"] == 1 and uncensored.counts()["other"] == 2


def _wait_all():
    for _ in range(600):
        status = uncensored.all_status()
        if not status["running"]:
            return status
        time.sleep(0.05)
    raise AssertionError("«Заменить все» не закончилось")


def test_replace_all_takes_only_the_ready_ones_and_each_can_be_undone(audited):
    """Ревью 20.12, п. 1, решение владельца: только по кнопке, но можно все
    разом. «Послушать» и перемонтированные кнопка не трогает."""
    listen = _second_track(audited, "Послушать", "listen")
    listen_before = (config.LIBRARY / listen).read_bytes()
    original = audited.read_bytes()
    assert uncensored.replace_all()["total"] == 1
    status = _wait_all()
    assert status["done"] == 1 and status["failed"] == [] and status["finished"]
    assert audited.read_bytes() != original
    assert (config.LIBRARY / listen).read_bytes() == listen_before
    assert [i["path"] for i in uncensored.listing()["items"]] == [listen]
    assert repair.undoable() == [TRACK]
    with pytest.raises(repair.Refused, match="нет"):
        uncensored.replace_all()  # готовых больше нет


def test_replace_all_reports_a_track_that_failed_and_goes_on(audited):
    (uncensored.DATA / "keep" / "777.mp3").write_bytes(b"not audio")
    original = audited.read_bytes()
    uncensored.replace_all()
    status = _wait_all()
    assert status["done"] == 1
    assert status["failed"] == [{"path": TRACK, "why": "Чистая копия не читается — трек не тронут"}]
    assert audited.read_bytes() == original


@pytest.fixture()
def old_clip(audited):
    """Прежний клип того же трека, снятый 6 ноября (ревью 20.12, п. 10)."""
    copy = uncensored.OLD_CLIPS / TRACK
    copy.parent.mkdir(parents=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=2"]
        + ["-c:a", "aac", str(copy)],
        check=True,
    )
    (uncensored.CLIPS_DATA / "clips").mkdir(parents=True)
    (uncensored.CLIPS_DATA / "clips" / "b.mp3").write_bytes(b"old clip")
    st = audited.stat()
    entry = {"group": "listen", "stamp": [st.st_mtime_ns, st.st_size], "clips": ["b.mp3"],
             "why": "сейчас тише", "title": "Champagne Squirt", "artist": "PHARAOH"}  # fmt: skip
    (uncensored.CLIPS_DATA / "state.json").write_text(json.dumps({TRACK: entry}), encoding="utf-8")
    return copy


def test_a_clean_copy_wins_over_the_old_clip(old_clip):
    items = uncensored.listing()["items"]
    assert [(i["path"], i["kind"], i["old_clip"]) for i in items] == [(TRACK, "ready", False)]
    assert uncensored.clip(TRACK, 0).read_bytes() == b"clip"


def test_the_old_clip_comes_back_as_it_was_and_can_be_undone(old_clip, audited):
    (uncensored.DATA / "state.json").unlink()
    items = uncensored.listing()["items"]
    assert [(i["path"], i["kind"], i["old_clip"]) for i in items] == [(TRACK, "listen", True)]
    assert uncensored.clip(TRACK, 0).read_bytes() == b"old clip"
    # «Заменить все» старые клипы не трогает: их решает ухо.
    with pytest.raises(repair.Refused):
        uncensored.replace_all()

    before, wanted = repair._sound(audited), repair._sound(old_clip)
    done = uncensored.replace(TRACK)

    assert "прежний клип" in done["note"]
    assert repair._sound(audited) == wanted  # тот же звук, без перекодирования
    assert old_clip.is_file()  # сам бэкап 6 ноября остался на месте
    assert _waiting() == []
    repair.undo(TRACK)
    assert repair._sound(audited) == before


def test_replace_all_never_brings_an_old_clip_back(old_clip, lib):
    (uncensored.DATA / "state.json").unlink()
    before = lib.read_bytes()
    with pytest.raises(repair.Refused, match="уже нет"):
        uncensored.replace(TRACK, ready_only=True)
    assert lib.read_bytes() == before


def test_no_old_clip_on_disk_means_nothing_to_offer(old_clip):
    (uncensored.DATA / "state.json").unlink()
    old_clip.unlink()
    assert _waiting() == []


def test_undo_and_uncensored_need_the_key(audited):
    client = TestClient(app_module.app)
    for method, url in (
        ("get", "/api/repairs/undoable"),
        ("get", "/api/uncensored"),
        ("get", "/api/uncensored/listen?path=x"),
        ("post", "/api/repairs/undo"),
        ("post", "/api/uncensored/replace"),
        ("post", "/api/uncensored/keep"),
        ("post", "/api/uncensored/replace-all"),
        ("get", "/api/repairs/replaced"),
        ("post", "/api/repairs/drop-old-sound"),
        ("post", "/api/repairs/queue"),
        ("get", "/api/repairs/unchecked"),
    ):
        answer = client.request(method, url, json={"path": TRACK} if method == "post" else None)
        assert answer.status_code == 401, url
    good = {"Authorization": f"Bearer {config.API_TOKEN}"}
    assert client.get("/api/uncensored", headers=good).json()["items"][0]["path"] == TRACK
    assert (
        client.post("/api/uncensored/delete", headers=good, json={"path": TRACK}).status_code == 422
    )
    assert client.post("/api/repairs/undo", headers=good, json={"path": TRACK}).status_code == 409


def _swap(lib, tmp_path, hertz: int) -> bytes:
    repair.swap_for(TRACK, _other_sound(tmp_path / "n.m4a", hertz), "", repair._stamp(lib))
    return _samples(lib)


def test_two_replacements_lose_nothing_and_are_undone_one_by_one(lib, tmp_path):
    """Рецензия 17.12: вторая замена стирала первую без копии, а откат
    возвращал не то, что было до неё."""
    first = _samples(lib)
    second = _swap(lib, tmp_path, 900)
    third = _swap(lib, tmp_path, 500)
    assert len({first, second, third}) == 3
    repair.undo(TRACK)
    assert _samples(lib) == second and repair.undoable() == [TRACK]
    fourth = _swap(lib, tmp_path, 300)
    repair.undo(TRACK)
    assert _samples(lib) == second
    repair.undo(TRACK)
    assert _samples(lib) == first and repair.undoable() == []
    assert {first, second, third, fourth} <= set(_kept_sounds())


def test_undo_does_not_touch_a_file_that_came_another_way(lib, tmp_path):
    _swap(lib, tmp_path, 900)
    shutil.copy(_other_sound(tmp_path / "other.m4a", 500), lib)  # удалили и добавили заново
    strange = lib.read_bytes()
    for _ in range(2):
        with pytest.raises(repair.Refused, match="другим"):
            repair.undo(TRACK)
    assert lib.read_bytes() == strange
    assert db.db_query("SELECT state FROM repair_swaps") == [{"state": "done"}]
    # Замена по ссылке на тот же путь снимает откат сразу.
    _swap(lib, tmp_path, 700)
    assert repair.undoable() == [TRACK]
    repair.after_replacement(TRACK, TRACK)
    assert repair.undoable() == []


def test_undo_survives_klipy_and_keep(lib, tmp_path):
    first = _samples(lib)
    _swap(lib, tmp_path, 900)
    playlists.create("Клипы", [TRACK])
    repair.refresh()
    assert _row()["status"] == "queued" and repair.undoable() == [TRACK]
    repair.keep(TRACK)
    repair.undo(TRACK)
    assert _samples(lib) == first


@pytest.mark.parametrize("moment", ["before", "after", "inside", "undo"])
def test_a_stop_in_the_middle_of_a_swap_is_finished_at_the_next_start(
    lib, tmp_path, monkeypatch, moment
):
    first = _samples(lib)
    if moment == "undo":
        second = _swap(lib, tmp_path, 900)

    class Killed(BaseException):
        pass

    def killed(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as m:
        if moment == "before":
            # Убитый процесс не прибирает за собой: запись «begun» остаётся.
            real = db.db_exec
            m.setattr(
                db, "db_exec", lambda q, p=(): killed() if q.startswith("DELETE") else real(q, p)
            )
            m.setattr(repair.shutil, "move", killed)
        elif moment == "inside":
            # Звук на месте, отметка для телефона ещё не записана.
            m.setattr(repair, "_after_swap", killed)
        else:
            m.setattr(repair, "_close_swap", killed)
        with pytest.raises(Killed):
            if moment == "undo":
                repair.undo(TRACK)
            else:
                _swap(lib, tmp_path, 900)
    assert db.db_query("SELECT * FROM repair_swaps WHERE state = 'begun'")
    (repair.DIR / "clean-old").mkdir(parents=True)

    repair.finish_swaps()

    assert not db.db_query("SELECT * FROM repair_swaps WHERE state = 'begun'")
    assert not (repair.DIR / "clean-old").exists()
    if moment == "before":
        assert _samples(lib) == first and repair.undoable() == []
    elif moment in ("after", "inside"):
        assert _samples(lib) != first and repair.undoable() == [TRACK]
        assert [r["path"] for r in repair.replaced_since(0)] == [TRACK]
        repair.undo(TRACK)
        assert _samples(lib) == first
    else:
        assert _samples(lib) == first and repair.undoable() == []
        assert second in _kept_sounds()


def test_replacements_made_before_the_journal_can_be_undone(examined, lib):
    # Выход TestClient из прошлых тестов оставляет флаг остановки поднятым,
    # а внесение старых замен по нему прерывается.
    runtime.shutdown_event.clear()
    first = _samples(lib)
    repair.replace(TRACK, "upl")
    db.db_exec("DELETE FROM repair_swaps")  # как на сервере до 17.12.2026
    assert repair.undoable() == []
    repair.adopt_old_swaps()
    repair.adopt_old_swaps()
    assert len(db.db_query("SELECT * FROM repair_swaps")) == 1
    repair.undo(TRACK)
    assert _samples(lib) == first
    # Файл с чужой ссылкой — не та замена: откат не предлагается.
    db.db_exec("DELETE FROM repair_swaps")
    repair.adopt_old_swaps()
    assert repair.undoable() == []


@pytest.mark.parametrize("error", [RuntimeError("сеть"), repair.Retry("потом")])
def test_a_failed_examination_does_not_undo_a_decision(lib, tmp_path, monkeypatch, error):
    """Пока трек разбирали, его заменили: ошибка разбора пишет поверх."""
    playlists.create("Клипы", [TRACK])
    repair.refresh()

    def examine(path):
        _swap(lib, tmp_path, 900)
        raise error

    monkeypatch.setattr(repair, "examine", examine)
    assert repair.process_one()
    assert _row()["status"] == "done"
    assert _klipy() == []


@pytest.mark.parametrize(
    "state", ["[]", "null", "5", '{"a": null}', '{"a": []}', "{", '{"T": {"group": "censored"}}']
)
def test_a_broken_audit_file_is_an_empty_list(lib, state):
    uncensored.DATA.mkdir(parents=True)
    (uncensored.DATA / "state.json").write_text(state.replace('"T"', json.dumps(TRACK)))
    assert uncensored.listing()["items"] == []


def test_an_unchecked_interrupted_swap_waits_for_the_next_start(lib, tmp_path, monkeypatch):
    """Рецензия 17.12: без ffmpeg при старте замена забывалась, и откат пропадал."""
    with monkeypatch.context() as m:
        m.setattr(repair, "_close_swap", lambda swap: None)  # остановка после обмена
        _swap(lib, tmp_path, 900)
    with monkeypatch.context() as m:
        m.setattr(repair, "_sound", lambda file: (_ for _ in ()).throw(repair.Refused("нет")))
        repair.finish_swaps()
    assert db.db_query("SELECT state FROM repair_swaps") == [{"state": "begun"}]
    repair.finish_swaps()
    assert repair.undoable() == [TRACK]


def test_old_swaps_do_not_overwrite_what_the_owner_just_did(examined, lib, tmp_path, monkeypatch):
    """Рецензия 17.12: внесение старых замен шло без замка и ложилось поверх
    замены, сделанной владельцем в ту же минуту."""
    runtime.shutdown_event.clear()
    first = _samples(lib)
    repair.replace(TRACK, "upl")
    second = _samples(lib)
    db.db_exec("DELETE FROM repair_swaps")
    real = repair._sound
    calls = []

    def sound_while_the_owner_replaces(file):
        if not calls:
            calls.append(file)
            _swap(lib, tmp_path, 500)  # владелец нажал «Заменить»
        return real(file)

    monkeypatch.setattr(repair, "_sound", sound_while_the_owner_replaces)
    repair.adopt_old_swaps()
    monkeypatch.setattr(repair, "_sound", real)
    assert len(db.db_query("SELECT * FROM repair_swaps")) == 1
    repair.undo(TRACK)
    assert _samples(lib) == second
    assert first in _kept_sounds()


def test_replaced_lists_every_undoable_swap_newest_first(lib, tmp_path):
    """Ревью 20.12, п. 15: «Вернуть» жило 12 секунд, потом надо было помнить трек."""
    assert repair.replaced() == {"items": [], "bytes": 0}
    _swap(lib, tmp_path, 300)
    listing = repair.replaced()
    assert [i["path"] for i in listing["items"]] == [TRACK]
    assert listing["items"][0]["title"] == "Champagne Squirt"
    assert listing["bytes"] > 0
    repair.undo(TRACK)
    assert repair.replaced()["items"] == []


def test_dropping_old_sound_frees_the_space_and_ends_undo(lib, tmp_path):
    """Ревью 20.12, п. 40: папка растёт; чистить по сроку нельзя — на ней
    держится «Вернуть». Только кнопкой, и после неё вернуть нечего."""
    sound = _swap(lib, tmp_path, 300)
    assert repair.drop_old_sound()["freed"] > 0
    assert not repair.BACKUP_DIR.exists() or not any(repair.BACKUP_DIR.rglob("*"))
    assert repair.undoable() == [] and repair.replaced()["items"] == []
    assert _samples(lib) == sound  # новый звук на месте
    with pytest.raises(repair.Refused):
        repair.undo(TRACK)
    _swap(lib, tmp_path, 500)  # следующая замена снова с «Вернуть»
    assert repair.undoable() == [TRACK]


def test_heard_censored_puts_the_track_into_clips_once(lib):
    """Ревью 20.12, п. 3: услышал заглушённое — одно нажатие, дальше служба."""
    assert repair.ask_clean(TRACK) == {"path": TRACK, "playlist": repair.PLAYLIST}
    row = db.db_query("SELECT status, auto, reason FROM repairs WHERE path = ?", (TRACK,))[0]
    assert (row["status"], row["auto"], row["reason"]) == ("queued", 0, repair.HEARD)
    assert TRACK in [e.path for e in playlists.read(repair.PLAYLIST).entries]
    assert repair.ask_clean(TRACK)["already"]  # второй раз — не ошибка и не вторая строка
    assert db.db_query("SELECT COUNT(*) AS n FROM repairs")[0]["n"] == 1


def test_no_swearing_reuploads_go_to_clips_once(lib):
    """Ревью 20.12, п. 7: «(БЕЗ МАТА)» — перезалив с вырезанным матом."""
    other = config.LIBRARY / "Платина/Singles/Грязный тип (Бомжи) (БЕЗ МАТА).m4a"
    other.parent.mkdir(parents=True)
    shutil.copy(lib, other)
    library.invalidate_library_index()
    rel = str(other.relative_to(config.LIBRARY))
    assert repair.queue_no_swearing() == [rel]
    assert rel in _klipy() and TRACK not in _klipy()
    assert db.db_query("SELECT reason FROM repairs WHERE path = ?", (rel,))[0]["reason"] == (
        repair.NO_SWEARING_REASON
    )
    repair.keep(rel)  # «Оставить» — больше не предлагать
    assert repair.queue_no_swearing() == []


def test_a_track_without_synced_lyrics_waits_and_is_listed(lib, monkeypatch):
    """Ревью 20.12, п. 6: без текста по времени трек ложился без сверки, и
    предупреждение оставалось только в карточке загрузки. Теперь он виден
    в списке и проверяется снова, через сутки, а не забывается."""
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: [])
    repair.probe_later(TRACK, "студийная не сверена")
    repair.process_one()
    row = _row()
    assert row["status"] == "probe" and row["next_at"] > time.time() + 23 * 3600
    assert [i["path"] for i in repair.unchecked()] == [TRACK]
    assert "текста пока нет" in repair.unchecked()[0]["why"]
    # Текст появился, слов про наркотики нет — сверено, из списка ушёл.
    db.db_exec("UPDATE repairs SET next_at = 0 WHERE path = ?", (TRACK,))
    monkeypatch.setattr(censor, "synced_lyrics", lambda a, t, d: CLEAN_LINES)
    repair.process_one()
    assert repair.unchecked() == []


def test_a_no_swearing_track_removed_by_hand_is_not_brought_back(lib):
    """Рецензия 21.12: убрал из «Клипов» руками — refresh стирал строку, и
    queue_no_swearing возвращал трек на следующем круге."""
    other = config.LIBRARY / "Платина/Singles/Самый свежий на бите (БЕЗ МАТА).m4a"
    other.parent.mkdir(parents=True)
    shutil.copy(lib, other)
    library.invalidate_library_index()
    rel = str(other.relative_to(config.LIBRARY))
    assert repair.queue_no_swearing() == [rel]
    current = playlists.read(repair.PLAYLIST)
    playlists.write(
        repair.PLAYLIST, [e.path for e in current.entries if e.path != rel], current.revision
    )
    repair.refresh()
    assert repair.queue_no_swearing() == []
    assert rel not in _klipy()


def test_old_sound_is_not_dropped_while_replace_all_runs(lib, tmp_path, monkeypatch):
    _swap(lib, tmp_path, 300)
    monkeypatch.setitem(uncensored._all, "running", True)
    with pytest.raises(repair.Refused, match="Заменить все"):
        repair.drop_old_sound()
    assert repair.undoable() == [TRACK]
