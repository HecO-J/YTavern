# -*- coding: utf-8 -*-
"""两级渠道-模型解析器：支持视觉能力标志、协议默认及思维链开关统一组装。"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from backend.llm.base import ConnectionProfile, LLMAdapter
from backend.core.model_selection import ModelSelectionError, select_provider_model
from backend.core.security import validate_connection_options
from backend.llm.registry import create_llm_adapter
from backend.prompt.context_budget import positive_limit


def get_llm_adapter(provider_type: str) -> LLMAdapter:
    return create_llm_adapter(provider_type)


def _check_options(provider: dict) -> None:
    try:
        validate_connection_options(provider)
    except ValueError as exc:
        raise ModelSelectionError() from exc


def build_connection_profile(prof_dict: Dict[str, Any]) -> ConnectionProfile:
    _check_options(prof_dict)
    return ConnectionProfile(
        id=str(prof_dict.get("id", "deepseek")),
        name=str(prof_dict.get("name", "DeepSeek")),
        provider_type=str(prof_dict.get("provider_type", prof_dict.get("protocol", "openai_compat"))),  # type: ignore[arg-type]
        base_url=str(prof_dict.get("base_url", "https://api.deepseek.com")),
        model_id=str(prof_dict.get("model_id", "deepseek-flash")),
        timeout_s=float(prof_dict.get("timeout_s", 90.0)),
        proxy_url=prof_dict.get("proxy_url") or None,
        supports_stream_usage=bool(prof_dict.get("supports_stream_usage", True)),
        supports_system_role=bool(prof_dict.get("supports_system_role", True)),
        supports_vision=bool(prof_dict.get("supports_vision", True)),
        strip_history_reasoning=bool(prof_dict.get("strip_history_reasoning", True)),
        thinking_mode=str(prof_dict.get("thinking_mode", "auto")),  # type: ignore[arg-type]
        extra_headers=dict(prof_dict.get("extra_headers") or {}),
        extra_body=dict(prof_dict.get("extra_body") or {}),
        context_window=positive_limit(prof_dict.get("context_window")),
        input_token_limit=positive_limit(prof_dict.get("input_token_limit")),
    )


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
    prov, mod = select_provider_model(cfg, provider_id, model_id)
    _check_options(prov)
    target_mid = mod["id"]

    protocol = str(prov.get("protocol", "openai_compat"))
    low_id = str(mod.get("id") or target_mid).lower()
    if "supports_vision" in mod:
        supports_vision = bool(mod["supports_vision"])
    elif protocol in ("anthropic", "gemini"):
        supports_vision = True
    else:
        supports_vision = any(v in low_id for v in ("vision", "4o", "claude", "gemini", "vl", "pixtral", "gpt-5"))

    extra_body = dict(prov.get("extra_body") or {})
    if mod.get("reasoning_effort"):
        extra_body["reasoning_effort"] = str(mod["reasoning_effort"])

    manual_window = positive_limit(mod.get("context_window_override"))
    window = manual_window or positive_limit(mod.get("context_window"))
    input_only = positive_limit(mod.get("input_token_limit"))
    if protocol == "gemini":
        input_only = manual_window or input_only or window
        window = None
    prof_dict = {
        "id": str(prov.get("id") or "deepseek"),
        "name": f"{prov.get('name', 'Provider')} · {mod.get('name', mod.get('id', target_mid))}",
        "provider_type": protocol,
        "base_url": str(prov.get("base_url", "https://api.deepseek.com")),
        "model_id": str(mod.get("id") or target_mid),
        "timeout_s": float(prov.get("timeout_s", 90.0)),
        "proxy_url": prov.get("proxy_url"),
        "supports_vision": supports_vision,
        "thinking_mode": str(mod.get("thinking_mode", "auto")),
        "extra_headers": dict(prov.get("extra_headers") or {}),
        "extra_body": extra_body,
        # The Gemini catalogue exposes an input-only limit. Older saved
        # catalogues stored that number in the shared context_window field.
        "context_window": window,
        "input_token_limit": input_only,
    }
    return prof_dict, build_connection_profile(prof_dict)
