"""«Продолжить на другом устройстве» (adder/handoff.py, PUT/GET /api/now)."""

import pytest
from fastapi.testclient import TestClient

from adder import config

LAPTOP = "laptop-0001"
PHONE = "phone-00002"
TRACK = {"path": "A/Singles/a.m4a", "artist": "A", "title": "a"}
QUEUE = {"v": 1, "queue": [TRACK, {"path": "B/Singles/b.m4a"}], "index": 0, "shuffle": False}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    from adder import app as app_module

    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-secret"})
        yield test_client


def report(client, device, label="ноутбуке", **kw):
    body = {"device": device, "label": label, "track": TRACK, "at": 30, "stamp": 7, "playing": True}
    body.update(kw)
    r = client.put("/api/now", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_the_other_device_sees_what_played_and_its_queue(client):
    assert client.get("/api/now").json() == {"now": None}
    assert report(client, LAPTOP, claim=True, queue=QUEUE)["yield"] is False
    report(client, LAPTOP, at=42)  # место без очереди — та же метка
    now = client.get("/api/now").json()["now"]
    assert now["device"] == LAPTOP and now["label"] == "ноутбуке"
    assert 42 <= now["at"] < 47  # трек играет: место идёт и между запросами
    assert now["playing"] is True and now["track"]["path"] == TRACK["path"]
    saved = client.get("/api/now/queue", params={"stamp": 7}).json()
    assert [t["path"] for t in saved["queue"]] == ["A/Singles/a.m4a", "B/Singles/b.m4a"]
    # Метка другая — эта очередь уже не та.
    assert client.get("/api/now/queue", params={"stamp": 8}).status_code == 404


def test_a_new_queue_without_its_contents_is_asked_for(client):
    report(client, LAPTOP, claim=True, queue=QUEUE)
    answer = report(client, LAPTOP, stamp=8)  # очередь сменилась, а прислали только место
    assert answer.get("need_queue") is True
    assert client.get("/api/now").json()["now"]["stamp"] == 7


def test_continue_on_the_phone_pauses_the_laptop(client):
    report(client, LAPTOP, claim=True, queue=QUEUE)
    assert (
        client.post("/api/now/take", json={"device": PHONE, "label": "айфоне"}).status_code == 200
    )
    report(client, PHONE, label="айфоне", claim=True, queue=QUEUE, stamp=9)
    # Ноутбук ещё играет — следующий его отчёт: встань на паузу.
    answer = report(client, LAPTOP)
    assert answer == {"yield": True, "to": "айфоне"}
    # Пока ноутбук на паузе, запись — про телефон.
    report(client, LAPTOP, playing=False)
    assert client.get("/api/now").json()["now"]["device"] == PHONE
    # Нажали «играть» на ноутбуке — теперь пауза телефону.
    assert report(client, LAPTOP, claim=True, queue=QUEUE)["yield"] is False
    assert report(client, PHONE, label="айфоне", stamp=9)["yield"] is True


def test_a_huge_or_empty_queue_is_refused(client):
    body = {"device": LAPTOP, "track": TRACK, "stamp": 1, "queue": {"queue": []}}
    assert client.put("/api/now", json=body).status_code == 422
    body["queue"] = {"queue": [TRACK] * 20001}
    assert client.put("/api/now", json=body).status_code == 422


def test_now_needs_the_token(client):
    client.headers.pop("Authorization")
    assert client.get("/api/now").status_code == 401
    assert client.put("/api/now", json={"device": LAPTOP}).status_code == 401


def test_a_claim_without_a_queue_is_not_lost(client):
    """Рецензия 24.11: телефон перезаписал очередь, ноутбук нажал «играть», не
    прислав свою (та же метка), — сервер ответил need_queue и забыл заявку, и
    следующий отчёт ноутбука получил «пауза»."""
    report(client, LAPTOP, claim=True, queue=QUEUE)
    client.post("/api/now/take", json={"device": PHONE, "label": "айфоне"})
    report(client, PHONE, label="айфоне", claim=True, queue=QUEUE, stamp=9)
    answer = report(client, LAPTOP, claim=True)  # без очереди
    assert answer.get("need_queue") is True and answer["yield"] is False
    assert report(client, LAPTOP)["yield"] is False
    assert report(client, PHONE, label="айфоне", stamp=9)["yield"] is True


def test_a_late_claim_from_a_silent_phone_does_not_stop_the_laptop(client, monkeypatch):
    """Телефон играл без связи, встал на паузу и вернулся в сеть: его заявка
    «слушают здесь» останавливала музыку на ноутбуке."""
    from adder import handoff

    clock = [1000.0]
    monkeypatch.setattr(handoff.time, "time", lambda: clock[0])
    phone = {"label": "айфоне", "claim": True, "queue": QUEUE, "stamp": 9}
    report(client, LAPTOP, claim=True, queue=QUEUE)
    assert report(client, PHONE, playing=False, **phone) == {"yield": False, "to": "ноутбуке"}
    assert report(client, LAPTOP)["yield"] is False
    assert client.get("/api/now").json()["now"]["device"] == LAPTOP
    # А «играть» на телефоне забирает, как и раньше.
    assert report(client, PHONE, **phone)["yield"] is False
    assert report(client, LAPTOP)["yield"] is True

    # Ноутбук на паузе или давно молчит — место с телефона важнее.
    report(client, LAPTOP, claim=True, queue=QUEUE)
    report(client, LAPTOP, playing=False)
    report(client, PHONE, playing=False, **phone)
    assert client.get("/api/now").json()["now"]["device"] == PHONE
    report(client, LAPTOP, claim=True, queue=QUEUE)
    clock[0] += handoff.SILENT_AFTER + 1
    report(client, PHONE, playing=False, **phone)
    assert client.get("/api/now").json()["now"]["device"] == PHONE


def test_the_place_of_a_silent_device_is_not_counted_on(client, monkeypatch):
    from adder import handoff

    clock = [1000.0]
    monkeypatch.setattr(handoff.time, "time", lambda: clock[0])
    track = dict(TRACK, duration=100)
    report(client, LAPTOP, claim=True, queue=QUEUE, track=track, at=30)
    clock[0] += 12
    now = client.get("/api/now").json()["now"]
    assert now["playing"] is True and now["at"] == 42 and now["age"] == 12
    clock[0] += 200  # трек кончился бы — дальше конца не считаем
    now = client.get("/api/now").json()["now"]
    # Молчит дольше минуты: закрыли вкладку — «играло», место — последнее.
    assert now["playing"] is False and now["at"] == 30
    clock[0] = 1000.0 + 55
    assert client.get("/api/now").json()["now"]["at"] == 85
    report(client, LAPTOP, track=track, at=95)
    clock[0] += 20
    assert client.get("/api/now").json()["now"]["at"] == 99  # конец трека − 1 с


def test_a_playing_track_is_not_written_down_every_ten_seconds(client, monkeypatch):
    """П. 31: отчёт раз в 10 с, а в базу — только перемены и раз в SAVE_EVERY."""
    from adder import handoff

    clock = [1000.0]
    monkeypatch.setattr(handoff.time, "time", lambda: clock[0])
    saved = []
    real = handoff._store
    monkeypatch.setattr(handoff, "_store", lambda key, value: (saved.append(key), real(key, value)))
    track = dict(TRACK, duration=300)
    report(client, LAPTOP, claim=True, queue=QUEUE, track=track, at=30)
    saved.clear()
    for step in range(1, 7):  # минута игры
        clock[0] += 10
        report(client, LAPTOP, track=track, at=30 + 10 * step)
        now = client.get("/api/now").json()["now"]
        assert now["playing"] is True and now["at"] == 30 + 10 * step
    assert len(saved) == 2

    def writes(**kw):
        saved.clear()
        clock[0] += 1
        report(client, LAPTOP, **{"track": track, "at": 91, **kw})
        return len(saved)

    assert writes() == 0
    assert writes(at=200) == 1  # перемотал
    assert client.get("/api/now").json()["now"]["at"] == 200
    assert writes(at=201, track=dict(track, path="B/Singles/b.m4a")) == 1  # другой трек
    assert writes(at=202, track=dict(track, path="B/Singles/b.m4a"), playing=False) == 1
    assert client.get("/api/now").json()["now"]["playing"] is False
    # Пауза — всегда: по ней «продолжить» встаёт ровно туда, где остановились.
    assert writes(at=203, track=dict(track, path="B/Singles/b.m4a"), playing=False) == 1


def test_repeated_reports_do_not_fill_the_journal(client, monkeypatch):
    from adder import journal

    seen = []
    monkeypatch.setattr(journal, "record", lambda src, action, **kw: seen.append(action))
    report(client, LAPTOP, claim=True, queue=QUEUE)
    assert client.put("/api/now", json={"device": "x"}).status_code == 422
    client.get("/api/now")
    assert [a for a in seen if a.endswith("/api/now")] == ["PUT /api/now", "GET /api/now"]
