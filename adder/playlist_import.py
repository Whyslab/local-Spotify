"""Импорт плейлиста YouTube или Spotify и альбома Deezer — в фоне, а не в запросе.

Spotify на сотню треков — это сотня поисков на YouTube (секунды каждый), и
запрос жил минуты: клиент или `tailscale serve` могли оборвать соединение,
а работа шла дальше и итог пропадал. YouTube-плейлист на тысячи видео ставился
в очередь целиком, мимо потолка MAX_QUEUE_SIZE. Теперь запрос только заводит
задание и сразу отвечает его номером; страница спрашивает ход работы.

Задания живут в памяти. Перезапуск службы их стирает вместе с потоками, поэтому
«вечного» состояния «импортируется» не бывает: страница, спросив про неизвестный
номер, получает 404 и говорит, что импорт прерван. Что успело встать в очередь —
лежит в таблице задач и восстанавливается обычным путём.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable

from . import config, ingest, runtime, sources

logger = logging.getLogger(__name__)

# Одновременно идущих заданий не больше: каждое ходит в YouTube, а лимит
# (429) общий. Больше — отказ 429, а не очередь за очередью.
MAX_RUNNING = 3
# Законченные задания помним столько, чтобы страница успела прочитать итог.
KEEP_FINISHED = 20

_LOCK = threading.Lock()
_JOBS: dict[str, dict] = {}

QueueSource = Callable[..., "int | None"]


class TooManyJobs(Exception):
    """Уже идёт MAX_RUNNING импортов."""


def _snapshot(job: dict) -> dict:
    # Копия: поток продолжает менять задание, пока ответ уходит клиенту.
    return {**job, "unmatched": list(job["unmatched"])}


def _room() -> int:
    """Сколько задач ещё влезет в очередь до потолка (как проверка в /api/add)."""
    return config.MAX_QUEUE_SIZE - runtime.TASK_QUEUE.qsize()


def start(source: str, url: str, queue_source: QueueSource) -> dict:
    """Завести задание и запустить поток. Тот же адрес уже в работе — вернуть его."""
    with _LOCK:
        for job in _JOBS.values():
            if job["state"] == "running" and job["url"] == url:
                return _snapshot(job)
        if sum(1 for job in _JOBS.values() if job["state"] == "running") >= MAX_RUNNING:
            raise TooManyJobs
        job = {
            "job": uuid.uuid4().hex[:12],
            "source": source,
            "url": url,
            "state": "running",
            # reading → matching (Spotify и Deezer) → queuing → итог в state.
            "stage": "reading",
            "album": None,
            "read": 0,
            "done": 0,
            "queued": 0,
            "already": 0,
            "unmatched": [],
            # Не влезло в очередь (потолок MAX_QUEUE_SIZE): не потеряно молча.
            "not_fit": 0,
            "truncated": False,
            "note": "",
            "error": "",
            "started": time.time(),
        }
        _JOBS[job["job"]] = job
        # Только законченные: идущее задание забывать нельзя.
        finished = [j for j in _JOBS.values() if j["state"] != "running"]
        for old in sorted(finished, key=lambda j: j["started"])[:-KEEP_FINISHED]:
            del _JOBS[old["job"]]
        snapshot = _snapshot(job)
    threading.Thread(
        target=_run, args=(job, queue_source), name=f"playlist-import-{job['job']}", daemon=True
    ).start()
    return snapshot


def get(job_id: str) -> dict | None:
    with _LOCK:
        job = _JOBS.get(job_id)
        return _snapshot(job) if job else None


def _update(job: dict, **fields) -> None:
    with _LOCK:
        job.update(fields)


def _bump(job: dict, **counts: int) -> None:
    with _LOCK:
        for key, step in counts.items():
            job[key] += step


def _run(job: dict, queue_source: QueueSource) -> None:
    try:
        if job["source"] == "spotify":
            _run_spotify(job, queue_source)
        elif job["source"] == "deezer-album":
            _run_album(job, queue_source)
        else:
            _run_youtube(job, queue_source)
        _update(job, state="done", stage="done")
    except Exception as exc:  # noqa: BLE001 — задание не должно остаться «идущим»
        logger.warning("Импорт плейлиста %s не вышел: %s", job["url"], exc)
        _update(job, state="error", stage="done", error=str(exc)[:300] or type(exc).__name__)


def _queue_one(job: dict, queue_source: QueueSource, url: str, **kwargs) -> None:
    tid = queue_source(ingest.canonicalize_youtube_url(url), **kwargs)
    # None — такая задача уже в очереди или готова: не новая и не ошибка.
    _bump(job, queued=int(tid is not None), already=int(tid is None))


def _run_youtube(job: dict, queue_source: QueueSource) -> None:
    # Дальше потолка очереди читать нет смысла: --playlist-end не даёт yt-dlp
    # разбирать «Микс» на тысячи видео.
    ceiling = config.MAX_QUEUE_SIZE
    urls = sources.youtube_playlist(job["url"], limit=ceiling)
    cut = len(urls) >= ceiling
    _update(
        job,
        read=len(urls),
        stage="queuing",
        truncated=cut,
        note=f"Плейлист длиннее потолка очереди: взяты первые {ceiling}." if cut else "",
    )
    for i, video_url in enumerate(urls):
        if runtime.shutdown_event.is_set():
            raise RuntimeError("Служба останавливается")
        if _room() <= 0:
            _update(job, not_fit=len(urls) - i)
            break
        _queue_one(job, queue_source, video_url)
        _bump(job, done=1)
    if job["not_fit"]:
        _update(job, note=" ".join(x for x in (job["note"], _full_note(job)) if x))


def _run_spotify(job: dict, queue_source: QueueSource) -> None:
    candidates, truncated = sources.spotify_playlist(job["url"])
    note = (
        f"Spotify отдаёт не больше {sources.SPOTIFY_EMBED_LIMIT} треков по ссылке "
        "и не сообщает, сколько их всего. Полный список — импортом из CSV."
        if truncated
        else ""
    )
    _update(job, truncated=truncated, note=note)
    _match_and_queue(job, queue_source, candidates)


def _run_album(job: dict, queue_source: QueueSource) -> None:
    about, candidates = sources.deezer_album(job["url"])
    _update(job, album=about)
    _match_and_queue(job, queue_source, candidates, album_hint=about["id"])


def _match_and_queue(job: dict, queue_source: QueueSource, candidates: list, **kwargs) -> None:
    """Названия → ролики YouTube → очередь, пока в ней есть место."""
    _update(job, read=len(candidates), stage="matching")
    for i, candidate in enumerate(candidates):
        if runtime.shutdown_event.is_set():
            raise RuntimeError("Служба останавливается")
        # Очередь уже полна — остальные не ищем: поиск тратит секунды на то,
        # что всё равно некуда поставить.
        if _room() <= 0:
            _update(job, not_fit=len(candidates) - i)
            break
        match = sources.best_youtube_match(candidate)
        if match is None:
            with _LOCK:
                job["unmatched"].append({"artist": candidate.artist, "title": candidate.title})
        else:
            _queue_one(job, queue_source, match["url"], **kwargs)
        _bump(job, done=1)
    if job["not_fit"]:
        _update(job, note=" ".join(x for x in (job["note"], _full_note(job)) if x))


def _full_note(job: dict) -> str:
    return (
        f"В очередь не поместилось {job['not_fit']}: потолок {config.MAX_QUEUE_SIZE}. "
        "Остальное — после того, как очередь разойдётся."
    )
