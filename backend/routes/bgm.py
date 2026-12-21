"""Import, manage and stream per-character local background music."""
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from backend.core.paths import character_bgm_dir
from backend.remote.media import audio_for_stream
from backend.services import bgm_store

router = APIRouter(prefix="/api/bgm", tags=["bgm"])


def character(request: Request, character_id: str | None = None) -> str:
    active = request.app.state.rt.active_pack.id
    if character_id is not None and character_id != active:
        raise HTTPException(409, "角色已切换，请重新打开背景音乐")
    return active


def _bgm_dir(cid: str) -> Path:
    try:
        return character_bgm_dir(cid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("")
def playlist(cid: str = Depends(character)):
    return {"tracks": bgm_store.list_tracks(_bgm_dir(cid))}


@router.post("/upload")
async def upload(request: Request, cid: str = Depends(character)):
    if request.headers.get("content-type", "").split(";")[0].lower() != "multipart/form-data":
        raise HTTPException(400, "请选择音乐文件")

    async def bounded_stream():
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            # Allow for multipart headers, the display title, and the mood tag.
            if total > bgm_store.MAX_AUDIO_BYTES + 64 * 1024:
                raise MultiPartException("每首音乐最大为 80 MB")
            yield chunk

    parser = MultiPartParser(request.headers, bounded_stream(), max_files=1, max_fields=2)
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise HTTPException(400, exc.message) from exc
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile) or not file.filename:
            raise HTTPException(400, "请选择音乐文件")
        return await run_in_threadpool(bgm_store.add_track, _bgm_dir(cid), file.filename, file.file,
                                       str(form.get("title", "")), str(form.get("mood_tag", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        await form.close()


class FromSongRequest(BaseModel):
    song_id: str
    track: Literal["instrumental", "full"] = "instrumental"
    mood_tag: str = ""


@router.post("/from_song")
def add_from_song(body: FromSongRequest, cid: str = Depends(character)):
    try:
        entry, _created = bgm_store.add_song_track(cid, body.song_id, body.track, mood_tag=body.mood_tag)
        return entry
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class TrackUpdate(BaseModel):
    title: str | None = None
    mood_tag: str | None = None
    position: int | None = None


@router.patch("/{track_id}")
def update(track_id: str, body: TrackUpdate, cid: str = Depends(character)):
    try:
        return bgm_store.update_track(_bgm_dir(cid), track_id, title=body.title, mood_tag=body.mood_tag,
                                      position=body.position)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/{track_id}")
def delete(track_id: str, cid: str = Depends(character)):
    if not bgm_store.delete_track(_bgm_dir(cid), track_id):
        raise HTTPException(404, "找不到这首音乐")
    return {"ok": True}


def track_audio_path(request: Request, track_id: str, cid: str = Depends(character)):
    try:
        with bgm_store.open_track_for_stream(_bgm_dir(cid), track_id, character_id=cid) as path:
            with audio_for_stream(path, remote=bool(request.scope.get("tavern_remote_listener"))) as served:
                yield served
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/{track_id}/audio")
async def audio(served: Path = Depends(track_audio_path)):
    return FileResponse(served, media_type=bgm_store.MEDIA_TYPES.get(served.suffix.lower(), "audio/mpeg"))
