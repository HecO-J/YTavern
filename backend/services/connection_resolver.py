# -*- coding: utf-8 -*-
"""Resolve a selected model and its capabilities without substituting another service."""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from backend.core.model_selection import ModelSelectionError, select_provider_model
from backend.core.security import is_local_model_url, validate_connection_options
from backend.llm.base import ConnectionProfile, LLMAdapter
from backend.llm.capabilities import resolve_capabilities
from backend.llm.contracts import ModelCapabilities
from backend.llm.registry import create_llm_adapter, provider_protocol, require_protocol
from backend.llm.vendors import resolve_dialect_id, resolve_vendor_id


def get_llm_adapter(provider_type: str) -> LLMAdapter:
    return create_llm_adapter(provider_type)


def add_provider_capabilities(providers: list[dict]) -> None:
    """Decorate a detached public view only. Never modify the loaded settings."""
    for provider in providers:
        provider["vendor"] = resolve_vendor_id(provider)
        provider["vendor_dialect"] = resolve_dialect_id(provider)
        for model in provider.get("models", []):
            caps = resolve_capabilities(provider, model, model_id=model["id"])
            model["capabilities"] = caps.to_public_dict()


def _profile(provider: dict, model: dict, model_id: str, name: str) -> ConnectionProfile:
    try:
        validate_connection_options(provider)
    except ValueError as exc:
        raise ModelSelectionError() from exc
    protocol = provider_protocol(provider)
    require_protocol(protocol)
    # A pinned in-process snapshot can already have the original typed capabilities.
    # JSON display dictionaries must never be trusted as resolved capabilities.
    caps = model.get("capabilities")
    if not isinstance(caps, ModelCapabilities):
        caps = resolve_capabilities(provider, model, model_id=model_id)
    extra_body = dict(provider.get("extra_body") or {})
    if model.get("reasoning_effort"):
        extra_body["reasoning_effort"] = str(model["reasoning_effort"])
    base_url = str(provider.get("base_url", "https://api.deepseek.com"))
    return ConnectionProfile(
        id=str(provider.get("id", "deepseek")),
        name=name,
        provider_type=protocol,
        base_url=base_url,
        requires_key=bool(provider.get("requires_key", True)) and not is_local_model_url(base_url),
        model_id=model_id or "deepseek-flash",
        timeout_s=float(provider.get("timeout_s", 90.0)),
        proxy_url=provider.get("proxy_url") or None,
        supports_stream_usage=bool(provider.get("supports_stream_usage", True)),
        supports_system_role=bool(provider.get("supports_system_role", True)),
        supports_vision=caps.supports_vision is True,
        strip_history_reasoning=bool(provider.get("strip_history_reasoning", True)),
        thinking_mode=model.get("thinking_mode", "auto"),
        extra_headers=dict(provider.get("extra_headers") or {}),
        extra_body=extra_body,
        vendor=resolve_vendor_id(provider),
        vendor_dialect=resolve_dialect_id(provider),
        capabilities=caps,
        context_window=caps.context_window,
        input_token_limit=caps.input_token_limit,
        output_token_limit=caps.output_token_limit,
    )


def build_connection_profile(prof_dict: Dict[str, Any]) -> ConnectionProfile:
    return _profile(prof_dict, prof_dict, str(prof_dict.get("model_id", "")), str(prof_dict.get("name", "DeepSeek")))


def resolve_session_connection(cfg: Dict[str, Any], session: Dict[str, Any]) -> Tuple[Dict[str, Any], ConnectionProfile]:
    # Legacy single-part profile ids follow the global selection.
    provider, separator, model = str(session.get("profile_id") or "").partition("::")
    if separator and (not provider or not model):
        raise ModelSelectionError()
    return resolve_connection_from_config(cfg, provider if separator else None, model if separator else None)


def resolve_connection_from_config(
    cfg: Dict[str, Any],
    provider_id: Optional[str] = None,
    model_id: Optional[str] = None,
) -> Tuple[Dict[str, Any], ConnectionProfile]:
    """从标准 providers[] + models[] 配置结构解析活跃渠道与模型参数。"""
    provider, model = select_provider_model(cfg, provider_id, model_id)
    if not provider.get("models") and provider.get("model_id") == model["id"]:
        # Legacy background jobs hold a flattened, single-model snapshot.
        profile = build_connection_profile(provider)
    else:
        name = f"{provider.get('name', 'Provider')} · {model.get('name', model['id'])}"
        profile = _profile(provider, model, model["id"], name)
    return vars(profile).copy(), profile
