# -*- coding: utf-8 -*-
"""语音情绪配方、单句/双句过渡 A/B 对比试听、Soundboard 音效与线下 ASR 入口路由（0 SQL）。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path
from backend.core.async_limits import disconnect_event, timeout
from backend.core.character_pack import resolve_pack_emotions_file, resolve_pack_reference, resolve_pack_soundboard_dir
from backend.core.local_data import LocalDataError
from backend.core.config_manager import load_user_config, update_user_config
from backend.core.paths import APP_ROOT
from backend.core.performance import can_preload_asr
from backend.core.security import read_bounded_body, redact_text
from backend.routes.assets import EditablePack, ReadPack
from backend.routes.system import get_health
from backend.voice.factory import create_tts_engine, resolve_requested_engine
from backend.voice.speech_pipeline import SpeechPipeline
from typing import Literal, Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.core.asset_store import reset_asset_override
from backend.services.runtime import AppRuntime, public_voice_state
from backend.services.voice_service import PreviewSaveError, audition_emotion_transition_ab, audition_single_emotion
from backend.voice.emotion_registry import (
    pack_recipes,
    read_recipes_file,
    save_emotion_recipes_override,
)

router = APIRouter(prefix="/api", tags=["voice"])


def _rt(request: Request) -> AppRuntime:
    return request.app.state.rt


class PlaybackPresenceReq(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    client: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    sequence: int = Field(ge=1, le=2**53 - 1)
    active: bool


@router.post("/voice/playback-presence")
async def playback_presence(request: Request, body: PlaybackPresenceReq) -> dict[str, bool]:
    device = request.scope.get("tavern_remote_device")
    device_id = device.get("id") if isinstance(device, dict) else getattr(device, "id", None)
    _rt(request).playback_presence.report(str(device_id or ""), body.client, body.sequence, body.active)
    return {"ok": True}


class EmotionPatchReq(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    label: Optional[str] = None
    anchor_alpha: Optional[float] = None
    default_speed: Optional[float] = None
    temperature: Optional[float] = None
    top_k: Optional[int] = None
    top_p: Optional[float] = None
    target_dbfs: Optional[float] = None
    default_pause_ms: Optional[int] = None
    description: Optional[str] = None


class EmotionAuditionReq(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    emotion_id: str = "default_warm"
    text: Optional[str] = None
    anchor_alpha: Optional[float] = None
    speed: Optional[float] = None


class EmotionTransitionAuditionReq(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    first_emotion_id: str = "excited_hype"
    second_emotion_id: str = "soft_empathy"
    first_text: str = "哇，刚才那局翻盘简直太帅了！"
    second_text: str = "不过你昨晚没睡好吧，打完这局就早点休息。"
    smoothing: Optional[float] = None


@router.get("/emotions")
def get_emotions(pack: ReadPack) -> Dict[str, Any]:
    return {**pack_recipes(pack)[0], "pack_id": pack.id}


@router.put("/emotions/{emotion_id}")
def update_emotion(request: Request, emotion_id: str, body: EmotionPatchReq, pack: EditablePack) -> Dict[str, Any]:
    rt = _rt(request)
    raw, _ = pack_recipes(pack)
    if raw.get("recipe_error"):
        raise HTTPException(409, "情绪配方无法读取，已保留原文件。请先恢复配方。")
    raw.pop("has_override", None)
    found = next((item for item in raw.get("presets", []) if item.get("id") == emotion_id), None)
    if not found:
        raise HTTPException(status_code=404, detail="情绪预设不存在")

    for k in ("label", "anchor_alpha", "default_speed", "temperature", "top_k", "top_p", "target_dbfs", "default_pause_ms", "description"):
        val = getattr(body, k)
        if val is not None:
            if k == "anchor_alpha":
                val = round(max(0.0, min(1.0, float(val))), 2)
            elif k == "default_speed":
                val = round(max(0.75, min(1.30, float(val))), 2)
            found[k] = val

    save_emotion_recipes_override(raw, pack)
    rt.reload_recipes()
    return {"preset": found, "has_override": True}


@router.post("/emotions/reset_override")
def reset_emotion_override(request: Request, pack: EditablePack) -> Dict[str, Any]:
    rt = _rt(request)
    previous = get_emotions(pack)
    if not previous["has_override"] and not previous.get("recipe_error"):
        return previous
    base = resolve_pack_emotions_file(pack)
    try:
        if not base.is_file():
            raise LocalDataError("默认配方不存在")
        read_recipes_file(base)
    except (OSError, LocalDataError):
        raise HTTPException(409, "默认情绪配方无法读取，已保留现有配方。请检查角色包。") from None
    try:
        reset_asset_override("emotions", Path(pack.emotions_file).name, pack=pack,
                             keep_backup=bool(previous.get("recipe_error")))
    except OSError:
        raise HTTPException(503, "无法还原情绪配方，请检查文件的写入权限。") from None
    rt.reload_recipes()
    return get_emotions(pack)


async def _audition(request: Request, pack, render, **params):
    rt = _rt(request)
    engine = rt.tts_engine
    queued = None

    def stop_waiting():
        if queued is not None:
            queued.cancel()

    async def run(cancel):
        nonlocal queued
        if cancel.is_set():
            return Response(status_code=204)
        queued = asyncio.current_task()
        # The owner of this lock has to outlive the worker, including during
        # ASGI cancellation. Switching engines must never close one mid-sentence.
        async with rt.tts_switch_lock:
            queued = None
            if cancel.is_set():
                return Response(status_code=204)
            if rt.active_pack is not pack or (engine is not None and rt.tts_engine is not engine):
                raise HTTPException(409, "角色或语音引擎已切换，请重新试听。")
            if not rt.tts_ready or rt.tts_engine is None:
                raise HTTPException(503, "语音引擎还没就绪，请稍后试听。")
            try:
                result = await render(rt, cancel=cancel, **params)
            except Exception as exc:
                if cancel.is_set():
                    return Response(status_code=204)
                _LOGGER.warning("语音试听未完成 (%s)", type(exc).__name__)
                detail = str(exc) if isinstance(exc, PreviewSaveError) else "试听失败，请检查语音引擎和参考录音后重试。"
                raise HTTPException(503, detail) from exc
            if cancel.is_set():
                return Response(status_code=204)
            if "emotion_id" in result:
                result["emotion"] = result["emotion_id"]
            return result

    async with disconnect_event(request, on_disconnect=stop_waiting) as cancel:
        operation = asyncio.create_task(run(cancel))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            if cancel.is_set() and operation.cancelled():
                return Response(status_code=204)
            cancel.set()
            stop_waiting()
            await asyncio.shield(asyncio.gather(operation, return_exceptions=True))
            raise


@router.post("/emotions/audition")
async def audition_emotion(request: Request, body: EmotionAuditionReq, pack: ReadPack) -> Dict[str, Any]:
    sample = (pack.audition_sample_text if body.text is None else body.text).strip()
    if not sample:
        raise HTTPException(status_code=400, detail="试听文本不能为空")
    return await _audition(request, pack, audition_single_emotion, emotion_id=body.emotion_id,
                           text=sample, speed=body.speed, anchor_alpha=body.anchor_alpha)


@router.post("/emotions/audition_transition")
async def audition_emotion_transition(request: Request, body: EmotionTransitionAuditionReq, pack: ReadPack) -> Dict[str, Any]:
    if not body.first_text.strip() or not body.second_text.strip():
        raise HTTPException(status_code=400, detail="A/B 双句对比文本均不能为空")
    return await _audition(request, pack, audition_emotion_transition_ab,
                           first_emotion_id=body.first_emotion_id, second_emotion_id=body.second_emotion_id,
                           first_text=body.first_text.strip(), second_text=body.second_text.strip(),
                           smoothing=body.smoothing)


@router.get("/soundboard")
async def get_soundboard(request: Request, pack: ReadPack) -> Dict[str, Any]:
    rt = _rt(request)
    if rt.active_pack is not pack:
        raise HTTPException(409, "角色已切换，请刷新后再试。")
    return {"pack_id": pack.id, "clips": {k: [p.name for p in v] for k, v in rt.soundboard.items()}}


_MAX_ASR_AUDIO_BYTES = 12 * 1024 * 1024
_LOGGER = logging.getLogger(__name__)


@router.post("/voice/prepare-asr")
async def prepare_voice_asr(request: Request, standby: bool = False) -> dict[str, bool]:
    """Share the transcription lock. No audio, file name or microphone is needed."""
    rt = _rt(request)
    asr = rt.asr_engine
    async with rt.asr_lock:
        if getattr(rt, "shutting_down", False):
            raise HTTPException(503, "语音识别服务正在关闭")
        settings = (await asyncio.to_thread(load_user_config)).get("voice_settings", {})
        if not settings.get("asr_enabled", True) or asr is None:
            return {"ready": False}
        if standby and (not settings.get("asr_preload", True) or not can_preload_asr()):
            return {"ready": False}
        try:
            if not await asyncio.to_thread(asr.models_present):
                return {"ready": False}
            await asyncio.to_thread(asr.prepare, standby=standby)
        except Exception as exc:
            # The first real recording can still retry the regular lazy-load path.
            _LOGGER.info("跳过语音识别预热 (%s)", type(exc).__name__)
            return {"ready": False}
        return {"ready": True}


@router.post("/voice/asr")
async def transcribe_voice_asr(request: Request, filename: str = "voice.webm") -> Dict[str, Any]:
    """零显存纯 CPU 离线语音转写入口（支持 WebM/Opus/OGG/WAV/MP3/M4A 内存重采样为 16kHz mono）。"""
    rt = _rt(request)
    asr = getattr(rt, "asr_engine", None)
    epoch = getattr(rt, "asr_epoch", 0)

    def check_capture():
        if epoch != getattr(rt, "asr_epoch", 0) or not getattr(rt, "asr_enabled", True):
            raise HTTPException(409, "语音识别设置已更改，本次录音已取消。")

    # A single recognizer processes recordings serially. Queue before buffering
    # the audio, instead of tying up server threads waiting for its mutex.
    async with rt.asr_lock:
        if getattr(rt, "shutting_down", False):
            raise HTTPException(503, "语音识别服务正在关闭")
        check_capture()
        settings = (await asyncio.to_thread(load_user_config)).get("voice_settings", {})
        if not settings.get("asr_enabled", True):
            raise HTTPException(409, "语音识别已关闭，可在通话设置中开启。")
        if asr is None or not await asyncio.to_thread(asr.models_present):
            raise HTTPException(status_code=503, detail="本地离线 FunASR 语音识别模型包尚未就绪")
        try:
            async with timeout(60):
                raw = await read_bounded_body(request, _MAX_ASR_AUDIO_BYTES, "录音文件过大（超过 12 MB 上限）")
        except TimeoutError as exc:
            raise HTTPException(408, "录音上传超时，请检查网络后重试。") from exc
        if len(raw) < 64:
            raise HTTPException(status_code=400, detail="上传音频数据为空或过短")
        check_capture()
        try:
            res = await asyncio.to_thread(asr.transcribe_bytes, raw)
        except ValueError as exc:
            raise HTTPException(400, "无法读取录音，请确认音频完整，时长在 0.12 到 65 秒之间。") from exc
        except TimeoutError as exc:
            raise HTTPException(504, "语音识别超时，请稍后重试或改用文字输入。") from exc
        except Exception as exc:
            if getattr(rt, "shutting_down", False):
                raise HTTPException(503, "语音识别服务正在关闭") from exc
            _LOGGER.warning("本地语音识别失败 (%s)", type(exc).__name__)
            raise HTTPException(500, "本地语音识别失败，请重试或改用文字输入。") from exc
        check_capture()
        return {"text": str(res.get("text") or ""), "duration_ms": int(res.get("duration_ms") or 0), "device": "cpu"}

class EngineRequest(BaseModel):
    engine: Literal["auto", "none", "cosyvoice3", "gsv"]


async def _finish_transition(coro):
    # Closing and warming run in worker threads. Each cancellation interrupts
    # one shield, so join the same task until the switch lock can safely move on.
    operation = asyncio.create_task(coro)
    cancelled = None
    while not operation.done():
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            break
    if cancelled is not None:
        if not operation.cancelled():
            raise cancelled from operation.exception()
        raise cancelled
    return operation.result()


async def replace_engine(rt, name, request=None):
    return await _finish_transition(_replace_engine(rt, name, request))


async def release_retiring_voice(rt: AppRuntime) -> list[str]:
    errors = []
    if rt.retiring_pipeline is not None:
        try:
            await asyncio.to_thread(rt.retiring_pipeline.stop)
            rt.retiring_pipeline = None
        except Exception as exc:
            errors.append(f"停止语音队列失败: {exc}")
    if rt.retiring_engine is not None:
        try:
            await asyncio.to_thread(rt.retiring_engine.close)
            rt.retiring_engine = None
        except Exception as exc:
            errors.append(f"关闭语音引擎失败: {exc}")
    return errors


async def _replace_engine(rt, name, request):
    async with rt.tts_switch_lock:
        if getattr(rt, "tts_paused_for_songs", False) and name != "none":
            raise HTTPException(409, "歌本任务正在使用显存，请在任务结束后再开启语音。")
        rt.voice_requested = name != "none"
        await change_engine_locked(rt, name, persist=True)
        if request is not None:
            if rt.shutting_down:
                raise HTTPException(503, "语音服务正在关闭")
            return {"ok": not rt.tts_error, "engine": getattr(rt.tts_engine, "engine_id", "none"),
                    "error": rt.tts_error, "health": await asyncio.to_thread(get_health, request)}


_FILTER_PRELOAD_GRACE_S = 2.0


async def _warmup_engine(rt: AppRuntime, engine) -> None:
    # The caller retains tts_switch_lock and owns cleanup. Allow shutdown to
    # signal the worker, then join both threads before closing the engine.
    rt.warming_engine = engine
    try:
        warmup = asyncio.create_task(asyncio.to_thread(
            engine.warmup, rt.recipes, anchor_id=rt.active_pack.default_emotion))

        async def preload_filters():
            # Leave startup I/O to the UI first. A fast engine can proceed
            # immediately, a slow one can still overlap a cold SciPy import.
            await asyncio.wait({warmup}, timeout=_FILTER_PRELOAD_GRACE_S)
            if getattr(rt, "shutting_down", False):
                return
            if warmup.done() and (warmup.cancelled() or warmup.exception() is not None):
                return
            await asyncio.to_thread(import_module, "scipy.signal")

        outcomes = await asyncio.gather(warmup, preload_filters(), return_exceptions=True)
    finally:
        rt.warming_engine = None
    if not getattr(rt, "shutting_down", False):
        for result in outcomes:
            if isinstance(result, BaseException):
                raise result


async def change_engine_locked(rt, name, *, persist) -> bool:
    await _finish_transition(_change_engine(rt, name, persist=persist))
    return not (rt.tts_error or rt.retiring_engine is not None or rt.retiring_pipeline is not None
                or getattr(rt, "shutting_down", False))


async def _change_engine(rt, name, *, persist):
    # Don't split a call's turn reservation from its durable playback receipt.
    # Release admission before any blocking worker shutdown or warmup.
    async with getattr(rt, "turn_admission", nullcontext()):
        rt.tts_loading = True
        rt.tts_ready = False
        rt.tts_error = ""
        listeners = rt.guard.stop_voice()
    if rt.pipeline is not None or listeners:
        rt.broker.broadcast({"type": "speech_stopped"})
    if rt.tts_engine is not None:
        rt.retiring_engine = rt.tts_engine
    if rt.pipeline is not None:
        rt.retiring_pipeline = rt.pipeline
    rt.tts_engine = rt.pipeline = None
    rt.broker.broadcast({"type": "voice_state", **public_voice_state(rt)})
    engine = pipeline = None
    try:
        errors = await release_retiring_voice(rt)
        for session, target in listeners:
            cuts = await asyncio.to_thread(rt.messages.close_listener, session, target.client, None, swipe_id=target.swipe_id)
            for cut in cuts:
                rt.broker.publish_threadsafe(session, cut)
        if errors:
            raise RuntimeError("；".join(errors))
        if getattr(rt, "shutting_down", False):
            return
        cfg = load_user_config()
        requested = name or resolve_requested_engine(cfg)
        if requested != "none":
            has_voice = bool(rt.recipes) and all(r.ref_wav_rel and resolve_pack_reference(
                rt.active_pack, r.ref_wav_rel).is_file() for r in rt.recipes.values())
            if has_voice:
                engine = await asyncio.to_thread(create_tts_engine, APP_ROOT, cfg, engine_override=name, active_pack=rt.active_pack)
            elif requested != "auto":
                raise FileNotFoundError("当前角色包缺少参考音，已切换到文字模式")
        if engine is not None and not getattr(rt, "shutting_down", False):
            await _warmup_engine(rt, engine)
        # Exit can race both the factory and a successful last reply.
        if getattr(rt, "shutting_down", False):
            if engine is not None:
                rt.retiring_engine = engine
                rt.tts_error = redact_text("；".join(await release_retiring_voice(rt)))
            return
        if engine is not None:
            pipeline = SpeechPipeline(engine, rt.recipes, rt.db, rt.broker, rt.guard, hotwords=rt.hotwords,
                                      soundboard=rt.soundboard, soundboard_dir=resolve_pack_soundboard_dir(rt.active_pack),
                                      on_tts_yield_gpu=getattr(rt, "on_tts_yield_gpu", None))
            pipeline.expression_profile = getattr(rt, "active_expression_profile", None)
            pipeline.start()
        if persist and name is not None:
            update_user_config({"voice_settings": {"tts_engine": name}})
        rt.tts_engine, rt.pipeline = engine, pipeline
        rt.tts_ready = engine is not None
    except Exception as exc:
        errors = [str(exc) or type(exc).__name__]
        if pipeline is not None or engine is not None:
            rt.retiring_pipeline, rt.retiring_engine = pipeline, engine
            errors.extend(await release_retiring_voice(rt))
        rt.tts_error = redact_text("；".join(errors))
    finally:
        rt.tts_loading = False
        rt.broker.broadcast({"type": "voice_state", **public_voice_state(rt)})


@router.post("/voice/engine")
async def switch_engine(payload: EngineRequest, request: Request):
    return await replace_engine(_rt(request), payload.engine, request)
