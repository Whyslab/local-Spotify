"""Маршруты починки звука: «Клипы», проверка на слух, качество, версии без цензуры."""

import re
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
    ear,
    library,
    repair,
    soundcheck,
    uncensored,
)
from .api_common import verify_token

router = APIRouter()


class RepairRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    video_id: str = Field("", max_length=32)


def _repair_call(call):
    try:
        return call()
    except repair.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/repairs")
def repairs_listing(authenticated: bool = Depends(verify_token)):
    """Карточки «Починки» для страницы «Клипов» и счётчик для главной."""
    return repair.listing()


@router.get("/api/repairs/listen")
def repairs_listen(path: str, which: str, authenticated: bool = Depends(verify_token)):
    """Кусок «послушать место» — нынешней версии или кандидата."""
    file = _repair_call(lambda: repair.excerpt(path, which))
    return FileResponse(file, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@router.post("/api/repairs/replace")
def repairs_replace(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.replace(req.path, req.video_id))


@router.post("/api/repairs/keep")
def repairs_keep(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.keep(req.path))


@router.post("/api/repairs/queue")
def repairs_queue(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    """«Запикано — найти чистую»: трек в «Клипы», служба ищет сама."""
    return _repair_call(lambda: repair.ask_clean(req.path))


@router.post("/api/repairs/retry")
def repairs_retry(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    return _repair_call(lambda: repair.retry(req.path))


@router.get("/api/ear")
def ear_listing(authenticated: bool = Depends(verify_token)):
    """«Послушай»: ночная проверка не услышала слово (п. 2 ревью 20.12)."""
    return ear.listing()


@router.get("/api/ear/track")
def ear_track(path: str, authenticated: bool = Depends(verify_token)):
    """Итог проверки одного трека — страница ждёт его после замены по ссылке."""
    return ear.status(library.library_relative(path))


class EarDecision(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    verdict: str = Field(..., pattern="^(heard|muted)$")


@router.post("/api/ear/decide")
def ear_decide(req: EarDecision, authenticated: bool = Depends(verify_token)):
    try:
        return ear.decide(req.path, req.verdict)
    except (ear.Refused, repair.Refused) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/repairs/unchecked")
def repairs_unchecked(authenticated: bool = Depends(verify_token)):
    """Слова не сверены: служба ждёт текста и проверит сама."""
    return {"items": repair.unchecked()}


@router.get("/api/repairs/replaced")
def repairs_replaced(authenticated: bool = Depends(verify_token)):
    """«Заменено»: что можно вернуть, и сколько места держит старый звук."""
    return repair.replaced()


@router.post("/api/repairs/drop-old-sound")
def repairs_drop_old_sound(authenticated: bool = Depends(verify_token)):
    """Стереть старый звук всех замен — после этого их не вернуть."""
    return repair.drop_old_sound()


@router.get("/api/repairs/undoable")
def repairs_undoable(authenticated: bool = Depends(verify_token)):
    """У каких треков есть «Откатить замену»."""
    return {"paths": repair.undoable()}


@router.post("/api/repairs/undo")
def repairs_undo(req: RepairRequest, authenticated: bool = Depends(verify_token)):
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
def sound_try(req: RepairRequest, authenticated: bool = Depends(verify_token)):
    """Проверить названный ролик первым: заменит, только если запись та же."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", req.video_id):
        raise HTTPException(status_code=400, detail="Нужен номер ролика YouTube")
    return _repair_call(lambda: soundcheck.suggest(req.path, req.video_id))


@router.get("/api/uncensored")
def uncensored_listing(authenticated: bool = Depends(verify_token)):
    """Заглушённые треки, для которых есть чистая копия, — ждут решения."""
    return uncensored.listing()


@router.get("/api/uncensored/listen")
def uncensored_listen(
    path: str, n: int = Query(0, ge=0, le=20), authenticated: bool = Depends(verify_token)
):
    """Отрывок: сначала файл из фонотеки, пауза, потом чистая копия."""
    file = _repair_call(lambda: uncensored.clip(path, n))
    return FileResponse(file, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@router.post("/api/uncensored/replace-all")
def uncensored_replace_all(authenticated: bool = Depends(verify_token)):
    """Все «готовые» — по одному в фоне; ход виден в /api/uncensored (``all``)."""
    return _repair_call(uncensored.replace_all)


@router.post("/api/uncensored/{what}")
def uncensored_decide(
    what: Literal["replace", "keep", "again"],
    req: RepairRequest,
    authenticated: bool = Depends(verify_token),
):
    call = {"replace": uncensored.replace, "keep": uncensored.keep, "again": uncensored.again}[what]
    return _repair_call(lambda: call(req.path))


@router.get("/api/library/replaced")
def library_replaced(since: float = 0.0, authenticated: bool = Depends(verify_token)):
    """Пути, заменённые на месте: телефон перекачивает их без общего предела."""
    return {"replaced": repair.replaced_since(since), "now": time.time()}
