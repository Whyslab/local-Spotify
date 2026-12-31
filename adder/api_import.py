"""Маршруты «Добавить»: ссылки, файлы, замена, поиск, альбомы, артист целиком,
плейлисты Spotify — и очередь задач."""

import logging
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import (
    config,
    db,
    discography,
    enrich,
    ingest,
    library,
    outside,
    playlist_import,
    repair,
    runtime,
    similar,
    sources,
)
from .api_common import _one_line, verify_token

logger = logging.getLogger("adder.app")

router = APIRouter()


class AddRequest(BaseModel):
    links: list[str]


def _tracks_by_source() -> dict[str, dict]:
    """Ссылка → трек фонотеки, скачанный по ней."""
    return {row["source"]: row for row in library.library_index() if row.get("source")}


def _why_not(link: str, task: dict | None, owned: dict[str, dict]) -> dict | None:
    """Почему эту ссылку не качать; None — качать.

    «active» — уже в работе, «have» — трек уже в фонотеке (``track`` — его
    строка, как в /api/library; нет строки — файл есть, а индекс его не видит).
    """
    if link in runtime.PROCESSING_URLS:
        return {"why": "active"}
    row = owned.get(link)
    if row is None:
        if task is None or task["status"] == "error":
            return None
        if task["status"] != "done":
            return {"why": "active"}
        path = _task_track(task)
        if path is None:
            return None
        row = library.row_for(path)
    return {"why": "have", "track": library.public_row(row) if row else None}


@router.post("/api/add")
def add(req: AddRequest, authenticated: bool = Depends(verify_token)):
    """Add YouTube links to queue (Problem #19: API auth).

    ``skipped`` — что не поставлено и почему (_why_not). Раньше такие ссылки
    пропускались молча, и страница показывала «В очереди» тому, чего там нет.
    """
    # Problem #9: Check request limits
    if len(req.links) > config.MAX_LINKS_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=f"Too many links. Maximum {config.MAX_LINKS_PER_REQUEST} per request.",
        )

    # Problem #9: Check queue size limit
    current_queue_size = runtime.TASK_QUEUE.qsize()
    if current_queue_size + len(req.links) > config.MAX_QUEUE_SIZE:
        raise HTTPException(
            status_code=429,
            detail=f"Queue full. Current: {current_queue_size}, Max: {config.MAX_QUEUE_SIZE}",
        )

    # Сначала проверяются все ссылки, потом ставятся в очередь: кривая ссылка
    # в середине списка давала 400, а те, что до неё, уже стояли в очереди.
    links = []
    for link in req.links:
        link = link.strip()
        if not link:
            continue

        # Problem #10: Validate URL
        is_valid, error_msg = ingest.validate_url(link)
        if not is_valid:
            # Из нескольких строк — сказать, какая не годится.
            many = len([line for line in req.links if line.strip()]) > 1
            raise HTTPException(
                status_code=400, detail=f"Строка «{link[:80]}»: {error_msg}" if many else error_msg
            )

        # Normalize all supported YouTube URL forms to one canonical URL
        # before duplicate checks and database insertion.
        try:
            links.append(ingest.canonicalize_youtube_url(link))
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid YouTube URL: {exc}",
            ) from exc

    ids = []
    skipped = []
    owned = _tracks_by_source() if links else {}
    for link in dict.fromkeys(links):
        # Problem #7: Check for duplicate URLs already in queue/processing
        with runtime.FILE_LOCK:
            # and in the database. Failed tasks can be explicitly retried by
            # re-submitting the URL.
            existing = db.db_query(
                "SELECT * FROM tasks WHERE url = ?",
                (link,),
            )
            reason = _why_not(link, existing[0] if existing else None, owned)
            if reason is not None:
                skipped.append({"url": link, **reason})
                continue

            if existing:
                task = existing[0]
                # Reuse the existing failed task instead of inserting a
                # second row, which would violate the UNIQUE(url) index.
                tid = task["id"]
                _reset_task(tid)
            else:
                cur = db.db_exec(
                    "INSERT INTO tasks(url, status) VALUES(?, 'queued')",
                    (link,),
                )
                tid = cur.lastrowid

            runtime.TASK_QUEUE.put((tid, link))
            runtime.PROCESSING_URLS.add(link)
            ids.append(tid)

    return {"added": ids, "skipped": skipped}


# Упавшее две недели назад забыто: видео, которого больше нет, висело бы вечно, а
# повтор вернул бы песни, от которых давно отказались.
FORGOTTEN = "(status = 'error' AND updated_at < datetime('now', 'localtime', '-14 days'))"


@router.get("/api/tasks")
def tasks(authenticated: bool = Depends(verify_token)):
    # Незаконченное и готовое — порознь, и свежее — по времени, а не по номеру:
    # у задачи, поставленной заново, номер прежний, и за полусотней новых её не
    # было видно; а большой импорт вытеснял «Недавно добавлены» целиком.
    rows = db.db_query(
        f"SELECT * FROM tasks WHERE status != 'done' AND NOT {FORGOTTEN} ORDER BY CASE status"
        " WHEN 'downloading' THEN 0 WHEN 'tagging' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,"
        " updated_at DESC, id DESC LIMIT 50"
    ) + db.db_query(
        "SELECT * FROM tasks WHERE status = 'done' ORDER BY updated_at DESC, id DESC LIMIT 50"
    )
    for row in rows:
        row["gone"] = row["status"] == "done" and _can_requeue(row)
        # Кнопка «Повторить упавшие» — только когда ей есть что повторять.
        row["retry"] = row["status"] == "error" and not row["replace_of"] and _has_source(row)
    # «Заменён» — по исчезнувшим, одной пачкой запросов: по запросу-другому на
    # каждую из 50 строк, да ещё каждый со своим соединением, — на каждый опрос.
    moved = library.replaced_by_many([row["result_path"] for row in rows if row["gone"]])
    for row in rows:
        row["replaced"] = row["gone"] and moved.get(row["result_path"]) is not None
    return rows


@router.get("/api/tasks/{tid}")
def one_task(tid: int, authenticated: bool = Depends(verify_token)):
    """Одна задача — плееру, который ждёт свою замену: в общем списке только 50
    незаконченных и 50 готовых, и при большом импорте она из него выпадала."""
    rows = db.db_query("SELECT * FROM tasks WHERE id = ?", (tid,))
    if not rows:
        raise HTTPException(status_code=404, detail="Task not found")
    return _describe_task(rows[0])


def _describe_task(row: dict) -> dict:
    # Готовая задача, чей трек потом удалили: «готово» в «Недавно
    # добавлены» выглядело так, будто трек ещё в фонотеке.
    row["gone"] = row["status"] == "done" and _can_requeue(row)
    row["replaced"] = row["gone"] and library.replaced_by(row["result_path"]) is not None
    return row


# A rate-limited task is tried again by itself this long after it failed, at
# most this many times; past that the pause is not what it is missing.
AUTO_REQUEUE_AFTER_MINUTES = 60
AUTO_REQUEUE_LIMIT = 3
AUTO_REQUEUE_CHECK_SECONDS = 600


def _has_source(task: dict) -> bool:
    """Есть ли откуда взять снова: файл с диска после неудачи уже убран."""
    return not task["url"].startswith("file:") or ingest.stashed_upload(task["url"]) is not None


def requeue_failed(auto: bool = False) -> list[int]:
    """Queue failed tasks again. Returns the ids that were queued.

    By hand (auto=False): every failed task that can be retried. Automatically:
    only rate-limited ones and those YouTube took for a robot (28.12.2026: one
    track of an album; it passes by itself), an hour after they failed, at most
    three times.

    Neither brings back what the list no longer shows (FORGOTTEN).

    Two kinds are left out on purpose. A failed upload can be retried only while
    its file is still in the import folder. A failed replacement is not retried
    here: _queue_source would reset it into a plain add, and the "replace that
    track" half of the request would be silently lost.
    """
    sql = (
        "SELECT id, url, auto_requeues FROM tasks"
        f" WHERE status = 'error' AND replace_of IS NULL AND NOT {FORGOTTEN}"
    )
    params: tuple = ()
    if auto:
        sql += (
            " AND (error_type = 'rate_limited' OR error LIKE '%not a bot%')"
            " AND COALESCE(auto_requeues, 0) < ?"
            " AND updated_at <= datetime('now', 'localtime', ?)"
        )
        params = (AUTO_REQUEUE_LIMIT, f"-{AUTO_REQUEUE_AFTER_MINUTES} minutes")
    queued = []
    for row in db.db_query(sql + " ORDER BY id", params):
        url = row["url"]
        if not _has_source(row):
            continue
        tid = _queue_source(url, retry=True)
        if tid is None:
            continue
        count = (row["auto_requeues"] or 0) + 1 if auto else 0
        db.task_update(tid, auto_requeues=count)
        queued.append(tid)
    if queued:
        logger.info(
            "Requeued %d failed task(s)%s",
            len(queued),
            " after a rate limit" if auto else "",
            extra={"task_id": "system"},
        )
    return queued


@router.post("/api/tasks/retry-failed")
def retry_failed(authenticated: bool = Depends(verify_token)):
    """Queue every failed task again, as re-submitting each link would."""
    return {"requeued": requeue_failed()}


# ---------------------------------------------------------------------------
# Getting music in
# ---------------------------------------------------------------------------


# Трек во flac — десятки мегабайт; двести — с запасом. Больше — почти
# наверняка не трек, а держать его целиком в памяти 8-гигабайтного ноутбука
# незачем.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024


def _task_track(task: dict) -> str | None:
    """Трек готовой задачи, если он ещё в фонотеке.

    Задачи до 18.09.2026 пути не помнят (209 в живой базе): трек — по ссылке в
    самом файле или по названию. Иначе удалённый с тех пор вечно «уже есть».
    """
    if task["result_path"]:
        return task["result_path"] if (config.LIBRARY / task["result_path"]).exists() else None
    title, artists = task["title"] or "", enrich.split_artists(task["artist"] or "")
    found = library.find_by_source(task["url"]) or ingest.find_similar_library_track(
        artists, title, None
    )
    if found or not title:
        return found
    # У старых задач название с хвостом: «SICKO MODE (Audio)».
    return ingest.find_similar_library_track(
        artists, ingest.clean_title(title, for_filename=False), None
    )


def _can_requeue(task: dict) -> bool:
    """Можно ли поставить задачу с той же ссылкой заново.

    Упавшую — да. Готовую — только если её трека больше нет в фонотеке:
    удалённый трек иначе нельзя было добавить снова той же ссылкой, ответ
    молча говорил «уже есть».
    """
    if task["status"] == "error":
        return True
    return task["status"] == "done" and _task_track(task) is None


def _reset_task(tid: int, keep_album: bool = False) -> None:
    # replace_of и result_path — тоже: старая неудавшаяся «замена A» иначе
    # оживала при обычном добавлении той же ссылки и уносила A в корзину.
    # Альбом — только при новой отправке: повтор трека альбома, упавшего на
    # лимите YouTube, должен лечь в тот же альбом, а не в «Singles».
    fields: dict[str, Any] = {} if keep_album else {"album_hint": None}
    db.task_update(
        tid,
        status="queued",
        artist=None,
        title=None,
        error=None,
        error_type=None,
        warning=None,
        similar_to=None,
        retry_count=0,
        replace_of=None,
        replace_outcome=None,
        result_path=None,
        **fields,
    )


def _queue_source(
    source_key: str,
    replace_of: str | None = None,
    album_hint: str | None = None,
    retry: bool = False,
) -> int | None:
    """Put one source key in the queue, or skip it if it is already there.

    Same rules as a pasted link: an active or finished task is left alone, a
    failed one is reset and tried again. ``retry`` is a requeue of the same
    task rather than a new submission, so it keeps its album.
    """
    with runtime.FILE_LOCK:
        if source_key in runtime.PROCESSING_URLS:
            return None
        existing = db.db_query("SELECT * FROM tasks WHERE url = ?", (source_key,))
        if existing:
            task = existing[0]
            # Замена просит именно эту запись, и в фонотеке её уже нет (это
            # проверил _already_have): по прежнему пути лежит другая. Без этого
            # «вернуть как было» по старой ссылке отвечало «уже качается» вечно.
            if not (_can_requeue(task) or (replace_of is not None and task["status"] == "done")):
                return None
            tid = task["id"]
            _reset_task(tid, keep_album=retry)
        else:
            cur = db.db_exec("INSERT INTO tasks(url, status) VALUES(?, 'queued')", (source_key,))
            tid = cur.lastrowid
        # До постановки в очередь: иначе работник мог взять задачу раньше, чем
        # у неё появится пометка «это замена» или альбом.
        if replace_of is not None:
            db.task_update(tid, replace_of=replace_of)
        if album_hint is not None:
            db.task_update(tid, album_hint=album_hint)
        runtime.TASK_QUEUE.put((tid, source_key))
        runtime.PROCESSING_URLS.add(source_key)
        return tid


def _stash_and_queue(data: bytes, filename: str, replace_of: str | None = None) -> int | None:
    # В потоке, а не в цикле событий: запись и sha256 двухсот мегабайт и
    # ожидание FILE_LOCK останавливали бы на это время всё остальное —
    # и воспроизведение тоже.
    source_key, _ = ingest.stash_upload(data, filename)
    return _queue_source(source_key, replace_of=replace_of)


@router.post("/api/import")
async def import_files(
    files: list[UploadFile] = File(...),
    authenticated: bool = Depends(verify_token),
):
    """Take audio files from the machine and put them through the same pipeline.

    Nothing is re-encoded: a file keeps the container it arrived in. Turning an
    mp3 into an m4a to make the folder uniform would cost a generation of
    quality for tidiness, and every player in use plays all of these as they are.
    """
    if len(files) > config.MAX_LINKS_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=f"Too many files. Maximum {config.MAX_LINKS_PER_REQUEST} per request.",
        )

    if runtime.TASK_QUEUE.qsize() + len(files) > config.MAX_QUEUE_SIZE:
        raise HTTPException(status_code=429, detail="Queue full")

    accepted, skipped = [], []
    for upload in files:
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in library.AUDIO_SUFFIXES:
            skipped.append(
                {
                    "file": upload.filename,
                    "reason": f"unsupported format {suffix or '(none)'}",
                }
            )
            continue
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            skipped.append({"file": upload.filename, "reason": "file is larger than 200 MB"})
            continue
        if not data:
            skipped.append({"file": upload.filename, "reason": "empty file"})
            continue
        tid = await run_in_threadpool(_stash_and_queue, data, upload.filename or "track" + suffix)
        if tid is None:
            skipped.append({"file": upload.filename, "reason": "already in the library or queued"})
        else:
            accepted.append({"file": upload.filename, "task": tid})

    return {"accepted": accepted, "skipped": skipped}


class ReplaceRequest(BaseModel):
    """Какой трек меняем и на что. Ссылка — для замены с YouTube.

    ``choice`` — что выбрал человек после предпросмотра (/api/replace/preview):
    «link» — его ссылка как есть (студийной не подменять), с главой
    ``start``–``end`` альбомного ролика, если она выбрана; «studio» — найденная
    студийная ``studio_url``. Без ``choice`` (старая страница) — как раньше.
    """

    path: str
    url: str
    choice: Literal["link", "studio"] | None = None
    start: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    end: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    title: str = Field(default="", max_length=300)
    studio_url: str = Field(default="", max_length=2048)


# Глава длиннее не бывает: это уже не трек, а кусок сборника.
CHAPTER_MAX_SECONDS = 3 * 3600
# Длиннее — переспросить (одним треком такое обычно не бывает).
REPLACE_LONG_SECONDS = 600


def _canonical_link(url: str) -> str:
    is_valid, error_msg = ingest.validate_url(url)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)
    try:
        return ingest.canonicalize_youtube_url(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid YouTube URL: {exc}") from exc


def _video_kind(meta: dict, found_chapters: list[dict]) -> str:
    """album, studio, clip или upload — что за ролик по ссылке."""
    from . import studio

    if len(found_chapters) >= 3 and (meta.get("duration") or 0) > REPLACE_LONG_SECONDS:
        return "album"
    described = None
    with suppress(Exception):
        described = studio.describe(meta.get("id") or "")
    video_type = described["type"] if described else None
    if video_type == studio.STUDIO:
        return "studio"
    if video_type == studio.OFFICIAL_VIDEO or studio.looks_like_clip(meta.get("title") or ""):
        return "clip"
    return "upload"


@router.get("/api/replace/preview")
def replace_preview(path: str, url: str, authenticated: bool = Depends(verify_token)):
    """Что будет скачано по ссылке — до замены (разбор 19.11.2026).

    18.11 замена Cristoforo Colombo ссылкой на ролик с целым альбомом
    (31 минута) и отметкой времени «прошла», но человек не видел, что именно
    качается: служба выбросила отметку и молча взяла студийную. Теперь видно
    название, длину и тип ролика, главу по отметке времени (или по названию
    трека) и студийную запись — как вариант, а не молчаливую подмену.
    """
    from . import studio

    replace_of = library.library_relative(path)
    link = _canonical_link(url)
    at = ingest.link_time(url)
    try:
        meta = ingest.yt_meta(link)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail=f"YouTube не ответил: {_one_line(str(exc))[:200]}"
        ) from exc
    row = library.row_for(replace_of) or {}
    found = ingest.chapters(meta)
    chapter = ingest.pick_chapter(found, at, row.get("title") or "") if found else None
    kind = _video_kind(meta, found)
    _, _, full_artist, meta_title = ingest.split_artist_title(meta)
    seconds = (chapter["end"] - chapter["start"]) if chapter else (meta.get("duration") or 0)

    song = None
    with suppress(Exception):
        if chapter or kind == "album":
            title = chapter["title"] if chapter else (row.get("title") or meta_title)
            artist = full_artist or row.get("artist") or ""
            song = studio.find(artist, title, seconds if chapter else None, tolerance=15)
        elif kind in ("clip", "studio"):
            choice = studio.for_link(
                meta.get("id") or "", meta.get("title") or "", full_artist, meta_title,
                meta.get("duration"),
            )  # fmt: skip
            song = choice.song if choice else None
    alternative = (
        {
            "url": song.url,
            "title": song.title,
            "artist": song.artist,
            "duration": song.duration,
            "explicit": song.explicit,
        }
        if song is not None and song.video_id != meta.get("id")
        else None
    )
    return {
        "link": link,
        "track": {
            "title": row.get("title") or "",
            "artist": row.get("artist") or "",
            "duration": row.get("duration"),
        },
        "video": {
            "id": meta.get("id"),
            "title": meta.get("title") or "",
            "channel": meta.get("channel") or meta.get("uploader") or "",
            "duration": meta.get("duration"),
            "kind": kind,
            "chapters": len(found),
        },
        "at": at,
        "chapter": chapter,
        "seconds": seconds,
        "long": bool(seconds and seconds > REPLACE_LONG_SECONDS),
        "studio": alternative,
    }


@router.post("/api/replace")
def replace_track(req: ReplaceRequest, authenticated: bool = Depends(verify_token)):
    """Заменить трек фонотеки другой его версией с YouTube.

    Бывает, что скачалась не та запись: концертник вместо студийной, дорожка
    из клипа вместо трека. Меняем не байты файла, а то, на что смотрят
    подборки: новая версия проходит обычный конвейер со своими тегами, а когда
    доедет — встаёт на место старой, сохраняя её место в списке. Старая уезжает
    в корзину.

    Всё это происходит после загрузки, в рабочем потоке: страницу можно закрыть.
    """
    # Путь проверяется сразу: замену несуществующего трека лучше отвергнуть
    # здесь, чем узнать об этом через минуту в журнале. И запоминается в том
    # виде, в каком он стоит в подборках, а не как прислан.
    replace_of = library.library_relative(req.path)
    link = _canonical_link(req.url)
    key = link
    if req.choice == "studio":
        link = _canonical_link(req.studio_url)
        key = ingest.task_link(link, keep=True)
    elif req.choice == "link":
        if (req.start is None) != (req.end is None):
            raise HTTPException(status_code=400, detail="Глава: нужны и начало, и конец")
        if (
            req.start is not None
            and req.end is not None
            and (not 0 <= req.start < req.end or req.end - req.start > CHAPTER_MAX_SECONDS)
        ):
            raise HTTPException(status_code=400, detail="Глава: неверные начало и конец")
        key = ingest.task_link(link, start=req.start, end=req.end, title=req.title, keep=True)

    # Трек по этой ссылке уже есть — он и встаёт на место старого, качать
    # нечего. Раньше здесь был отказ 409, и замена «не работала» (05.11.2026:
    # акустическую «КАК ДЕЛИШКИ» меняли ссылкой на обычную, а та уже была).
    existing = _already_have(ingest.task_source(key))
    if existing is not None:
        if existing == replace_of:
            raise HTTPException(status_code=409, detail="По этой ссылке и скачан этот трек")
        if not ingest.swap_into(replace_of, existing):
            raise HTTPException(
                status_code=409,
                detail="Старый трек оставлен: не все подборки удалось переписать",
            )
        repair.after_replacement(replace_of, existing)
        return {"task": None, "replaced_with": existing}

    tid = _queue_source(key, replace_of=replace_of)
    if tid is None:
        raise HTTPException(status_code=409, detail="Эта ссылка уже качается — подожди")
    return {"task": tid}


def _already_have(link: str) -> str | None:
    """Путь трека фонотеки, скачанного по ``link``, если он на месте.

    Сначала по ссылке в тегах файла. Путь из задачи — только если в тегах
    того файла нет другой ссылки: замена с тем же именем кладёт под старый
    путь другую запись, и строка задачи об этом не знает.
    """
    found = library.find_by_source(link)
    if found:
        return found
    rows = db.db_query("SELECT status, result_path FROM tasks WHERE url = ?", (link,))
    done = rows[0] if rows and rows[0]["status"] == "done" else None
    path = done.get("result_path") if done else None
    if not path or not (config.LIBRARY / path).is_file():
        return None
    row = library.row_for(path)
    source = row.get("source") if row else None
    return path if not source or source == link else None


@router.post("/api/replace-file")
async def replace_track_with_file(
    path: str,
    file: UploadFile = File(...),
    authenticated: bool = Depends(verify_token),
):
    """То же самое, но правильная версия приходит файлом с диска."""
    replace_of = library.library_relative(path)

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in library.AUDIO_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"Формат {suffix or '(нет)'} не поддерживается")

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Файл больше 200 МБ")
    if not data:
        raise HTTPException(status_code=400, detail="Пустой файл")

    tid = await run_in_threadpool(
        _stash_and_queue, data, file.filename or "track" + suffix, replace_of
    )
    if tid is None:
        raise HTTPException(status_code=409, detail="Этот файл уже в очереди или уже в фонотеке")
    return {"task": tid}


@router.get("/api/search")
def search(q: str, limit: int = 8, authenticated: bool = Depends(verify_token)):
    """Look for a track on YouTube without downloading anything.

    The results are shown so a person can choose between them. Two uploads of
    the same song differ in length and in channel, and picking automatically is
    what filled the library with live versions the last time it was tried.

    ``have`` (строка фонотеки) и ``active`` — у того, что качать незачем.
    """
    try:
        results = sources.search_youtube(q, limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300]) from exc
    return {"results": _mark_known(results)}


def _mark_known(results: list[dict]) -> list[dict]:
    owned = _tracks_by_source()
    marks = ",".join("?" * len(results))
    tasks = {
        row["url"]: row
        for row in db.db_query(
            f"SELECT * FROM tasks WHERE url IN ({marks})",
            tuple(row["url"] for row in results),
        )
    }
    marked = []
    for result in results:
        reason = _why_not(result["url"], tasks.get(result["url"]), owned)
        if reason is None:
            marked.append(result)
        elif reason["why"] == "active":
            marked.append({**result, "active": True})
        else:
            marked.append({**result, "have": reason["track"] or {}})
    return marked


class PlaylistImportRequest(BaseModel):
    url: str


@router.get("/api/albums/search")
def album_search(q: str, authenticated: bool = Depends(verify_token)):
    """Albums on Deezer matching free text, to pick one before downloading it."""
    return sources.search_albums(q)


class AlbumImportRequest(BaseModel):
    id: str


@router.post("/api/import-album")
def import_album(req: AlbumImportRequest, authenticated: bool = Depends(verify_token)):
    """Queue every track of one Deezer album, each found on YouTube by the strict match.

    In the background, like a playlist: a search per track is a minute or more."""
    if not req.id.isdigit():
        raise HTTPException(status_code=400, detail="Album id must be a Deezer number")
    return _start_playlist_import("deezer-album", req.id)


# ---------------------------------------------------------------------------
# Артист целиком (adder/discography.py)
# ---------------------------------------------------------------------------


def _queue_artist_track(item: dict) -> str:
    """Найти один трек артиста на YouTube и поставить в загрузку.

    Выбор ролика — тот же, что у умного перемешивания (outside.find_video):
    студийная запись YouTube Music, иначе поиск; длительность из Deezer,
    имена и латиницей, концертники и клипы мимо.
    Сбой поиска — TryLater: это «не дозвались», а не «такой записи нет»;
    после 429 тормозим все вызовы yt-dlp, как очередь загрузок.
    """
    try:
        match = outside.find_video(item["artist"], item["title"], item.get("duration"))
    except runtime.ShutdownRequested:
        raise
    except Exception as exc:
        if ingest.classify_exception(exc) == "rate_limited":
            runtime.pause_youtube(config.RATE_LIMIT_BACKOFF)
        raise discography.TryLater(str(exc)) from exc
    if match is None:
        return "missed"
    url = ingest.canonicalize_youtube_url(f"https://www.youtube.com/watch?v={match['id']}")
    tid = _queue_source(url, album_hint=item.get("album") or None)
    return "queued" if tid is not None else "had"


def _deezer_call(run):
    try:
        return run()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (similar._Unreachable, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=f"Deezer не ответил: {exc}"[:300]) from exc


@router.get("/api/artists/search")
def artists_search(q: str, authenticated: bool = Depends(verify_token)):
    """Артисты Deezer по имени — выбрать нужного, а не тёзку."""
    return _deezer_call(lambda: discography.search_artists(q))


@router.get("/api/artists/find")
def artists_find(name: str, authenticated: bool = Depends(verify_token)):
    """Артист фонотеки в Deezer — для «Скачать недостающее» на его странице."""
    return {"artist": _deezer_call(lambda: discography.find_artist(name))}


@router.get("/api/artists/{artist_id}/discography")
def artist_discography(artist_id: str, authenticated: bool = Depends(verify_token)):
    """Альбомы, EP и синглы с треками; что уже есть — помечено."""
    if not (artist_id.isascii() and artist_id.isdigit()):
        raise HTTPException(status_code=400, detail="Artist id must be a Deezer number")
    return _deezer_call(lambda: discography.discography(artist_id, library.library_index()))


class ArtistTrack(BaseModel):
    artist: str = Field(max_length=300)
    title: str = Field(max_length=300)
    # NaN выключал бы сверку длительности, и в фонотеку шёл бы любой клип.
    duration: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    # Номер альбома Deezer — он уходит в адрес запроса к Deezer.
    album: str = Field(default="", max_length=20, pattern=r"^\d*$")


class ArtistImportRequest(BaseModel):
    tracks: list[ArtistTrack] = Field(max_length=2000)


@router.post("/api/artists/import")
def artists_import(req: ArtistImportRequest, authenticated: bool = Depends(verify_token)):
    """Выбранные треки — в ожидание; дальше их по одному ищет фоновый поток."""
    added = discography.add([t.model_dump() for t in req.tracks])
    return {"added": added, **discography.status()}


@router.get("/api/artists/import")
def artists_import_status(authenticated: bool = Depends(verify_token)):
    return discography.status()


@router.delete("/api/artists/import")
def artists_import_clear(waiting: bool = False, authenticated: bool = Depends(verify_token)):
    """Убрать итоги прошлых загрузок; `waiting=true` — и не искать оставшееся."""
    if waiting:
        discography.cancel_waiting()
    else:
        discography.clear_finished()
    return discography.status()


@router.post("/api/import-playlist")
def import_playlist(req: PlaylistImportRequest, authenticated: bool = Depends(verify_token)):
    """Queue a whole playlist from one link, YouTube or Spotify.

    YouTube is direct: the links are already the thing to download. Spotify is
    not -- it names tracks, and each one has to be found on YouTube first.
    A track is only accepted when the artist, the title and the length all
    agree; anything else is reported rather than guessed at, because guessing
    is what produced a shelf of live takes and other people's covers.
    """
    url = (req.url or "").strip()

    # Всё — в фоне: ответ сразу, ход и итог — GET ниже. Что в
    # очередь не влезло, считается в задании (playlist_import), не теряется.
    if sources.spotify_playlist_id(url):
        return _start_playlist_import("spotify", url)

    album_id = sources.deezer_album_id(url)
    if album_id:
        return _start_playlist_import("deezer-album", album_id)

    is_valid, error_msg = ingest.validate_url(url)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)
    return _start_playlist_import("youtube", url)


def _start_playlist_import(source: str, url: str) -> JSONResponse:
    try:
        job = playlist_import.start(source, url, _queue_source)
    except playlist_import.TooManyJobs as exc:
        raise HTTPException(
            status_code=429, detail="Уже идут три импорта плейлистов — дождись их конца"
        ) from exc
    return JSONResponse(status_code=202, content=job)


@router.get("/api/import-playlist/{job_id}")
def import_playlist_status(job_id: str, authenticated: bool = Depends(verify_token)):
    """Ход импорта плейлиста. 404 — задания нет: служба перезапускалась."""
    job = playlist_import.get(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Импорт не найден: служба перезапускалась, и он прерван. "
            "Что успело встать в очередь — осталось в ней.",
        )
    return job
