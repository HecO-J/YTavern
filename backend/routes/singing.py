"""Issue scoped playback cues and acknowledge each performance at most once."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from backend.core.config_manager import load_user_config
from backend.services import song_store
from backend.services.singing_director import acknowledge_song, issue_song_cue, resolve_song_cue
from backend.services.turn_runner import run_chat_turn_task
from backend.storage.repositories.session_repo import ActiveBranchChanged, BranchNotFound, CheckpointReadOnly

router = APIRouter(prefix="/api/songs", tags=["singing"])


class SongScope(BaseModel):
    character_id: str
    session_id: str
    branch_id: str
    playback_client: str = Field(max_length=64)
    mode: Literal["full", "acapella", "hum"]


class SongEvent(SongScope):
    allow_outro: bool = True
    cue_id: str
    song_id: str
    outcome: Literal["completed", "stopped", "barge_in"]
    played_s: float = Field(ge=0, allow_inf_nan=False)


class RelayLine(BaseModel):
    character_id: str
    line: str = Field(min_length=1, max_length=240)


@router.post("/{song_id}/relay")
def relay_line(song_id: str, body: RelayLine, request: Request):
    """Match a volunteered line locally. Never forward a sung line to a model."""
    if request.app.state.rt.active_pack.id != body.character_id:
        raise HTTPException(409, "角色已切换，请重新选择曲目")
    if not load_user_config()["singing_settings"].get("relay_enabled"):
        raise HTTPException(403, "请先在演唱曲库中开启接唱")
    try:
        song = song_store.get_song(body.character_id, song_id)
        bounds = song_store.relay_segment(song, body.line.strip())
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(404, "找不到这首歌或对应的同步歌词") from exc
    if not bounds:
        raise HTTPException(422, "没能确定下一句，换一句稍长的歌词试试")
    start, end = bounds
    if not song.get("vocal_audio"):
        offset = song.get("vocal_offset_ms", 0) / 1000
        start, end = max(0, start - offset), min(song["duration_s"], end - offset)
    return {"start_s": start, "end_s": end, "track": "vocal" if song.get("vocal_audio") else "full"}


def _current_scope(rt, body):
    session = rt.sessions.get_session(body.session_id)
    return (session and rt.active_pack.id == body.character_id and session["active_branch_id"] == body.branch_id
            and (session["character_id"] or rt.active_pack.id) == body.character_id)


@router.post("/{song_id}/cue")
async def manual_cue(song_id: str, body: SongScope, request: Request):
    rt = request.app.state.rt
    if not _current_scope(rt, body):
        raise HTTPException(409, "当前角色或对话分支已切换")
    try:
        song = song_store.get_song(body.character_id, song_id)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(404, "歌单中没有这首曲目") from exc
    selected = resolve_song_cue([song], song_id, body.mode, turn_source="chat", spontaneous_enabled=False)
    if not selected:
        raise HTTPException(400, "这首曲目还没有清唱音轨，请添加人声或选择正式唱")
    try:
        cue = issue_song_cue(rt, selected, character_id=body.character_id, session_id=body.session_id,
                             branch_id=body.branch_id, playback_client=body.playback_client)
    except (ActiveBranchChanged, BranchNotFound, CheckpointReadOnly) as exc:
        raise HTTPException(409, str(exc)) from exc
    if cue is None:
        raise HTTPException(409, "请先停止当前回复，再点歌")
    return cue


@router.post("/event")
async def song_event(body: SongEvent, request: Request):
    rt = request.app.state.rt
    try:
        row = acknowledge_song(rt.db, rt.song_runtime_id, **body.model_dump(exclude={"allow_outro"}))
    except CheckpointReadOnly as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    if row is None:
        return {"ok": True, "outro": False}
    prepared = row["after_line"] if body.mode == "acapella" and row["request_text"] == "chat" else ""
    if (body.allow_outro and (body.mode == "full" or prepared) and not row["spontaneous"]
            and row["request_text"] != "quiet" and body.outcome == "completed" and _current_scope(rt, body)
            and rt.guard.is_valid(body.session_id, row["turn_id"], row["epoch"])):
        try:
            result = await run_chat_turn_task(rt, body.session_id, turn_source="sing_outro", expected_branch_id=body.branch_id,
                                              proactive_hint=f"曲名是《{row['title']}》。", playback_client=body.playback_client,
                                              prepared_after=prepared, expected_character_id=body.character_id,
                                              expected_song_turn=(row["turn_id"], row["epoch"]))
        except (ActiveBranchChanged, BranchNotFound):
            return {"ok": True, "outro": False}
        return {"ok": True, "outro": not result.get("skipped", False)}
    return {"ok": True, "outro": False}
