"""Маршруты починки звука: экран «Без цензуры», откат замен, качество звука."""

import time
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import (
    clean,
    ear,
    library,
    repair,
    soundcheck,
)
from .api_common import verify_token

router = APIRouter()


class TrackRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)


class TryRequest(TrackRequest):
    video_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{11}$")


def _repair_call(call):
    try:
        return call()
    except (repair.Refused, ear.Refused) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/clean")
def clean_listing(authenticated: bool = Depends(verify_token)):
    """Экран «Без цензуры»: что готово, что решать, что ищется, что заменено."""
    return clean.listing()


@router.get("/api/clean/listen")
def clean_listen(
    path: str,
    which: str = Query(pattern=r"^(current|candidate|1?\d)$"),
    authenticated: bool = Depends(verify_token),
):
    """Отрывок: «как сейчас», «как станет» или пара подряд (номер)."""
    file = _repair_call(lambda: clean.listen(path, which))
    return FileResponse(file, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@router.post("/api/clean/replace-all")
def clean_replace_all(authenticated: bool = Depends(verify_token)):
    """Все готовые — по одному в фоне; ход виден в /api/clean (``all``)."""
    return _repair_call(clean.replace_all)


@router.post("/api/clean/drop-old-sound")
def clean_drop_old_sound(authenticated: bool = Depends(verify_token)):
    """Стереть старый звук всех замен — после этого их не вернуть."""
    return _repair_call(repair.drop_old_sound)


@router.post("/api/clean/{what}")
def clean_decide(
    what: Literal["replace", "keep", "again", "search", "retry", "heard"],
    req: TrackRequest,
    authenticated: bool = Depends(verify_token),
):
    """Решение по одному треку. ``search`` — «Запикано — найти чистую»."""
    call = {
        "replace": clean.replace,
        "keep": clean.keep,
        "again": clean.again,
        "search": repair.ask_clean,
        "retry": repair.retry,
        "heard": ear.heard,
    }[what]
    return _repair_call(lambda: call(req.path))


@router.get("/api/ear/track")
def ear_track(path: str, authenticated: bool = Depends(verify_token)):
    """Итог проверки одного трека — страница ждёт его после замены по ссылке."""
    return ear.status(library.library_relative(path))


@router.get("/api/repairs/undoable")
def repairs_undoable(authenticated: bool = Depends(verify_token)):
    """У каких треков есть «Откатить замену»."""
    return {"paths": repair.undoable()}


@router.post("/api/repairs/undo")
def repairs_undo(req: TrackRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.undo(req.path))


@router.get("/api/sound")
def sound_listing(authenticated: bool = Depends(verify_token)):
    """Проверка звука: у каких треков он испорчен и что заменено само."""
    return soundcheck.listing()


@router.post("/api/sound/search")
def sound_search(authenticated: bool = Depends(verify_token)):
    """Искать замену и трекам, которые были здесь до проверки."""
    return soundcheck.search_old()


@router.post("/api/sound/try")
def sound_try(req: TryRequest, authenticated: bool = Depends(verify_token)):
    """Проверить названный ролик первым: заменит, только если запись та же."""
    return _repair_call(lambda: soundcheck.suggest(req.path, req.video_id))


@router.get("/api/library/replaced")
def library_replaced(since: float = 0.0, authenticated: bool = Depends(verify_token)):
    """Пути, заменённые на месте: телефон перекачивает их без общего предела."""
    return {"replaced": repair.replaced_since(since), "now": time.time()}
