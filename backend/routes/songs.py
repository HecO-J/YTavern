"""Local, character-scoped songbook, batch operations, sub-tracks, and offline separation endpoints."""
from contextlib import contextmanager
from pathlib import PureWindowsPath
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from backend.core.config_manager import load_user_config
from backend.remote.media import audio_for_stream
from backend.routes.stage import _require_loopback_http
from backend.services import bgm_store, song_store
from backend.services.bgm_store import MEDIA_TYPES

router = APIRouter(prefix="/api/songs", tags=["songs"])


def character(request: Request, character_id: str | None = None):
    active = request.app.state.rt.active_pack.id
    if character_id is not None and character_id != active:
        raise HTTPException(409, "角色已切换，请重新打开歌库")
    return active


def _pack_character_names(request: Request) -> list[str]:
    pack = getattr(request.app.state.rt, "active_pack", None)
    if pack is None:
        return []
    names: list[str] = []
    for attr in ("display_name", "name", "character_nickname", "nickname", "id"):
        val = getattr(pack, attr, None)
        if isinstance(val, str) and val.strip():
            names.append(val.strip())
    for alias in (getattr(pack, "aliases", None) or ()):
        if isinstance(alias, str) and alias.strip():
            names.append(alias.strip())
    return names


@contextmanager
def errors():
    try:
        yield
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(409, "音频文件正在使用，请稍后重试") from exc


def clip_seconds():
    return load_user_config()["singing_settings"]["default_clip_seconds"]


@router.get("")
def songs(request: Request, cid: str = Depends(character)):
    with errors():
        entries = song_store.list_songs(cid)
        for entry in entries:
            entry.pop("vocal_phrases", None)
        manager = getattr(request.app.state, "vocal_separator", None)
        if manager:
            status = manager.get_status(cid)
            if status.get("active_stage", "") in ("", "separate"):
                for item in entries:
                    if item["id"] == status["active_song_id"]:
                        item["vocal_status"] = "running"
        return {"songs": entries}


async def _parse_bounded_multipart(
    request: Request,
    max_bytes: int,
    too_large_msg: str,
    *,
    max_files: int = 1,
    max_fields: int = 3,
):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(400, "请选择要上传的文件")
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(400, too_large_msg)
        except ValueError:
            pass

    async def bounded_stream():
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise MultiPartException(too_large_msg)
            yield chunk

    parser = MultiPartParser(request.headers, bounded_stream(), max_files=max_files, max_fields=max_fields)
    try:
        return await parser.parse()
    except MultiPartException as exc:
        raise HTTPException(400, exc.message) from exc


@router.post("/upload")
async def upload(request: Request, cid: str = Depends(character)):
    form = await _parse_bounded_multipart(request, bgm_store.MAX_AUDIO_BYTES + 64 * 1024, "每首音频最大为 80 MB", max_fields=3)
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(400, "请选择音频文件")
        kind = str(form.get("kind", "song"))
        title = str(form.get("title", ""))
        names = _pack_character_names(request)
        with errors():
            return await run_in_threadpool(
                song_store.add_song, cid, file.filename or "", file.file, kind, title, clip_seconds(),
                character_names=names,
            )
    finally:
        await form.close()


@router.post("/batch_upload")
async def batch_upload(request: Request, cid: str = Depends(character)):
    # Allow up to 200 files and 2 GB total per batch call (frontend can also chunk larger folders).
    max_batch_bytes = 2 * 1024 * 1024 * 1024
    form = await _parse_bounded_multipart(
        request,
        max_batch_bytes,
        "单次批量上传总量过大，请分批选择文件",
        max_files=200,
        max_fields=210,
    )
    try:
        kind = str(form.get("kind", "song"))
        raw_overwrite = form.get("overwrite_lrc")
        explicit_overwrite = str(raw_overwrite).lower() in ("1", "true", "yes") if raw_overwrite is not None else None
        uploads = [v for k, v in form.multi_items() if k in ("files", "file") and isinstance(v, StarletteUploadFile)]
        if not uploads:
            raise HTTPException(400, "请选择至少一个音频或歌词文件")
        names = _pack_character_names(request)
        audio_files: list[StarletteUploadFile] = []
        lrc_files: list[StarletteUploadFile] = []
        skipped: list[str] = []
        err_list: list[str] = []
        for uf in uploads:
            fname = PureWindowsPath(uf.filename or "").name
            ext = PureWindowsPath(fname).suffix.lower()
            if ext in MEDIA_TYPES:
                audio_files.append(uf)
            elif ext in (".lrc", ".txt"):
                lrc_files.append(uf)
            else:
                skipped.append(fname or "未知文件")
        # When uploading lyrics files alone (without audio), overwrite existing lyrics by default (with backup).
        overwrite_lrc = explicit_overwrite if explicit_overwrite is not None else (bool(lrc_files) and not audio_files)

        def _process():
            imported: list[dict] = []
            matched_lrc = 0
            target_s = clip_seconds()
            lrc_by_stem: dict[str, tuple[str, bytes]] = {}
            for lf in lrc_files:
                lname = PureWindowsPath(lf.filename or "").name
                lstem = PureWindowsPath(lname).stem
                raw = lf.file.read(512 * 1024 + 1)
                if len(raw) > 512 * 1024:
                    err_list.append(f"{lname}: 歌词文件超过 512 KB")
                    continue
                lrc_by_stem[lstem.casefold()] = (lname, raw)

            used_lrc_keys: set[str] = set()
            for af in audio_files:
                aname = PureWindowsPath(af.filename or "").name
                astem = PureWindowsPath(aname).stem
                try:
                    digest = song_store.compute_stream_sha256(af.file)
                    dup = song_store.find_duplicate_song(cid, audio_sha256=digest, source_stem=astem)
                    if dup is not None:
                        skipped.append(aname)
                        continue
                    entry = song_store.add_song(
                        cid,
                        aname,
                        af.file,
                        kind,
                        "",
                        target_s,
                        source_stem=astem,
                        character_names=names,
                    )
                    lkey = astem.casefold()
                    if lkey in lrc_by_stem:
                        lname, lraw = lrc_by_stem[lkey]
                        try:
                            entry = song_store.set_lyrics(cid, entry["id"], lraw)
                            matched_lrc += 1
                            used_lrc_keys.add(lkey)
                        except (ValueError, UnicodeError) as exc:
                            err_list.append(f"{lname}: {exc}")
                    imported.append(entry)
                except Exception as exc:
                    err_list.append(f"{aname}: {exc}")

            # Bind remaining .lrc/.txt files to already-existing songs via source_stem / cleaned title / core name.
            for lkey, (lname, lraw) in lrc_by_stem.items():
                if lkey in used_lrc_keys:
                    continue
                lstem = PureWindowsPath(lname).stem
                target = song_store.find_song_for_lrc(cid, lstem, names)
                if target is None:
                    skipped.append(lname)
                    continue
                if target.get("lrc_file") and not overwrite_lrc:
                    skipped.append(lname)
                    continue
                try:
                    song_store.import_lyrics_bytes(cid, target["id"], lraw, backup=True)
                    matched_lrc += 1
                except (ValueError, UnicodeError) as exc:
                    err_list.append(f"{lname}: {exc}")

            return {"imported": imported, "matched_lrc": matched_lrc, "skipped": skipped, "errors": err_list}

        with errors():
            return await run_in_threadpool(_process)
    finally:
        await form.close()


@router.get("/separation_status")
def separation_status(request: Request, cid: str = Depends(character)):
    return request.app.state.vocal_separator.get_status(cid)


def require_install_page(request: Request, response: Response):
    _require_loopback_http(request, require_peer=True)
    origin = request.headers.get("origin")
    if (request.headers.get("x-tavern-install") != "1"
            or (request.method == "POST" or origin is not None) and origin != f"{request.url.scheme}://{request.url.netloc}"
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
        raise HTTPException(403, "请在本机酒馆窗口安装人声提取工具")
    response.headers["Cache-Control"] = "no-store"


class InstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upgrade: bool = False
    dereverb_only: bool = False


class LyricsInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asr_size: Literal["1.7b", "0.6b"] = "1.7b"


@router.get("/separation/install", dependencies=[Depends(require_install_page)])
def installation(request: Request):
    return request.app.state.song_installer.status()


@router.post("/separation/install", dependencies=[Depends(require_install_page)])
def install(request: Request, body: InstallRequest | None = None):
    if request.query_params:
        raise HTTPException(422, "安装无需参数")
    try:
        return request.app.state.song_installer.start(
            upgrade=bool(body and body.upgrade),
            dereverb_only=bool(body and body.dereverb_only),
        )
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/lyrics/install", dependencies=[Depends(require_install_page)])
def lyrics_installation(request: Request):
    return request.app.state.lyrics_installer.status()


@router.post("/lyrics/install", dependencies=[Depends(require_install_page)])
def lyrics_install(request: Request, body: LyricsInstallRequest | None = None):
    if request.query_params:
        raise HTTPException(422, "安装无需参数")
    try:
        return request.app.state.lyrics_installer.start(asr_size=body.asr_size if body else "1.7b")
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


class SeparateRequest(BaseModel):
    prefer_cpu: bool = False
    engine: Literal["auto", "roformer", "demucs"] = "auto"
    overwrite: bool = False
    protect_manual: bool = True
    pause_tts_for_gpu: bool | None = None


@router.post("/{song_id}/separate_vocals")
def separate(request: Request, song_id: str, body: SeparateRequest | None = None, cid: str = Depends(character)):
    with errors():
        return request.app.state.vocal_separator.enqueue(
            cid,
            song_id,
            bool(body and body.prefer_cpu),
            engine=body.engine if body else "auto",
            overwrite=bool(body and body.overwrite),
            protect_manual=body.protect_manual if body is not None else True,
            pause_tts_for_gpu=body.pause_tts_for_gpu if body else None,
        )


class DereverbRequest(BaseModel):
    prefer_cpu: bool = False
    overwrite: bool = False
    pause_tts_for_gpu: bool | None = None


@router.post("/{song_id}/dereverb")
def dereverb_song(request: Request, song_id: str, body: DereverbRequest | None = None, cid: str = Depends(character)):
    with errors():
        return request.app.state.vocal_separator.enqueue_dereverb(
            cid,
            song_id,
            prefer_cpu=bool(body and body.prefer_cpu),
            overwrite=bool(body and body.overwrite),
            pause_tts_for_gpu=body.pause_tts_for_gpu if body else None,
        )


@router.post("/{song_id}/vocal/restore")
def restore_vocal(song_id: str, cid: str = Depends(character)):
    with errors():
        return song_store.restore_vocal_backup(cid, song_id)


class BatchActionRequest(BaseModel):
    action: Literal["separate", "dereverb", "delete", "set_spontaneous", "add_to_bgm", "transcribe", "align", "pipeline"]
    song_ids: list[str]
    engine: Literal["auto", "roformer", "demucs"] = "auto"
    prefer_cpu: bool = False
    overwrite: bool = False
    protect_manual: bool = True
    pause_tts_for_gpu: bool | None = None
    allow_spontaneous: bool = True
    track: Literal["instrumental", "full"] = "instrumental"


@router.post("/batch")
def batch_action(request: Request, body: BatchActionRequest, cid: str = Depends(character)):
    if not body.song_ids:
        raise HTTPException(400, "请先选择至少一首曲目")
    with errors():
        if body.action == "separate":
            return request.app.state.vocal_separator.enqueue_batch(
                cid,
                body.song_ids,
                engine=body.engine,
                prefer_cpu=body.prefer_cpu,
                overwrite=body.overwrite,
                protect_manual=body.protect_manual,
                pause_tts_for_gpu=body.pause_tts_for_gpu,
            )
        if body.action == "dereverb":
            return request.app.state.vocal_separator.enqueue_batch_dereverb(
                cid,
                body.song_ids,
                prefer_cpu=body.prefer_cpu,
                overwrite=body.overwrite,
                pause_tts_for_gpu=body.pause_tts_for_gpu,
            )
        if body.action in ("transcribe", "align", "pipeline"):
            return request.app.state.vocal_separator.enqueue_batch_lyrics(
                cid,
                body.song_ids,
                body.action,
                engine=body.engine,
                prefer_cpu=body.prefer_cpu,
                overwrite=body.overwrite,
                protect_manual=body.protect_manual,
                pause_tts_for_gpu=body.pause_tts_for_gpu,
            )
        if body.action == "delete":
            deleted = 0
            manager = getattr(request.app.state, "vocal_separator", None)
            for sid in body.song_ids:
                try:
                    song_store.delete_song(cid, sid)
                    if manager:
                        manager.cancel_song(cid, sid)
                    deleted += 1
                except FileNotFoundError:
                    pass
            return {"deleted": deleted}
        if body.action == "set_spontaneous":
            updated = 0
            for sid in body.song_ids:
                try:
                    song_store.update_song(cid, sid, {"allow_spontaneous": body.allow_spontaneous})
                    updated += 1
                except FileNotFoundError:
                    pass
            return {"updated": updated}
        if body.action == "add_to_bgm":
            added = 0
            skipped = 0
            for sid in body.song_ids:
                try:
                    _entry, created = bgm_store.add_song_track(cid, sid, body.track)
                    if created:
                        added += 1
                    else:
                        skipped += 1
                except (FileNotFoundError, ValueError):
                    skipped += 1
            return {"added": added, "skipped": skipped}
        raise HTTPException(400, "不支持的批量操作")


class CancelQueueRequest(BaseModel):
    song_id: str | None = None


@router.post("/queue/cancel")
def cancel_queue(request: Request, body: CancelQueueRequest | None = None, cid: str = Depends(character)):
    manager = getattr(request.app.state, "vocal_separator", None)
    if manager:
        if body and body.song_id:
            manager.cancel_song(cid, body.song_id)
        else:
            manager.cancel_all(cid)
        return manager.get_status(cid)
    return {"ok": True}


class SongPatch(BaseModel):
    title: str | None = None
    aliases: list[str] | None = None
    position: int | None = None
    highlight_start_s: float | None = Field(None, allow_inf_nan=False)
    highlight_end_s: float | None = Field(None, allow_inf_nan=False)
    reanalyze_highlight: bool | None = None
    resume_auto: bool | None = None
    allow_spontaneous: bool | None = None
    vocal_offset_ms: int | None = Field(None, ge=-2000, le=2000)


@router.patch("/{song_id}")
def update(song_id: str, body: SongPatch, cid: str = Depends(character)):
    with errors():
        target = clip_seconds() if body.reanalyze_highlight or body.resume_auto else None
        return song_store.update_song(cid, song_id, body.model_dump(exclude_none=True), target_s=target)


@router.delete("/{song_id}")
def remove(request: Request, song_id: str, cid: str = Depends(character)):
    with errors():
        song_store.delete_song(cid, song_id)
        manager = getattr(request.app.state, "vocal_separator", None)
        if manager:
            manager.cancel_song(cid, song_id)
        return {"ok": True}


@router.delete("/{song_id}/tracks/{track}")
def remove_subtrack(song_id: str, track: Literal["vocal", "instrumental", "lrc"], cid: str = Depends(character)):
    with errors():
        return song_store.delete_subtrack(cid, song_id, track)


@router.post("/{song_id}/align_vocal_offset")
async def align_vocal_offset(song_id: str, cid: str = Depends(character)):
    def _run():
        from backend.avatar.song_mouth import ensure_mouth_cache, estimate_vocal_offset_ms
        with song_store.stream_audio(cid, song_id, "full") as full_path, \
             song_store.stream_audio(cid, song_id, "vocal") as vocal_path:
            offset_ms, confidence = estimate_vocal_offset_ms(full_path, vocal_path)
        updated = song_store.update_song(cid, song_id, {"vocal_offset_ms": offset_ms})
        ensure_mouth_cache(cid, song_id, "vocal")
        return {**updated, "confidence": confidence}

    with errors():
        return await run_in_threadpool(_run)


@router.post("/{song_id}/vocal")
async def vocal(request: Request, song_id: str, cid: str = Depends(character)):
    form = await _parse_bounded_multipart(request, bgm_store.MAX_AUDIO_BYTES + 64 * 1024, "人声音频最大为 80 MB", max_fields=1)
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(400, "请选择人声文件")
        with errors():
            return await run_in_threadpool(song_store.install_vocal, cid, song_id, file.filename or "", file.file, clip_seconds())
    finally:
        await form.close()


@router.post("/{song_id}/lrc")
async def lrc(request: Request, song_id: str, cid: str = Depends(character)):
    form = await _parse_bounded_multipart(request, 512 * 1024 + 64 * 1024, "歌词文件最大为 512 KB", max_fields=1)
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(400, "请选择歌词文件")
        raw = file.file.read(512 * 1024 + 1)
        with errors():
            return await run_in_threadpool(song_store.import_lyrics_bytes, cid, song_id, raw, backup=True)
    finally:
        await form.close()


class LyricsEditRequest(BaseModel):
    text: str
    align: bool = False
    prefer_cpu: bool = False
    pause_tts_for_gpu: bool | None = None
    audio_source: Literal["auto", "vocal", "full"] = "auto"


class LyricsStageRequest(BaseModel):
    prefer_cpu: bool = False
    pause_tts_for_gpu: bool | None = None
    audio_source: Literal["auto", "vocal", "full"] = "auto"


@router.post("/{song_id}/lyrics/edit")
def edit_lyrics(request: Request, song_id: str, body: LyricsEditRequest, cid: str = Depends(character)):
    with errors():
        parsed = song_store.parse_lrc(body.text)
        if parsed and not body.align:
            entry = song_store.set_lyrics(cid, song_id, body.text.encode("utf-8"), source="edited", backup=True)
            return {"song": entry, "queued_align": False}
        if parsed:
            entry = song_store.set_lyrics(cid, song_id, body.text.encode("utf-8"), source="edited", backup=True)
        else:
            song_store.save_plain_lyrics_draft(cid, song_id, body.text)
            entry = song_store.get_song(cid, song_id)
        if body.align:
            status = request.app.state.vocal_separator.enqueue_lyrics(
                cid,
                song_id,
                "align",
                prefer_cpu=body.prefer_cpu,
                pause_tts_for_gpu=body.pause_tts_for_gpu,
                audio_source=body.audio_source,
            )
            return {"song": entry, "queued_align": True, "status": status}
        return {"song": entry, "queued_align": False}


@router.post("/{song_id}/lyrics/restore")
def restore_lyrics(song_id: str, cid: str = Depends(character)):
    with errors():
        return song_store.restore_lyrics_backup(cid, song_id)


@router.post("/{song_id}/transcribe")
def transcribe_song(request: Request, song_id: str, body: LyricsStageRequest | None = None, cid: str = Depends(character)):
    with errors():
        return request.app.state.vocal_separator.enqueue_lyrics(
            cid,
            song_id,
            "transcribe",
            prefer_cpu=bool(body and body.prefer_cpu),
            pause_tts_for_gpu=body.pause_tts_for_gpu if body else None,
            audio_source=body.audio_source if body else "auto",
        )


@router.post("/{song_id}/align")
def align_song(request: Request, song_id: str, body: LyricsStageRequest | None = None, cid: str = Depends(character)):
    with errors():
        return request.app.state.vocal_separator.enqueue_lyrics(
            cid,
            song_id,
            "align",
            prefer_cpu=bool(body and body.prefer_cpu),
            pause_tts_for_gpu=body.pause_tts_for_gpu if body else None,
            audio_source=body.audio_source if body else "auto",
        )


@router.get("/{song_id}/lyrics")
def lyrics(song_id: str, cid: str = Depends(character)):
    with errors():
        item = song_store.get_song(cid, song_id)
        return {
            "lyrics": song_store.lyrics(cid, song_id),
            "clip_lines": song_store.song_lines(item),
            "raw_text": song_store.read_raw_lyrics(cid, song_id),
            "lyrics_mode": item.get("lyrics_mode", "none"),
            "has_backup": song_store.has_lyrics_backup(cid, song_id),
        }


def stream(request: Request, song_id: str, track: Literal["full", "vocal", "vocal_raw", "instrumental"], cid: str = Depends(character)):
    with errors(), song_store.stream_audio(cid, song_id, track) as path:
        with audio_for_stream(path, remote=bool(request.scope.get("tavern_remote_listener"))) as served:
            yield served


@router.get("/{song_id}/audio/{track}")
async def audio(served=Depends(stream)):
    return FileResponse(
        served,
        media_type=MEDIA_TYPES.get(served.suffix.lower(), "audio/mpeg"),
        headers={"Cache-Control": "no-cache"},
    )
