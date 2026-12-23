"""Маршруты фонотеки: список, теги, дубликаты, тексты, обложки, удаление,
переходы и сам звук."""

import json
import logging
from contextlib import suppress
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
)
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from . import (
    config,
    db,
    duplicates,
    ingest,
    leveling,
    library,
    library_health,
    lyrics,
    opusgain,
    outside,
    playlists,
    runtime,
    signing,
    thumbs,
    transitions,
)
from .api_common import verify_token

logger = logging.getLogger("adder.app")

router = APIRouter()


class DeleteRequest(BaseModel):
    path: str


@router.get("/api/library")
def list_library(
    q: str = "",
    limit: int = 200,
    sort: str = "new",
    authenticated: bool = Depends(verify_token),
):
    """List library tracks, optionally filtered by a substring of artist/title/album.

    ``sort=new`` ставит наверх недавно добавленное. Так список отвечает на
    вопрос, с которым его чаще всего и открывают: что приехало и куда это
    разложить. ``sort=name`` возвращает прежний порядок — по пути на диске,
    то есть по артисту.
    """
    needle = library.fold(q.strip())
    rows = library.library_index()
    if sort == "new":
        rows = sorted(rows, key=lambda r: r.get("added") or 0, reverse=True)
    out = []
    for row in rows:
        if needle and needle not in row["haystack"]:
            continue
        # albumartist нужен для группировки по альбомам: у трека с фитом
        # artist — это "A • B", а альбом всё равно принадлежит одному.
        out.append(
            {
                k: row[k]
                for k in (
                    "path",
                    "artist",
                    "albumartist",
                    "title",
                    "album",
                    "track",
                    "duration",
                    "added",
                    "source",
                    "size",
                    "stamp",
                )
            }
        )
        if len(out) >= limit:
            break
    return out


@router.get("/api/track")
def track_details(path: str, authenticated: bool = Depends(verify_token)):
    """Everything known about one track, for the panel beside the list.

    Tags come from the library index, the three measured numbers from the
    analysis table. A track that has not been measured yet simply has none of
    them -- the panel leaves that half blank rather than showing a zero, which
    would read as "this track has no tempo" instead of "nobody has looked".
    """
    if outside.is_outside(path):
        key = outside.track_key(path)
        meta = outside.read_meta(key) if key else None
        if meta is None:
            raise HTTPException(status_code=404, detail="Track not found")
        # Трек со стороны никто не измерял: чисел нет, и панель это покажет.
        return {
            "path": path,
            "artist": meta.get("artist") or "",
            "title": meta.get("title") or "",
            "album": meta.get("album") or "",
            "duration": meta.get("duration"),
            "external": True,
            "features": None,
        }
    # library_track answers with an absolute path and, more to the point,
    # refuses anything that escapes the library. The index is keyed on the
    # relative form, so take it back from the resolved file rather than
    # trusting the string that arrived.
    absolute = library.library_track(path)
    relative = str(absolute.relative_to(config.LIBRARY.resolve()))
    row = library.row_for(relative)
    if row is None:
        raise HTTPException(status_code=404, detail="Track not found")
    measured = db.db_query(
        "SELECT tempo, energy, brightness, music_key, mode FROM audio_features WHERE path = ?",
        (relative,),
    )
    # haystack is the lowercased blob the library search matches against. It is
    # an implementation detail of that search and three times the size of
    # everything else here.
    return {
        **{key: value for key, value in row.items() if key != "haystack"},
        "features": measured[0] if measured else None,
    }


@router.get("/api/library/health")
def library_health_report(authenticated: bool = Depends(verify_token)):
    """Counts and examples of library problems, and the state of a running fix."""
    return library_health.report()


class LibraryFix(BaseModel):
    what: str


@router.post("/api/library/health/fix")
def library_health_fix(req: LibraryFix, authenticated: bool = Depends(verify_token)):
    """Start the automatic fix for one problem: "covers" or "loudness"."""
    try:
        return library_health.start_fix(req.what)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class DuplicateChoice(BaseModel):
    task: int
    keep: str


@router.get("/api/duplicates")
def list_duplicates(authenticated: bool = Depends(verify_token)):
    """Tracks stored with a "looks like one you have" warning, each beside its twin."""
    return duplicates.pairs()


@router.post("/api/duplicates/resolve")
def resolve_duplicate(req: DuplicateChoice, authenticated: bool = Depends(verify_token)):
    """Keep one copy (the other goes to the trash, playlists follow) or both."""
    try:
        return duplicates.resolve(req.task, req.keep)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        # A playlist still points at the copy to be removed: refused, both kept.
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/duplicates/library")
def library_duplicates(authenticated: bool = Depends(verify_token)):
    """Одинаковые песни, уже лежащие в фонотеке: группами, с тем, по чему выбирать."""
    return duplicates.library_groups()


class LibraryDuplicateChoice(BaseModel):
    paths: list[str] = Field(min_length=2, max_length=20)
    keep: str | None = None  # None — оставить все


@router.post("/api/duplicates/library/resolve")
def resolve_library_duplicate(
    req: LibraryDuplicateChoice, authenticated: bool = Depends(verify_token)
):
    """Оставить один экземпляр (прочие — в корзину, подборки следуют) или все."""
    try:
        if req.keep is None:
            return duplicates.keep_all(req.paths)
        return duplicates.keep_one(req.paths, req.keep)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class TrackEdit(BaseModel):
    path: str
    title: str
    artists: list[str]
    album: str = ""
    refetch_cover: bool = False


@router.patch("/api/track")
def edit_track(req: TrackEdit, authenticated: bool = Depends(verify_token)):
    """Correct title, artists and album by hand; optionally look the cover up again."""
    if outside.is_outside(req.path):
        raise HTTPException(status_code=400, detail="Only library tracks can be edited")
    if len(req.title) > 300 or len(req.album) > 300 or len(req.artists) > 20:
        raise HTTPException(status_code=400, detail="Too long")
    absolute = library.library_track(req.path)
    try:
        cover = ingest.edit_track(
            absolute, req.title, req.artists, req.album, refetch_cover=req.refetch_cover
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    relative = str(absolute.relative_to(config.LIBRARY.resolve()))
    row = library.row_for(relative) or {}
    logger.info("Edited tags of %s", relative, extra={"task_id": "system"})
    return {
        **{key: value for key, value in row.items() if key != "haystack"},
        "cover": cover,
    }


@router.get("/api/lyrics")
def track_lyrics(path: str, authenticated: bool = Depends(verify_token)):
    """Текст играющего трека, по возможности с таймингами.

    Спрашивается один раз на трек и кладётся в кэш на диск: каталог текстов
    бесплатный и чужой, дёргать его при каждом воспроизведении незачем.
    Промах тоже запоминается, но на две недели — текст может появиться позже.
    """
    if outside.is_outside(path):
        key = outside.track_key(path)
        meta = outside.read_meta(key) if key else None
        if meta is None:
            return {"found": False, "reason": "Трека нет"}
        return lyrics.for_track(path, row={**meta, "path": path})
    return lyrics.for_track(path)


def _lyrics_row(path: str) -> dict:
    """Теги трека для поиска текста: из фонотеки или из кэша треков со стороны."""
    if outside.is_outside(path):
        key = outside.track_key(path)
        meta = outside.read_meta(key) if key else None
        if meta is None:
            raise HTTPException(status_code=404, detail="Track not found")
        return {**meta, "path": path}
    library.library_track(path)  # отказ всему, что вне фонотеки
    row = library.row_for(path)
    if row is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return row


@router.get("/api/lyrics/candidates")
def lyrics_candidates(path: str, q: str = "", authenticated: bool = Depends(verify_token)):
    """Варианты текста из каталога — выбрать руками, когда сам поиск не смог.

    ``q`` — свой запрос: у трека с кривыми тегами («NYSTORY MUSIC — Markul ft
    Oxxxymiron FATA MORGANA Audio») поиск по тегам безнадёжен.
    """
    found = lyrics.candidates(_lyrics_row(path), q[:200])
    if found is None:
        raise HTTPException(status_code=502, detail="Каталог текстов не ответил")
    return {"candidates": found}


class LyricsChoiceRequest(BaseModel):
    path: str
    id: int


@router.post("/api/lyrics/choose")
def lyrics_choose(req: LyricsChoiceRequest, authenticated: bool = Depends(verify_token)):
    result = lyrics.choose(req.path, _lyrics_row(req.path), req.id)
    if result is None:
        raise HTTPException(status_code=502, detail="Каталог текстов не ответил")
    if not result.get("found"):
        raise HTTPException(status_code=404, detail="В этой записи нет текста")
    return result


class LyricsPathRequest(BaseModel):
    path: str


@router.get("/api/lyrics/search")
def lyrics_search(q: str = "", authenticated: bool = Depends(verify_token)):
    """Треки, в тексте которых есть эта фраза, — со строкой, где она нашлась."""
    return lyrics.search(q[:200])


@router.post("/api/lyrics/remove")
def lyrics_remove(req: LyricsPathRequest, authenticated: bool = Depends(verify_token)):
    """Убрать текст, который не подходит. Сам он больше не найдётся;
    «Найти текст» по-прежнему даёт выбрать другой или вставить свой."""
    return lyrics.remove(req.path, _lyrics_row(req.path))


class TransitionRequest(BaseModel):
    from_: str = Field(alias="from", max_length=1024)
    to: str = Field(max_length=1024)


@router.post("/api/transitions")
def transition(req: TransitionRequest, authenticated: bool = Depends(verify_token)):
    """Связка перехода «как диджей» от трека к следующему (см. transitions.py).

    Не ждёт сведения: ответ «pending» — плеер спросит снова через несколько
    секунд; «none» с причиной — перехода для этой пары не будет.
    """
    return transitions.request(req.from_, req.to)


@router.get("/api/transitions/{name}")
def transition_audio(name: str, authenticated: bool = Depends(verify_token)):
    """Звук связки. Плеер берёт его fetch'ем (с токеном) и расшифровывает сам."""
    key, dot, suffix = name.partition(".")
    if dot != "." or suffix != "flac":
        raise HTTPException(status_code=404, detail="No such transition")
    return FileResponse(transitions.audio_file(key), media_type="audio/flac")


class LyricsTextRequest(BaseModel):
    path: str
    text: str


@router.post("/api/lyrics/custom")
def lyrics_custom(req: LyricsTextRequest, authenticated: bool = Depends(verify_token)):
    """Свой текст. С метками [мм:сс] он будет с таймингами."""
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Пустой текст")
    if len(req.text) > lyrics.MAX_CUSTOM_TEXT:
        raise HTTPException(status_code=400, detail="Слишком длинный текст")
    try:
        return lyrics.save_custom(req.path, _lyrics_row(req.path), req.text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="В тексте нет слов") from exc


@router.get("/api/cover")
def track_cover(path: str, size: int = 0, v: str = "", authenticated: bool = Depends(verify_token)):
    """The artwork inside a track, for the panel beside the list.

    Served from the file itself: the page already has a token for this
    service, and the picture is in the file either way. Без версии кэш —
    сутки: байты меняются при перетегировании, а путь остаётся прежним. С ``v``
    (поле ``stamp`` из списка треков) ответ вечный — но только если версия
    совпала с файлом сейчас: устаревшая ссылка не должна закрепить в кэше чужую
    картинку.
    """
    absolute = _audio_file(path)
    current = thumbs.version(absolute)
    # Тёплый запрос тегов не читает: thumbs помнит, какая миниатюра у файла.
    art = thumbs.cover(absolute, size)
    if art is None:
        raise HTTPException(status_code=404, detail="This track has no artwork")
    # private, а не public: ответ под токеном, общий кэш его хранить не должен.
    immutable = bool(v) and v == current
    return Response(
        content=art[0],
        media_type=art[1],
        headers={
            "Cache-Control": "private, max-age=31536000, immutable"
            if immutable
            else "private, max-age=86400"
        },
    )


# Обложек в одном ответе: экран телефона — десяток строк, сетка альбомов на
# большом экране — несколько десятков плиток с запасом.
COVERS_MAX = 64


class CoverItem(BaseModel):
    path: str = Field(max_length=4096)
    size: int = Field(gt=0, le=600)  # 1200 — по одной, большому плееру (/api/cover)


class CoversRequest(BaseModel):
    items: list[CoverItem] = Field(max_length=COVERS_MAX)


@router.post("/api/covers")
def track_covers(req: CoversRequest, authenticated: bool = Depends(verify_token)):
    """Обложки целого экрана одним ответом.

    По одной каждая обложка — своя поездка по сети, не больше четырёх разом:
    на телефоне десять строк на экране шли тремя кругами по 60 мс и больше.

    Ответ — 4 байта длины заголовка, заголовок JSON {"items": [...]} в
    порядке запроса и следом сами картинки: {"type", "length"} — картинка,
    {"missing": true} — обложки нет, {"later": true} — миниатюру ещё делать
    ffmpeg, её страница спросит у /api/cover сама. POST — потому что список
    путей длинный; service worker его не трогает.
    """
    items: list[dict] = []
    pictures: list[bytes] = []
    for item in req.items:
        # Один негодный путь (NUL — ValueError из resolve()) — одна обложка
        # «нет», а не 500 на весь экран.
        try:
            absolute = _audio_file(item.path)
            art = thumbs.cover(absolute, item.size, make=False)
        except (HTTPException, ValueError, OSError):
            items.append({"missing": True})
            continue
        if art is None:
            items.append({"missing": True})
        elif isinstance(art, str):
            items.append({"later": True})
        else:
            items.append({"type": art[1], "length": len(art[0])})
            pictures.append(art[0])
    head = json.dumps({"items": items}).encode()
    return Response(
        content=len(head).to_bytes(4, "big") + head + b"".join(pictures),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/api/library")
def delete_track(req: DeleteRequest, authenticated: bool = Depends(verify_token)):
    """Remove a track from the library, moving it to trash rather than unlinking.

    Every playlist drops it first: a line pointing into the trash does not
    play, and a player that reads the .m3u would stumble on it. The same order
    as a replacement (ingest._apply_replacement): a playlist that could not be
    rewritten keeps the file where it is, and the answer names it -- the other
    way round the line stayed for good, since a second try finds no file.
    """
    runtime.guard_real_library(config.LIBRARY, "delete a track")
    path = library.library_relative(req.path)
    dropped = playlists.drop_everywhere(path)
    left = playlists.still_pointing_at(path)
    if left:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Не удалил: не вышло убрать трек из подборок {', '.join(left)}"
                + (
                    f". Из остальных ({dropped}) убран, прежний вид — в их истории"
                    if dropped
                    else ""
                )
            ),
        )
    result = library.delete_track(path)
    result["playlists"] = dropped
    return result


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------


def _audio_file(path: str) -> Path:
    """Файл трека очереди: из фонотеки или из кэша треков со стороны.

    Путь со стороны разбирается строго (см. ``outside.track_key``): всё, что
    начинается с приставки, но не является ключом, — отказ, а не попытка
    найти такой файл в фонотеке.
    """
    if outside.is_outside(path):
        key = outside.track_key(path)
        if key is None:
            raise HTTPException(status_code=400, detail="Bad outside track key")
        found = outside.audio_file(key)
        if found is None:
            raise HTTPException(status_code=404, detail="Track is not downloaded yet")
        return found
    return library.library_track(path)


@router.get("/api/stream-url")
def get_stream_url(path: str, authenticated: bool = Depends(verify_token)):
    """Mint a short-lived playable URL for one track.

    Issued when playback is about to start rather than when a list is rendered,
    so the lifetime is spent on the track rather than on the browsing that
    preceded it.
    """
    if outside.is_outside(path):
        # Трек со стороны: файл во временном кэше, длительность — из Deezer.
        # _audio_file же и отказывает всему, что ключом не является.
        _audio_file(path)
        meta = outside.read_meta(outside.track_key(path) or "") or {}
        return signing.stream_url(path, meta.get("duration"))
    try:
        track = library.library_track(path)
    except HTTPException as exc:
        # Заменённый по ссылке трек лежит под другим именем — страница
        # поправит у себя путь и сыграет новую версию, а не пропустит его.
        new = library.replaced_by(path) if exc.status_code == 404 else None
        if new is None:
            raise
        return JSONResponse(status_code=404, content={"detail": exc.detail, "replaced_by": new})
    row = library.row_for(path) or {}
    duration = row.get("duration")
    gain = row.get("gain")
    if duration is None:
        from mutagen.mp4 import MP4

        with suppress(Exception):
            info = MP4(track).info
            duration = info.length if info else None
    # ReplayGain travels with the link: the player turns the track down by it.
    return {**signing.stream_url(path, duration), "gain": gain}


@router.get("/api/levels")
def levels(request: Request, authenticated: bool = Depends(verify_token)) -> Response:
    """Кривые подъёма тихих мест всей фонотеки (leveling.py), одним ответом: плеер
    держит их у себя, service worker — на случай без сети. Не изменились — 304."""
    body, etag = leveling.payload()
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@router.get("/api/stream")
def stream(request: Request, path: str, exp: str = "", sig: str = "", norm: str = ""):
    """Serve one track to an <audio> element.

    Deliberately outside verify_token: an <audio> element sends no headers, and
    the signature is what stands in for the bearer token here. A missing or
    stale signature is refused; it is not a way around the token.

    ``norm=1`` is for players that cannot set a volume (iPhone): an Opus track
    is then served with its ReplayGain put into the stream's own header, which
    the phone's decoder applies. Only downwards, as the web player does; the
    file on disk is not touched (see opusgain). Unsigned on purpose: it can
    only make a track quieter.
    """
    if not signing.verify(path, exp, sig):
        raise HTTPException(status_code=403, detail="Stream link is invalid or has expired")
    track = _audio_file(path)
    media_type = STREAM_TYPES.get(track.suffix.lower(), "audio/mp4")
    if norm == "1" and track.suffix.lower() == ".m4a" and not outside.is_outside(path):
        gain = (library.row_for(path) or {}).get("gain")
        if isinstance(gain, (int, float)) and gain < 0 and opusgain.gain_offset(track) is not None:
            return opusgain.response(track, gain, media_type, request.headers.get("range"))
    # FileResponse handles Range itself, which is what makes seeking work:
    # starlette parses the header, answers 206, and returns 416 on a bad range.
    # По расширению: mp3, flac и opus из импорта с меткой audio/mp4 Safari
    # может не сыграть вовсе.
    # inline, как у opusgain.response: filename= по умолчанию даёт «attachment»,
    # а это поток для проигрывателя, не загрузка.
    return FileResponse(
        track, media_type=media_type, filename=track.name, content_disposition_type="inline"
    )


STREAM_TYPES = {
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
}
