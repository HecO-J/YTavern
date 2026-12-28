# -*- coding: utf-8 -*-
"""AI 模型渠道池、远端模型清单同步与连通测试路由（脱敏保存，0 SQL）。"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.core.config_manager import _CONFIG_LOCK, load_user_config, mutate_user_config
from backend.core.security import (
    get_profile_api_key,
    public_settings,
    redact_text,
    set_profile_api_key,
    url_origin,
    validate_api_key,
    validate_providers,
    validate_public_settings,
)
from backend.llm.base import GenerationParams
from backend.core.model_selection import ModelSelectionError
from backend.llm.failures import model_failure
from backend.llm.registry import PROVIDER_TEMPLATES, fetch_remote_models
from backend.services.connection_resolver import (
    build_connection_profile,
    get_llm_adapter,
    resolve_connection_from_config,
)

router = APIRouter(prefix="/api", tags=["providers"])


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
    models: List[Dict[str, Any]] = []
    api_key: Optional[str] = None


class ProviderTestReq(BaseModel):
    model_id: str = ""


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


@router.get("/providers")
def list_providers() -> Dict[str, Any]:
    cfg = public_settings(load_user_config())
    out = []
    for prov in cfg.get("providers") or []:
        pid = str(prov.get("id", ""))
        key = get_profile_api_key(pid, base_url=prov.get("base_url", ""))
        out.append({**prov, "has_api_key": bool(key), "key_hint": _mask_key(key)})
    return {
        "active_provider_id": cfg.get("active_provider_id", "deepseek"),
        "active_model_id": cfg.get("active_model_id", "deepseek-flash"),
        "summarizer_provider_id": cfg.get("summarizer_provider_id", "deepseek"),
        "summarizer_model_id": cfg.get("summarizer_model_id", "deepseek-flash"),
        "providers": out,
    }


@router.post("/providers")
def upsert_provider(body: ProviderUpsertReq) -> Dict[str, Any]:
    pdata = body.model_dump(exclude={"api_key"})
    key = (body.api_key or "").strip()
    pdata["base_url"] = body.base_url.strip()
    try:
        validate_api_key(key)
        validate_public_settings(pdata)
        validate_providers([pdata])
        if key and not pdata["base_url"]:
            raise ValueError("填写服务地址后才能保存密钥。")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    def _mutate(cfg: Dict[str, Any]) -> None:
        providers: List[Dict[str, Any]] = list(cfg.get("providers") or [])
        idx = next((i for i, p in enumerate(providers) if p.get("id") == body.id), -1)
        if idx >= 0:
            old = providers[idx]
            # Do not lose advanced same-service options on a display-name change,
            # or carry custom headers and proxies over to a different destination.
            same = url_origin(old.get("base_url")) == url_origin(pdata["base_url"])
            providers[idx] = {**(old if same else {}), **pdata}
        else:
            providers.append(pdata)
        cfg["providers"] = providers

    mutate_user_config(_mutate, provider_key=(body.id, key) if key else None)
    return list_providers()


@router.delete("/providers/{provider_id}")
def delete_provider(provider_id: str) -> Dict[str, Any]:
    def _mutate(cfg: Dict[str, Any]) -> None:
        providers = [p for p in (cfg.get("providers") or []) if p.get("id") != provider_id]
        if not providers:
            raise HTTPException(status_code=400, detail="至少保留一个模型渠道")
        cfg["providers"] = providers
        # Keep the selected ids unavailable until the user chooses a new
        # destination. Never reroute conversation history to another service.
        vision = cfg.get("vision_settings") or {}
        if vision.get("vision_provider_id") == provider_id:
            vision.update(vision_provider_id="", vision_model_id="")

    mutate_user_config(_mutate)
    return list_providers()


@router.post("/providers/{provider_id}/fetch_models")
async def fetch_provider_models_route(provider_id: str) -> Dict[str, Any]:
    cfg = await asyncio.to_thread(load_user_config)
    prov = next((p for p in (cfg.get("providers") or []) if p.get("id") == provider_id), None)
    if not prov:
        raise HTTPException(status_code=404, detail="模型渠道不存在")
    api_key = await asyncio.to_thread(get_profile_api_key, provider_id, base_url=prov.get("base_url", ""))
    try:
        fetched = await fetch_remote_models(
            protocol=str(prov.get("protocol", "openai_compat")),
            base_url=str(prov.get("base_url", "")),
            api_key=api_key,
            proxy_url=prov.get("proxy_url"),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=model_failure(e).detail) from None

    def _merge_models(latest_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
        latest_prov = next((p for p in (latest_cfg.get("providers") or []) if p.get("id") == provider_id), None)
        if not latest_prov:
            raise HTTPException(status_code=404, detail="模型渠道已不存在")
        if (any(latest_prov.get(k) != prov.get(k) for k in ("base_url", "protocol", "proxy_url"))
                or get_profile_api_key(provider_id, base_url=latest_prov.get("base_url", "")) != api_key):
            raise HTTPException(409, "读取期间模型服务已更改，请重新获取模型。")
        existing = {str(m.get("id")): m for m in (latest_prov.get("models") or [])}
        merged: List[Dict[str, Any]] = []
        for fm in fetched:
            old = existing.get(fm["id"])
            if old:
                merged.append(
                    {
                        **old,
                        **fm,
                        "enabled": old.get("enabled", True),
                        "thinking_mode": old.get("thinking_mode", fm.get("thinking_mode", "auto")),
                        "reasoning_effort": old.get("reasoning_effort", fm.get("reasoning_effort", "")),
                        "supports_vision": old.get("supports_vision", fm.get("supports_vision", False)),
                    }
                )
            else:
                merged.append(fm)
        fetched_ids = {fm["id"] for fm in fetched}
        for old_id, old in existing.items():
            if old_id not in fetched_ids:
                merged.append(old)
        latest_prov["models"] = merged
        return merged

    _, merged = await asyncio.to_thread(mutate_user_config, _merge_models)
    return {"models": public_settings(merged), "fetched_count": len(fetched)}


@router.post("/providers/{provider_id}/test")
async def test_provider_connection(provider_id: str, body: Optional[ProviderTestReq] = None) -> Dict[str, Any]:
    cfg = await asyncio.to_thread(load_user_config)
    target_mid = body.model_id if body and body.model_id else None
    try:
        prof_dict, profile = resolve_connection_from_config(cfg, provider_id=provider_id, model_id=target_mid)
    except ModelSelectionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    api_key = await asyncio.to_thread(get_profile_api_key, profile.id, base_url=profile.base_url)
    adapter = get_llm_adapter(profile.provider_type)
    test_profile = build_connection_profile({**prof_dict, "thinking_mode": "native_off", "extra_body": {}})
    t0 = time.perf_counter()
    try:
        res = await adapter.complete_once(
            test_profile,
            api_key,
            [{"role": "user", "content": "请只回复：连接成功"}],
            GenerationParams(temperature=0.1, max_tokens=200, soft_content_char_limit=120),
        )
        reply = str(res.get("content") or "").strip()
        if not reply:
            raise ValueError("模型没有返回回复正文")
        return {
            "ok": True,
            "model_id": profile.model_id,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "reply": redact_text(reply, (api_key,))[:60],
            "usage": res.get("usage", {}),
        }
    except Exception as e:
        failure = model_failure(e)
        return {"ok": False, "model_id": profile.model_id, "latency_ms": int((time.perf_counter() - t0) * 1000),
                "error": failure.detail, "notice": failure.notice, "code": failure.code}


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
                    "provider_type": prov.get("protocol", "openai_compat"),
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
    if body.api_key is not None and body.api_key.strip():
        try:
            validate_api_key(body.api_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        with _CONFIG_LOCK:
            entry = next((p for p in load_user_config()["providers"] if p["id"] == pid), None)
            if not entry:
                raise HTTPException(404, "模型渠道不存在")
            if not url_origin(body.base_url)[0] or url_origin(entry.get("base_url")) != url_origin(body.base_url):
                raise HTTPException(409, "模型服务地址已更改，请刷新后保存。")
            set_profile_api_key(pid, body.api_key.strip(), base_url=body.base_url)
    return list_profiles()


@router.delete("/profiles/{profile_id}")
def delete_profile(profile_id: str) -> Dict[str, Any]:
    return list_profiles()


@router.post("/profiles/{profile_id}/test")
async def test_profile_connection(profile_id: str) -> Dict[str, Any]:
    pid, mid = profile_id.split("::", 1) if "::" in profile_id else (profile_id, "")
    return await test_provider_connection(pid, ProviderTestReq(model_id=mid))
