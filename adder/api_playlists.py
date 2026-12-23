"""Маршруты подборок (:mod:`adder.playlists`)."""

import logging
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from fastapi.responses import Response
from pydantic import BaseModel

from . import (
    config,
    covers,
    deck,
    library,
    playlist_similar,
    playlists,
    radio,
    shelves,
    sonic,
)
from .api_common import verify_token

logger = logging.getLogger("adder.app")

router = APIRouter()


class PlaylistCreateRequest(BaseModel):
    name: str
    paths: list[str] = []


class PlaylistRenameRequest(BaseModel):
    name: str


class PlaylistTracksRequest(BaseModel):
    """A whole new order in one request.

    Sending the complete list rather than a move instruction is what makes the
    write atomic: the file is replaced in one go, so a reader never sees a
    half-applied reorder. ``revision`` is the hash handed out by the matching
    GET, and it is what stops an edit made on the laptop from silently
    overwriting one just made on the phone.
    """

    paths: list[str]
    revision: str | None = None


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


@router.get("/api/playlists")
def get_playlists(authenticated: bool = Depends(verify_token)):
    # Есть ли своя обложка — в списке: иначе страница спрашивала /cover у
    # каждой подборки, и у всех без своей картинки это был 404 на каждый показ.
    return [
        {**row, "cover": covers.media_type(row["name"]) is not None} for row in playlists.listing()
    ]


@router.post("/api/playlists")
def create_playlist(req: PlaylistCreateRequest, authenticated: bool = Depends(verify_token)):
    playlist = playlists.create(req.name, req.paths)
    return _playlist_payload(playlist)


@router.get("/api/playlists/{name}/tracks")
def get_playlist_tracks(name: str, authenticated: bool = Depends(verify_token)):
    return _playlist_payload(playlists.read(name))


@router.get("/api/playlists/{name}/similar")
def get_playlist_similar(
    name: str,
    part: Literal["library", "new"] = "library",
    authenticated: bool = Depends(verify_token),
):
    """«Похожие треки» под подборкой (adder/playlist_similar.py).

    ``part=library`` — из фонотеки по звучанию, сразу; ``part=new`` — два-три
    трека не из фонотеки, ждут Deezer (до нескольких секунд). Пустой список —
    нормальный ответ: нечего предложить или сеть молчит.
    """
    members = [entry.path for entry in playlists.read(name).entries]
    rows = library.library_index()
    if part == "new":
        try:
            return {"tracks": playlist_similar.from_outside(members, rows)}
        except Exception:  # noqa: BLE001 — новое — дополнение, не повод для 500
            logger.exception("Похожее со стороны не собралось")
            return {"tracks": []}
    space = None
    try:
        space = sonic.load_space(rows)
    except Exception:  # noqa: BLE001 — без звучания — по артистам
        logger.exception("Звучание не загрузилось — похожее по артистам")
    if space is not None and rows:
        heard = sum(1 for row in rows if row["path"] in space)
        if heard / len(rows) < sonic.MIN_COVERAGE:
            space = None
    tracks = playlist_similar.from_library(
        members, rows, space, skipped=radio.recently_skipped(), seed=name
    )
    return {"tracks": tracks, "by": "sound" if space is not None else "artists"}


@router.put("/api/playlists/{name}/tracks")
def put_playlist_tracks(
    name: str,
    req: PlaylistTracksRequest,
    authenticated: bool = Depends(verify_token),
):
    """Replace the order and contents of a playlist."""
    playlist = playlists.write(name, req.paths, req.revision)
    return _playlist_payload(playlist)


@router.patch("/api/playlists/{name}")
def rename_playlist(
    name: str,
    req: PlaylistRenameRequest,
    authenticated: bool = Depends(verify_token),
):
    """Rename a playlist: the file, its cover and its deck."""
    playlist = playlists.rename(name, req.name)
    try:
        deck.rename_playlist(name, playlist.name)
    except Exception as exc:  # колода — удобство: переименование уже сделано
        logger.warning("Deck of %r not moved to %r: %s", name, playlist.name, exc)
    covers.rename(name, req.name)
    return _playlist_payload(playlist)


@router.delete("/api/playlists/{name}")
def delete_playlist(name: str, authenticated: bool = Depends(verify_token)):
    """Delete a playlist and its cover."""
    result = playlists.delete(name)
    covers.delete(name)
    # Удалённая «★»-полка не должна вернуться следующей ночью.
    shelves.note_deleted(name)
    return result


def _playlist_payload(playlist: playlists.Playlist) -> dict:
    return {
        "name": playlist.name,
        "revision": playlist.revision,
        "cover": covers.media_type(playlist.name) is not None,
        "entries": [
            {
                "index": entry.index,
                "path": entry.path,
                "title": entry.title,
                "artist": entry.artist,
                "album": entry.album,
                "duration": entry.duration,
            }
            for entry in playlist.entries
        ],
    }


@router.post("/api/playlists/{name}/cover")
def upload_playlist_cover(
    name: str,
    image: UploadFile = File(...),
    authenticated: bool = Depends(verify_token),
):
    """Give a playlist its own picture.

    Stored as a file next to the playlists (adder/covers.py).
    """
    playlists.read(name)  # 404 for a playlist that does not exist
    # Обычная def, не async: запись файла иначе держала бы цикл событий — и
    # поток звука вместе с ним.
    # Читаем не больше лимита плюс байт: store() сам скажет «слишком большая».
    data = image.file.read(config.MAX_COVER_BYTES + 1)
    media = covers.store(name, data)
    return {
        "playlist": name,
        "media_type": media,
        "bytes": len(data),
    }


@router.get("/api/playlists/{name}/cover")
def get_playlist_cover(name: str, authenticated: bool = Depends(verify_token)):
    """Serve the stored cover."""
    image = covers.read_cover(name)
    if image is None:
        raise HTTPException(status_code=404, detail="No cover for this playlist")
    return Response(content=image[0], media_type=covers.media_type(name))


@router.delete("/api/playlists/{name}/cover")
def delete_playlist_cover(name: str, authenticated: bool = Depends(verify_token)):
    covers.delete(name)
    return {"playlist": name, "cover": "removed"}
