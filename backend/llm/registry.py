# -*- coding: utf-8 -*-
"""开放协议注册表、服务商模板与有界模型目录同步。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional, Type, get_args

import httpx

from backend.core.async_limits import timeout
from backend.core.model_selection import ModelLabelFilter, ModelSelectionError
from backend.llm.anthropic_compat import AnthropicAdapter
from backend.llm.base import AdapterCapabilities, LLMAdapter
from backend.llm.capabilities import extract_remote_capabilities
from backend.llm.contracts import KnownProtocol, ThinkingMode
from backend.llm.endpoints import models_endpoint_candidates
from backend.llm.failures import model_failure
from backend.llm.gemini_compat import GeminiAdapter
from backend.llm.openai_compat import OpenAICompatAdapter
from backend.llm.openai_responses import OpenAIResponsesAdapter
from backend.llm.transport import build_async_client
from backend.llm.vendors import list_vendor_templates

_ADAPTER_REGISTRY: Dict[str, Type[LLMAdapter]] = {}


def register_llm_adapter(protocol: str) -> Callable[[Type[LLMAdapter]], Type[LLMAdapter]]:
    """第三方适配器可通过装饰器直接注册。"""
    def _decorator(cls: Type[LLMAdapter]) -> Type[LLMAdapter]:
        _ADAPTER_REGISTRY[protocol] = cls
        return cls

    return _decorator


register_llm_adapter("openai_compat")(OpenAICompatAdapter)
register_llm_adapter("openai_responses")(OpenAIResponsesAdapter)
register_llm_adapter("anthropic")(AnthropicAdapter)
register_llm_adapter("gemini")(GeminiAdapter)


def _protocol_spec(protocol: str, label: str, auth_header: str) -> Dict[str, Any]:
    cls = _ADAPTER_REGISTRY.get(protocol)
    cap = getattr(cls, "capabilities", AdapterCapabilities(protocol=protocol))
    return {
        "protocol": protocol,
        "label": label,
        "available": cls is not None,
        "supports_vision": cap.supports_vision,
        "supports_native_thinking": cap.supports_native_thinking,
        "supports_system_role": cap.supports_system_role,
        "supported_modes": list(get_args(ThinkingMode)) if cap.supports_native_thinking else ["auto", "tag_fallback"],
        "supports_effort": cap.supports_native_thinking and protocol in get_args(KnownProtocol),
        "auth_header": auth_header,
    }


PROTOCOL_SPECS = [
    _protocol_spec("openai_compat", "OpenAI Chat Completions 兼容协议", "Authorization: Bearer"),
    _protocol_spec("anthropic", "Anthropic Claude Messages 原生协议", "x-api-key"),
    _protocol_spec("gemini", "Google Gemini Native REST 协议", "x-goog-api-key"),
    _protocol_spec("openai_responses", "OpenAI Responses 协议", "Authorization: Bearer"),
]
PROVIDER_TEMPLATES = list_vendor_templates()


class UnsupportedProtocolError(ModelSelectionError):
    def __init__(self, protocol: str):
        self.notice = f"不支持的模型协议: {protocol}"
        super().__init__()


def require_protocol(protocol: str) -> Type[LLMAdapter]:
    if not isinstance(protocol, str):
        raise UnsupportedProtocolError("")
    if protocol not in _ADAPTER_REGISTRY:
        raise UnsupportedProtocolError(protocol)
    return _ADAPTER_REGISTRY[protocol]


def provider_protocol(provider: dict) -> str:
    """A legacy profile can use provider_type. Only an omitted field has a default."""
    return provider.get("protocol", provider.get("provider_type", "openai_compat"))


def get_llm_adapter(protocol: str) -> LLMAdapter:
    return require_protocol(protocol)()


create_llm_adapter = get_llm_adapter


def list_protocol_specs() -> List[Dict[str, Any]]:
    known = {p["protocol"] for p in PROTOCOL_SPECS}
    specs = [{**p, "available": p["protocol"] in _ADAPTER_REGISTRY} for p in PROTOCOL_SPECS]
    specs.extend(_protocol_spec(proto, proto, "custom") for proto in _ADAPTER_REGISTRY if proto not in known)
    return specs


_CATALOGUE_BYTES = 16 * 1024 * 1024
_CATALOGUE_PAGES = 10


async def _read_catalogue(client, url, headers, remaining, *, retry_404=False):
    async with client.stream("GET", url, headers=headers) as response:
        if retry_404 and response.status_code == 404:
            return None
        if response.status_code >= 300:
            raise RuntimeError(model_failure("", response.status_code).detail)
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > remaining:
                raise RuntimeError(model_failure("catalog_size").notice)
            body.extend(chunk)
    return body


def sanitize_catalogue(rows: list[dict], api_key: str) -> list[dict]:
    """Treat remote labels as untrusted, even when they have the right JSON type."""
    labels = ModelLabelFilter((api_key,))
    safe = []
    for row in rows:
        if not labels.allows(row.get("id")):
            continue
        entry = dict(row)
        if "name" in entry and not labels.allows(entry["name"]):
            entry["name"] = entry["id"]
        # These two capability lists also accept free-form vendor tokens.
        caps = entry.get("remote_capabilities")
        if caps and ("supported_efforts" in caps or "ignored_parameters" in caps):
            caps = entry["remote_capabilities"] = dict(caps)
            for field in ("supported_efforts", "ignored_parameters"):
                if field in caps:
                    caps[field] = [value for value in caps[field] if labels.allows(value)]
        safe.append(entry)
    return safe


def _parse_page(body: bytearray, protocol: str, vendor: str, api_key: str = "") -> tuple[list[dict], str]:
    obj = json.loads(body)
    gemini = protocol == "gemini"
    models = obj.get("models" if gemini else "data") if isinstance(obj, dict) else None
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise ValueError("format")
    token = (obj.get("nextPageToken") or "") if gemini else ""
    if protocol == "anthropic" and obj.get("has_more"):
        token = obj.get("last_id")
        if not token:
            raise ValueError("format")
    if not isinstance(token, str):
        raise ValueError("format")

    out = {}
    for item in models:
        methods = item.get("supportedGenerationMethods")
        if gemini and methods is not None and "generateContent" not in methods:
            continue
        mid = item.get("name" if gemini else "id")
        if not isinstance(mid, str):
            continue
        mid = mid.strip().removeprefix("models/") if gemini else mid.strip()
        if not mid or mid in out:
            continue
        name = item.get("displayName" if gemini else "display_name" if protocol == "anthropic" else "name")
        remote = extract_remote_capabilities(protocol, vendor, item)
        entry = {
            "id": mid, "name": name if isinstance(name, str) and name else mid,
            "thinking_mode": "auto", "enabled": True, "remote_capabilities": remote,
        }
        # Legacy consumers also read the shared window directly from the catalogue.
        if "context_window" in remote:
            entry["context_window"] = remote["context_window"]
        out[mid] = entry
    return sanitize_catalogue(list(out.values()), api_key), token


def _parse_catalogue(body: bytearray, protocol: str, vendor: str = "") -> List[Dict[str, Any]]:
    return _parse_page(body, protocol, vendor)[0]


async def fetch_provider_models(
    protocol: str,
    base_url: str,
    api_key: str = "",
    proxy_url: Optional[str] = None,
    *,
    vendor: str = "",
) -> List[Dict[str, Any]]:
    """Only follow opaque cursors on the selected endpoint, never a server-provided URL."""
    require_protocol(protocol)
    candidates = models_endpoint_candidates(protocol, base_url, vendor=vendor)
    if protocol == "gemini":
        headers = {"x-goog-api-key": api_key}
    elif protocol == "anthropic":
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    else:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    remaining = _CATALOGUE_BYTES
    models: dict[str, dict] = {}
    url = candidates[0]
    async with timeout(30):
        async with await asyncio.to_thread(build_async_client, timeout_s=15.0, proxy_url=proxy_url) as client:
            for page in range(_CATALOGUE_PAGES):
                body = await _read_catalogue(client, url, headers, remaining,
                                             retry_404=page == 0 and len(candidates) > 1)
                if body is None:
                    url = candidates[1]
                    body = await _read_catalogue(client, url, headers, remaining)
                remaining -= len(body)
                try:
                    entries, token = await asyncio.to_thread(_parse_page, body, protocol, vendor, api_key)
                except (ValueError, TypeError, RecursionError):
                    raise RuntimeError(model_failure("format").notice) from None
                for entry in entries:
                    models.setdefault(entry["id"], entry)
                if not token:
                    return list(models.values())
                field = "pageToken" if protocol == "gemini" else "after_id"
                url = str(httpx.URL(url).copy_set_param(field, token))
    # Never merge a partial catalogue as if the refresh had succeeded.
    raise RuntimeError(model_failure("catalog_size").notice)


fetch_remote_models = fetch_provider_models
