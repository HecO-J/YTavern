# -*- coding: utf-8 -*-
"""系统健康检查、配置读写、模型协议能力与附件解析能力路由（0 SQL）。"""
from __future__ import annotations

import asyncio
import os
import secrets
import threading
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from backend.attachments.registry import get_attachment_registry
from backend.core.config_defaults import DEFAULT_CONFIG, DEFAULT_PROVIDERS
from backend.core.config_manager import (
    _CONFIG_LOCK, CharacterChangedError, ProvidersRevisionConflict, check_providers_revision,
    current_providers_revision, load_user_config,
    provider_settings_for_storage, update_provider_metadata, update_user_config,
)
from backend.core.local_data import LocalDataError
from backend.core.model_selection import ModelSelectionError, select_provider_model
from backend.core.security import load_secrets, provider_has_key, public_settings, validate_providers, validate_public_settings
from backend.core.instance import instance_id
from backend.core.performance import probe_nvidia_vram
from backend.core.paths import APP_ROOT, USER_DATA_DIR, is_ascii_path, resolve_asr_models_dir, resolve_embedding_model_dir
from backend.llm.registry import list_protocol_specs, provider_protocol, require_protocol
from backend.remote.auth import remote_settings_view
from backend.services.connection_resolver import add_provider_capabilities
from backend.services.runtime import AppRuntime, public_voice_state
from backend.core.paths import resolve_stage_player_exe
from backend.voice.factory import probe_tts_engines, resolve_requested_engine
from backend.voice.funasr_cpu_asr import is_asr_dependencies_installed

router = APIRouter(prefix="/api", tags=["system"])


def _rt(request: Request) -> AppRuntime:
    return request.app.state.rt


def _remote(request: Request) -> bool:
    return bool(request.scope.get("tavern_remote_listener") or request.scope.get("tavern_remote_device") is not None)


def _config_view(request: Request, cfg: dict) -> dict:
    view = public_settings(cfg)
    view["providers_revision"] = current_providers_revision(cfg)
    add_provider_capabilities(view.get("providers", []))
    if _remote(request):
        device = request.scope.get("tavern_remote_device")
        view = remote_settings_view(view, full_control=getattr(device, "permission", "") == "full_control")
    return view


@router.post("/system/shutdown")
async def shutdown(request: Request) -> dict:
    state = request.app.state
    token = getattr(state, "shutdown_token", "")
    supplied = request.headers.get("X-YTavern-Shutdown-Token", request.headers.get("X-YousaTavern-Shutdown-Token", ""))
    if (not request.client or request.client.host not in ("127.0.0.1", "::1")
            or not token or not secrets.compare_digest(token.encode(), supplied.encode())):
        raise HTTPException(status_code=403, detail="仅允许启动此服务的本地桌面实例退出")
    state.shutdown_token = ""
    state.request_shutdown()
    return {"ok": True, "pid": os.getpid()}


class HardwareProbes:
    """Share expensive machine probes across tabs. Engine/remote state stays live."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._expires = 0.0
        self._vram = (False, 0, 0)

    def vram(self) -> tuple[bool, int, int]:
        with self._lock:
            if time.monotonic() >= self._expires:
                self._vram = probe_nvidia_vram()
                self._expires = time.monotonic() + 2
            return self._vram


@router.get("/health")
def get_health(request: Request, startup: bool = False) -> Dict[str, Any]:
    rt = _rt(request)
    manager = getattr(rt, "plugin_manager", None)
    cfg = load_user_config()
    remote_mgr = getattr(request.app.state, "remote_manager", None)
    rm_status = remote_mgr.connection_status() if remote_mgr is not None else {}
    status = {
        "status": "ok",
        "instance_id": instance_id(APP_ROOT, USER_DATA_DIR),
        "tts_requested_engine": resolve_requested_engine(cfg),
        "safe_mode": bool(manager and manager.registry.is_safe_mode()),
        "remote_enabled": bool(rm_status.get("enabled", False)),
        "remote_listener_running": bool(rm_status.get("listener_running", False)),
        "remote_port": rm_status.get("listener_port"),
        "remote_device_count": int(rm_status.get("device_count", 0)),
        "proactive_backend_managed": bool(rm_status.get("proactive_backend_managed", False)),
    }
    if startup:
        voice = public_voice_state(rt)
        return {**status, "tts_ready": voice["ready"], "tts_engine": voice["engine"]}

    cuda_ok, vram_free_mb, vram_total_mb = request.app.state.hardware_probes.vram()

    emb_dir = resolve_embedding_model_dir()
    asr_eng = getattr(rt, "asr_engine", None)
    asr_installed = asr_eng.dependencies_present() if asr_eng is not None else is_asr_dependencies_installed()
    asr_ready = asr_installed and (
        asr_eng.models_present() if asr_eng is not None else resolve_asr_models_dir() is not None
    )
    engines = probe_tts_engines(APP_ROOT, cfg, rt.active_pack)
    gsv_detected = bool(engines.get("gsv", {}).get("root_dir"))
    # Warmup may complete during any hardware or file probe. Read voice fields
    # together so the UI never stops polling on a stale "not ready" result.
    voice = public_voice_state(rt)
    tts_error = rt.tts_error
    if _remote(request):
        engines = {key: {k: v for k, v in engine.items() if not k.endswith(("_dir", "_path", "_root"))}
                   for key, engine in engines.items()}
        if tts_error:
            tts_error = "语音启动失败，请在电脑上检查语音引擎。"
    return {
        **status,
        "tts_engines": engines,
        "stage_player_ready": resolve_stage_player_exe() is not None,
        "active_character_id": rt.active_pack.id,
        "tts_ready": voice["ready"],
        "tts_engine": voice["engine"],
        "tts_loading": voice["loading"],
        "tts_lora_available": voice["lora_available"],
        "tts_error": tts_error,
        "asr_ready": asr_ready,
        "asr_installed": asr_installed,
        "embedding_ready": rt.memory.embedder.is_ready(),
        "embedding_model_present": emb_dir is not None,
        "cuda_available": cuda_ok,
        "vram_free_mb": vram_free_mb,
        "vram_total_mb": vram_total_mb,
        "is_ascii_path": is_ascii_path(),
        "gsv_detected": gsv_detected,
        "emotion_count": len(rt.recipes),
        "data_readonly_overlay": True,
        "enabled_plugin_count": sum(p["enabled"] for p in manager.list_plugins()["plugins"]) if manager else 0,
    }


def _config_with_model_setup(request: Request, settings: dict) -> dict:
    cfg = _config_view(request, settings)
    cfg.pop("show_model_setup", None)
    local = not _remote(request)
    if not local and request.method != "GET":
        return cfg
    try:
        keys = load_secrets()
        has_keys = any(entry.get("api_key") for group in ("providers", "profiles") for entry in keys[group].values())
        if local and not cfg.get("storage_warning"):
            for provider in cfg.get("providers", []):
                provider["has_api_key"] = has_keys and provider_has_key(provider, keys)
    except LocalDataError as exc:
        cfg.setdefault("storage_warning", str(exc))
        return cfg
    # Opening the app creates a database even if setup was interrupted. The UI
    # checks for a pristine conversation and remembers an explicit skip.
    if (local and not has_keys and not cfg.get("storage_warning") and settings.get("providers") == DEFAULT_PROVIDERS
            and all(settings.get(k) == DEFAULT_CONFIG[k] for k in ("active_provider_id", "active_model_id"))):
        cfg["show_model_setup"] = True
    return cfg


@router.get("/config")
def get_config(request: Request) -> Dict[str, Any]:
    return _config_with_model_setup(request, load_user_config())


def _validate_active_model(cfg: dict) -> None:
    if any(not isinstance(cfg.get(key), str) or not cfg[key].strip()
           for key in ("active_provider_id", "active_model_id")):
        raise ModelSelectionError()
    provider, model = select_provider_model(cfg)
    if provider.get("enabled", True) is not True or model.get("enabled", True) is not True:
        raise ModelSelectionError()
    require_protocol(provider_protocol(provider))


@router.patch("/config")
async def patch_config(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="配置载荷必须为 JSON 对象")
    if "remote_settings" in payload and _remote(request):
        raise HTTPException(status_code=403, detail="此操作仅限在电脑本机酒馆执行")
    if "update_settings" in payload and _remote(request):
        raise HTTPException(403, "更新设置只能在电脑本机修改。")
    changes: Dict[str, Any] = {}
    for k in (
        "active_provider_id",
        "active_model_id",
        "summarizer_provider_id",
        "summarizer_model_id",
        "active_preset_id",
        "active_theme_id",
    ):
        if k in payload:
            if not isinstance(payload[k], str):
                raise HTTPException(status_code=400, detail=f"配置项 {k} 必须为字符串")
            changes[k] = payload[k]
    if "quick_replies" in payload:
        if not isinstance(payload["quick_replies"], list):
            raise HTTPException(status_code=400, detail="quick_replies 必须为数组")
        changes["quick_replies"] = payload["quick_replies"]
    if "providers" in payload:
        if not isinstance(payload["providers"], list) or not all(isinstance(p, dict) for p in payload["providers"]):
            raise HTTPException(status_code=400, detail="providers 必须为对象数组")
        changes["providers"] = payload["providers"]
    for section in (
        "theme_settings",
        "voice_settings",
        "memory_settings",
        "bgm_settings",
        "vision_settings",
        "live_voice_settings",
        "singing_settings",
        "remote_settings",
        "update_settings",
    ):
        if section in payload:
            if not isinstance(payload[section], dict):
                raise HTTPException(status_code=400, detail=f"配置分组 {section} 必须为对象")
            changes[section] = payload[section].copy()
    for key, value in changes.get("update_settings", {}).items():
        if key == "channel":
            if value not in ("stable", "beta"):
                raise HTTPException(400, "更新渠道只能选择稳定版或测试版。")
        elif key not in ("auto_check_enabled", "auto_update_enabled") or not isinstance(value, bool):
            raise HTTPException(400, "请检查更新设置字段，开关必须为布尔值。")
    if "voice_settings" in changes:
        for readonly_key in ("tts_engine", "cosyvoice_runtime_dir", "gsv_root"):
            changes["voice_settings"].pop(readonly_key, None)
        if not isinstance(changes["voice_settings"].get("asr_enabled", True), bool):
            raise HTTPException(400, "语音识别开关必须为布尔值。")
    try:
        validate_public_settings(changes)
        if "providers" in changes:
            validate_providers(changes["providers"])
            for provider in changes["providers"]:
                require_protocol(provider_protocol(provider))
            changes["providers"] = provider_settings_for_storage(changes["providers"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    rt = getattr(request.app.state, "rt", None)
    loop = asyncio.get_running_loop()

    def publish_capture_state(enabled: bool) -> None:
        rt.asr_enabled = enabled
        if not enabled:
            rt.asr_epoch += 1
        rt.broker.broadcast({"type": "asr_state", "asr_enabled": enabled, "asr_epoch": rt.asr_epoch})

    def save() -> dict:
        # The disk write survives a cancelled HTTP request. Enqueue the mic
        # notification in commit order before another tab can write again.
        with _CONFIG_LOCK:
            revision = payload.get("expected_revision", payload.get("providers_revision")) if "providers" in changes else None
            selecting = "active_provider_id" in changes or "active_model_id" in changes
            if revision is not None or selecting:
                current = load_user_config()
                check_providers_revision(current, revision)
            if selecting:
                # Validate both halves of a partial selection against the same
                # catalogue that will be saved. Unrelated edits may keep stale IDs.
                if "providers" in changes:
                    update_provider_metadata(current["providers"], changes["providers"])
                try:
                    _validate_active_model({**current, **changes})
                except ModelSelectionError as exc:
                    raise HTTPException(400, str(exc)) from exc
            saved = update_user_config(changes, expected_character_id=payload.get("expected_character_id"))
            updates = getattr(request.app.state, "updates", None)
            if updates is not None and "update_settings" in changes and not loop.is_closed():
                loop.call_soon_threadsafe(updates.configure, saved["update_settings"])
            if rt is not None and "asr_enabled" in changes.get("voice_settings", {}) and not loop.is_closed():
                loop.call_soon_threadsafe(publish_capture_state, saved["voice_settings"]["asr_enabled"])
            return saved

    try:
        updated = await asyncio.to_thread(save)
    except ProvidersRevisionConflict as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc), "revision": exc.revision})
    except CharacterChangedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(400, "设置的数值或格式不正确，请检查后重试。") from exc
    if "remote_settings" in changes:
        remote_mgr = getattr(request.app.state, "remote_manager", None)
        if remote_mgr is not None:
            await remote_mgr.apply_config(updated)
    return await asyncio.to_thread(_config_with_model_setup, request, updated)


@router.get("/llm/protocols")
def get_llm_protocols() -> Dict[str, Any]:
    return {"protocols": list_protocol_specs()}


@router.get("/attachments/capabilities")
def get_attachment_capabilities() -> Dict[str, Any]:
    return get_attachment_registry().get_capabilities()
