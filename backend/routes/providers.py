# -*- coding: utf-8 -*-
"""AI 模型渠道池、远端模型清单同步与连通测试路由（脱敏保存，0 SQL）。"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import time
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.core.async_limits import disconnect_event, timeout
from backend.core.config_manager import (
    _CONFIG_LOCK, ProvidersRevisionConflict, current_providers_revision, load_user_config,
    mutate_user_config, provider_settings_for_storage, update_providers_atomic,
)
from backend.core.model_selection import ModelSelectionError
from backend.core.security import (
    get_profile_api_key, public_settings, redact_text, url_origin,
    validate_api_key, validate_providers, validate_public_settings,
)
# Keep the legacy module export. HTTP writes use the config/key transaction below.
from backend.core.security import set_profile_api_key as set_profile_api_key
from backend.llm.base import GenerationParams
from backend.llm.failures import model_failure
from backend.llm.generation import resolve_generation
from backend.llm.registry import (
    PROVIDER_TEMPLATES, UnsupportedProtocolError, fetch_remote_models, provider_protocol, require_protocol,
    sanitize_catalogue,
)
from backend.llm.vendors import resolve_dialect_id, resolve_vendor_id
from backend.services.connection_resolver import (
    add_provider_capabilities, get_llm_adapter, resolve_connection_from_config,
)

router = APIRouter(prefix="/api", tags=["providers"])
_TEST_TIMEOUT_S = 20.0
# Only the newest request may commit. Otherwise an earlier remote label can
# be mistaken for a local rename by a second refresh already in flight.
_FETCH_SEQ: dict[str, int] = {}


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 12:
        return "••••"
    return f"••••{key[-4:]}"


class ProviderUpsertReq(BaseModel):
    id: str
    template: str = "custom"
    name: str
    protocol: str = "openai_compat"
    base_url: str
    enabled: bool = True
    requires_key: bool = True
    vendor: Optional[str] = None
    vendor_dialect: Optional[str] = None
    models: Optional[List[Dict[str, Any]]] = None
    model_changes: Optional[List[Dict[str, Any]]] = None
    remove_model_ids: Optional[List[str]] = None
    expected_revision: Optional[str] = None
    api_key: Optional[str] = None


class ProviderTestReq(BaseModel):
    model_id: Optional[str] = None
    mode: Literal["quick", "configured"] = "quick"


class ProfileUpsertReq(BaseModel):
    id: str
    name: str
    provider_type: str = "openai_compat"
    base_url: str
    model_id: str
    timeout_s: float = 90.0
    proxy_url: Optional[str] = None
    supports_stream_usage: bool = True
    supports_system_role: bool = True
    strip_history_reasoning: bool = True
    thinking_mode: str = "auto"
    extra_headers: Dict[str, str] = {}
    extra_body: Dict[str, Any] = {}
    api_key: Optional[str] = None


@router.get("/providers/templates")
def get_provider_templates() -> Dict[str, Any]:
    return {"templates": PROVIDER_TEMPLATES}


def _provider_snapshot(cfg: dict) -> dict:
    providers = public_settings(cfg.get("providers", []))
    add_provider_capabilities(providers)
    for prov in providers:
        key = get_profile_api_key(prov["id"], base_url=prov.get("base_url", ""))
        prov.update(has_api_key=bool(key), key_hint=_mask_key(key))
    return {
        "active_provider_id": cfg.get("active_provider_id", "deepseek"),
        "active_model_id": cfg.get("active_model_id", "deepseek-flash"),
        "summarizer_provider_id": cfg.get("summarizer_provider_id", "deepseek"),
        "summarizer_model_id": cfg.get("summarizer_model_id", "deepseek-flash"),
        "providers": providers,
        "revision": current_providers_revision(cfg),
        "vision_settings": public_settings(cfg.get("vision_settings", {})),
    }


@router.get("/providers")
def list_providers() -> Dict[str, Any]:
    return _provider_snapshot(load_user_config())


def _edited_models(old: dict, body: ProviderUpsertReq) -> list[dict]:
    rows = old.get("models", [])
    if "models" in body.model_fields_set and body.models is not None:
        rows = body.models
    models = {}
    for row in rows:
        mid = row.get("id")
        if not isinstance(mid, str) or not mid.strip() or mid in models:
            raise ValueError("请检查模型列表和模型标识。")
        models[mid] = row
    for change in body.model_changes or []:
        mid = change.get("id")
        if not isinstance(mid, str) or not mid.strip():
            raise ValueError("增量修改必须指定模型标识。")
        model = {**models.get(mid, {"name": mid, "enabled": True, "thinking_mode": "auto"}), **change}
        for key in ("context_window_override", "vision_override"):
            if key in change and change[key] is None:
                model.pop(key, None)
                if key == "vision_override":
                    # Legacy switches also count as an explicit user choice.
                    model.pop("supports_vision", None)
        models[mid] = model
    for mid in body.remove_model_ids or []:
        models.pop(mid, None)
    return list(models.values())


def _save_providers(mutator, expected_revision, provider_key=None):
    try:
        cfg, _ = update_providers_atomic(mutator, expected_revision=expected_revision, provider_key=provider_key)
    except ProvidersRevisionConflict as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc), "revision": exc.revision})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _provider_snapshot(cfg)


def _key_input(raw: Optional[str]) -> str:
    try:
        validate_api_key(raw or "")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return (raw or "").strip(" ")


@router.post("/providers")
def upsert_provider(body: ProviderUpsertReq) -> Dict[str, Any]:
    key = _key_input(body.api_key)
    url = body.base_url.strip()
    if key and not url:
        raise HTTPException(400, "填写服务地址后才能保存密钥。")

    def _mutate(cfg: Dict[str, Any]) -> None:
        providers = cfg["providers"]
        old = next((p for p in providers if p["id"] == body.id), None)
        fields = body.model_dump(exclude_unset=old is not None, exclude_none=True, exclude={
            "api_key", "models", "model_changes", "remove_model_ids", "expected_revision",
        })
        # Preserve advanced options for the same destination only. A partial
        # update must not reset the protocol or re-enable a disabled provider.
        same = old and url_origin(old.get("base_url")) == url_origin(url)
        if old and not same:
            fields = {**{k: old[k] for k in ("template", "protocol", "vendor", "vendor_dialect", "enabled",
                                              "requires_key") if k in old}, **fields}
        provider = {**(old if same else {}), **fields, "base_url": url, "models": _edited_models(old or {}, body)}
        if "vendor_dialect" in body.model_fields_set and body.vendor_dialect is None:
            provider.pop("vendor_dialect", None)
        require_protocol(provider_protocol(provider))
        validate_public_settings(provider)
        validate_providers([provider])
        clean, = provider_settings_for_storage([provider])
        if old is None:
            providers.append(clean)
        else:
            providers[providers.index(old)] = clean

    return _save_providers(_mutate, body.expected_revision, (body.id, key) if key else None)


@router.delete("/providers/{provider_id}")
def delete_provider(provider_id: str, expected_revision: Optional[str] = None) -> Dict[str, Any]:
    def _mutate(cfg: Dict[str, Any]) -> None:
        providers = [p for p in cfg["providers"] if p.get("id") != provider_id]
        if not providers:
            raise HTTPException(status_code=400, detail="至少保留一个模型渠道")
        cfg["providers"] = providers
        # Never reroute a pinned conversation or summary to another service.
        vision = cfg.get("vision_settings") or {}
        if vision.get("vision_provider_id") == provider_id:
            vision.update(vision_provider_id="", vision_model_id="")

    return _save_providers(_mutate, expected_revision)


def _fetch_source(provider_id: str) -> tuple[dict, str, int]:
    with _CONFIG_LOCK:
        cfg = load_user_config()
        provider = next((p for p in cfg["providers"] if p["id"] == provider_id), None)
        if not provider:
            raise HTTPException(404, "模型渠道不存在")
        api_key = get_profile_api_key(provider_id, base_url=provider.get("base_url", ""))
        sequence = _FETCH_SEQ.get(provider_id, 0) + 1
        _FETCH_SEQ[provider_id] = sequence
        return provider, api_key, sequence


def _catalogue_identity(provider: dict) -> tuple:
    return (provider.get("base_url"), provider_protocol(provider), provider.get("proxy_url"),
            resolve_vendor_id(provider), resolve_dialect_id(provider), provider.get("vendor_dialect"),
            provider.get("key_revision", 0))


def _merge_catalogue(existing: list[dict], fetched: list[dict], original_names: dict[str, str | None]) -> list[dict]:
    remaining = {model["id"]: model for model in existing}
    removed_during_fetch = original_names.keys() - remaining.keys()
    merged = []
    for fresh in fetched:
        if fresh["id"] in removed_during_fetch:
            continue
        old = remaining.pop(fresh["id"], {})
        remote_name = fresh.get("name") or fresh["id"]
        model = {**old, **fresh, "remote_name": remote_name, "name": remote_name}
        # Keep the last sanitized remote label even while displaying a local alias.
        if old.get("name") and old["name"] != old.get("remote_name", original_names.get(fresh["id"])):
            model["name"] = old["name"]
        # The flat window is only a compatibility view of a remote declaration.
        # Keeping a second copy would revive stale metadata on a later refresh.
        if "context_window" in fresh.get("remote_capabilities", {}):
            model.pop("context_window", None)
        for field in ("context_window_override", "vision_override", "enabled", "thinking_mode", "reasoning_effort"):
            if field in old:
                model[field] = old[field]
        merged.append(model)
    merged.extend(remaining.values())
    return merged


@router.post("/providers/{provider_id}/fetch_models")
async def fetch_provider_models_route(provider_id: str) -> Dict[str, Any]:
    provider, api_key, sequence = await asyncio.to_thread(_fetch_source, provider_id)
    identity = _catalogue_identity(provider)
    original_names = {model["id"]: model.get("name") for model in provider.get("models", [])}
    try:
        fetched = await fetch_remote_models(
            protocol=provider_protocol(provider),
            base_url=provider.get("base_url", ""),
            api_key=api_key,
            proxy_url=provider.get("proxy_url"),
            vendor=resolve_vendor_id(provider),
        )
        # Check the storage boundary even for alternative catalogue implementations.
        fetched = await asyncio.to_thread(sanitize_catalogue, fetched, api_key)
    except UnsupportedProtocolError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(400, model_failure(exc).detail) from None

    def _merge_models(cfg: dict) -> None:
        # mutate_user_config holds the same lock used to allocate the sequence.
        if _FETCH_SEQ.get(provider_id) != sequence:
            raise HTTPException(409, "已有更新的模型列表请求，请刷新后重试。")
        latest = next((p for p in cfg["providers"] if p["id"] == provider_id), None)
        if (not latest or _catalogue_identity(latest) != identity
                or get_profile_api_key(provider_id, base_url=latest.get("base_url", "")) != api_key):
            raise HTTPException(409, "读取期间模型服务已更改，请重新获取模型。")
        latest["models"] = _merge_catalogue(latest.get("models", []), fetched, original_names)

    cfg, _ = await asyncio.to_thread(mutate_user_config, _merge_models)
    snapshot = await asyncio.to_thread(_provider_snapshot, cfg)
    models = next(p["models"] for p in snapshot["providers"] if p["id"] == provider_id)
    return {**snapshot, "models": models, "fetched_count": len(fetched)}


@router.post("/providers/{provider_id}/test")
async def test_provider_connection(
    provider_id: str, body: Optional[ProviderTestReq] = None, request: Request = None,
) -> Dict[str, Any]:
    body = body or ProviderTestReq()
    started = time.perf_counter()
    model_id = body.model_id or ""

    async def probe() -> dict:
        nonlocal model_id
        cfg = await asyncio.to_thread(load_user_config)
        _, profile = resolve_connection_from_config(cfg, provider_id=provider_id, model_id=model_id or None)
        model_id = profile.model_id
        api_key = await asyncio.to_thread(get_profile_api_key, profile.id, base_url=profile.base_url)
        adapter = get_llm_adapter(profile.provider_type)
        quick = body.mode == "quick"
        purpose = "test_quick" if quick else "test_configured"
        params = GenerationParams(temperature=0.1, max_tokens=200 if quick else 300,
                                  soft_content_char_limit=120, purpose=purpose)
        params.resolved = resolve_generation(profile, params, purpose=purpose)
        res = await adapter.complete_once(
            profile, api_key, [{"role": "user", "content": "请只回复：连接成功"}], params,
        )
        reply = res.get("content")
        if not isinstance(reply, str) or not any(ch.isprintable() and not ch.isspace() for ch in reply):
            raise ValueError("empty")
        return {"ok": True, "reply": redact_text(reply.strip(), (api_key,))[:60], "usage": res.get("usage", {})}

    client_gone = False

    def cancel_probe() -> None:
        nonlocal client_gone
        client_gone = True
        task.cancel()

    try:
        async with timeout(_TEST_TIMEOUT_S):
            task = asyncio.create_task(probe())
            watch = disconnect_event(request, on_disconnect=cancel_probe) if request is not None else nullcontext()
            async with watch:
                # Await the task directly so cancellation also awaits stream cleanup.
                result = await task
    except asyncio.CancelledError:
        if client_gone:
            raise HTTPException(499, "客户端已断开连接。") from None
        raise
    except UnsupportedProtocolError as exc:
        result = {"ok": False, "code": "unsupported_protocol", "error": str(exc), "notice": str(exc)}
    except ModelSelectionError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        failure = model_failure(exc)
        result = {"ok": False, "error": failure.detail, "notice": failure.notice, "code": failure.code}
    return {**result, "model_id": model_id, "mode": body.mode, "latency_ms": int((time.perf_counter() - started) * 1000)}


@router.get("/profiles")
def list_profiles() -> Dict[str, Any]:
    cfg = public_settings(load_user_config())
    out = []
    for prov in cfg.get("providers") or []:
        pid = str(prov.get("id", ""))
        key = get_profile_api_key(pid)
        for mod in prov.get("models") or []:
            out.append(
                {
                    "id": f"{pid}::{mod['id']}",
                    "name": f"{prov.get('name')} · {mod.get('name', mod['id'])}",
                    "provider_type": provider_protocol(prov),
                    "base_url": prov.get("base_url", ""),
                    "model_id": mod["id"],
                    "has_api_key": bool(key),
                    "key_hint": _mask_key(key),
                }
            )
    return {
        "active_profile_id": f"{cfg.get('active_provider_id', 'deepseek')}::{cfg.get('active_model_id', 'deepseek-flash')}",
        "profiles": out,
    }


@router.post("/profiles")
def upsert_profile(body: ProfileUpsertReq) -> Dict[str, Any]:
    pid = body.id.split("::", 1)[0] if "::" in body.id else ("deepseek" if body.id == "deepseek-official" else body.id)
    key = _key_input(body.api_key)
    if key:
        def check_origin(cfg: dict) -> None:
            entry = next((p for p in cfg["providers"] if p["id"] == pid), None)
            if not entry:
                raise HTTPException(404, "模型渠道不存在")
            if not url_origin(body.base_url)[0] or url_origin(entry.get("base_url")) != url_origin(body.base_url):
                raise HTTPException(409, "模型服务地址已更改，请刷新后保存。")
        mutate_user_config(check_origin, provider_key=(pid, key))
    return list_profiles()


@router.delete("/profiles/{profile_id}")
def delete_profile(profile_id: str) -> Dict[str, Any]:
    return list_profiles()


@router.post("/profiles/{profile_id}/test")
async def test_profile_connection(profile_id: str, request: Request = None) -> Dict[str, Any]:
    pid, mid = profile_id.split("::", 1) if "::" in profile_id else (profile_id, "")
    return await test_provider_connection(pid, ProviderTestReq(model_id=mid), request)
