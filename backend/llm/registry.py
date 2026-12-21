# -*- coding: utf-8 -*-
"""主流 AI 服务商协议模板库、开放协议注册表与标准 /models 拉取器。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional, Type

from backend.core.async_limits import timeout
from backend.llm.failures import model_failure
from backend.llm.anthropic_compat import AnthropicAdapter
from backend.llm.base import AdapterCapabilities, LLMAdapter
from backend.llm.gemini_compat import GeminiAdapter
from backend.llm.openai_compat import OpenAICompatAdapter
from backend.llm.transport import build_async_client

_ADAPTER_REGISTRY: Dict[str, Type[LLMAdapter]] = {}


def register_llm_adapter(protocol: str) -> Callable[[Type[LLMAdapter]], Type[LLMAdapter]]:
    """开放协议装饰器：第三方或新增网关适配器无需改写 core/config 即可挂接。"""

    def _decorator(cls: Type[LLMAdapter]) -> Type[LLMAdapter]:
        _ADAPTER_REGISTRY[protocol] = cls
        return cls

    return _decorator


register_llm_adapter("openai_compat")(OpenAICompatAdapter)
register_llm_adapter("anthropic")(AnthropicAdapter)
register_llm_adapter("gemini")(GeminiAdapter)

PROTOCOL_SPECS: List[Dict[str, Any]] = [
    {
        "protocol": "openai_compat",
        "label": "OpenAI Chat Completions 兼容协议",
        "supports_vision": True,
        "supports_native_thinking": True,
        "supports_system_role": True,
        "auth_header": "Authorization: Bearer",
    },
    {
        "protocol": "anthropic",
        "label": "Anthropic Claude Messages 原生协议",
        "supports_vision": True,
        "supports_native_thinking": True,
        "supports_system_role": True,
        "auth_header": "x-api-key",
    },
    {
        "protocol": "gemini",
        "label": "Google Gemini Native REST 协议",
        "supports_vision": True,
        "supports_native_thinking": True,
        "supports_system_role": True,
        "auth_header": "x-goog-api-key",
    },
]

PROVIDER_TEMPLATES: List[Dict[str, Any]] = [
    {
        "template": "deepseek",
        "name": "DeepSeek 官方",
        "protocol": "openai_compat",
        "base_url": "https://api.deepseek.com",
        "requires_key": True,
        "default_models": [
            {
                "id": "deepseek-flash",
                "name": "DeepSeek-V4.1-Flash (1M)",
                "context_window": 1048576,
                "thinking_mode": "auto",
                "reasoning_effort": "low",
                "supports_vision": False,
                "enabled": True,
            },
            {
                "id": "deepseek-v4-pro",
                "name": "DeepSeek-V4-Pro",
                "context_window": 1048576,
                "thinking_mode": "auto",
                "reasoning_effort": "low",
                "supports_vision": False,
                "enabled": True,
            },
        ],
    },
    {
        "template": "openai",
        "name": "OpenAI",
        "protocol": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "requires_key": True,
        "default_models": [
            {"id": "gpt-4o-mini", "name": "GPT-4o mini", "context_window": 128000, "thinking_mode": "tag_fallback", "supports_vision": True, "enabled": True},
        ],
    },
    {
        "template": "anthropic",
        "name": "Anthropic Claude",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "requires_key": True,
        "default_models": [
            {"id": "claude-sonnet-4-5", "name": "Claude Sonnet 4.5", "context_window": 200000, "thinking_mode": "auto", "supports_vision": True, "enabled": True},
        ],
    },
    {
        "template": "gemini",
        "name": "Google Gemini",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "requires_key": True,
        "default_models": [
            {"id": "gemini-2.5-flash", "name": "Gemini 2.5 Flash", "context_window": 1048576, "thinking_mode": "auto", "supports_vision": True, "enabled": True},
        ],
    },
    {
        "template": "openrouter",
        "name": "OpenRouter",
        "protocol": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "requires_key": True,
        "default_models": [],
    },
    {
        "template": "siliconflow",
        "name": "SiliconFlow (硅基流动)",
        "protocol": "openai_compat",
        "base_url": "https://api.siliconflow.cn/v1",
        "requires_key": True,
        "default_models": [],
    },
    {
        "template": "ollama",
        "name": "Ollama (本地部署)",
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:11434/v1",
        "requires_key": False,
        "default_models": [],
    },
    {
        "template": "custom",
        "name": "自定义兼容网关",
        "protocol": "openai_compat",
        "base_url": "",
        "requires_key": True,
        "default_models": [],
    },
]


def create_llm_adapter(protocol: str) -> LLMAdapter:
    cls = _ADAPTER_REGISTRY.get(protocol) or OpenAICompatAdapter
    return cls()


def list_protocol_specs() -> List[Dict[str, Any]]:
    registered: List[Dict[str, Any]] = []
    known = {p["protocol"]: p for p in PROTOCOL_SPECS}
    for proto, cls in _ADAPTER_REGISTRY.items():
        if proto in known:
            registered.append(known[proto])
        else:
            cap: AdapterCapabilities = getattr(cls, "capabilities", AdapterCapabilities(protocol=proto))
            registered.append(
                {
                    "protocol": proto,
                    "label": proto,
                    "supports_vision": cap.supports_vision,
                    "supports_native_thinking": cap.supports_native_thinking,
                    "supports_system_role": cap.supports_system_role,
                    "auth_header": "custom",
                }
            )
    return registered


_CATALOGUE_BYTES = 16 * 1024 * 1024


async def _read_catalogue(client, url, headers, *, retry_404=False):
    async with client.stream("GET", url, headers=headers) as response:
        if retry_404 and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise RuntimeError(model_failure("", response.status_code).detail)
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > _CATALOGUE_BYTES:
                raise RuntimeError(model_failure("catalog_size").notice)
            body.extend(chunk)
    return body


def _parse_catalogue(body: bytearray, protocol: str) -> List[Dict[str, Any]]:
    obj = json.loads(body)
    models = obj.get("models" if protocol == "gemini" else "data") if isinstance(obj, dict) else None
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise ValueError("format")
    out = {}
    for m in models:
        gemini = protocol == "gemini"
        anthropic = protocol == "anthropic"
        if gemini and "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        mid = m.get("name" if gemini else "id")
        if not isinstance(mid, str):
            continue
        mid = mid.strip().removeprefix("models/") if gemini else mid.strip()
        if not mid or mid in out:
            continue
        name = m.get("displayName" if gemini else "display_name" if anthropic else "name")
        context = 200000 if anthropic else m.get("inputTokenLimit" if gemini else "context_window")
        try:
            window = int(context or 128000)
        except (ValueError, TypeError, OverflowError):
            window = 128000
        entry = {
            "id": mid, "name": str(name or mid),
            "context_window": window if window > 0 else 128000,
            "thinking_mode": "auto", "supports_vision": True, "enabled": True,
        }
        if not gemini and not anthropic:
            effort = m.get("effort")
            levels = effort.get("supported_levels") if isinstance(effort, dict) else None
            entry["reasoning_effort"] = "low" if effort else ""
            entry["supported_efforts"] = [x for x in levels if isinstance(x, str)] if isinstance(levels, list) else []
            entry["supports_vision"] = any(v in mid.lower() for v in ("vision", "4o", "claude", "gemini", "vl", "pixtral", "gpt-5"))
        out[mid] = entry
    return list(out.values())


async def fetch_remote_models(
    protocol: str,
    base_url: str,
    api_key: str = "",
    proxy_url: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按标准协议从 /models 拉取当前账号可用模型清单（支持 OpenAI / DeepSeek / Anthropic / Gemini / Ollama）。"""
    clean = base_url.strip().rstrip("/")
    if not clean:
        raise ValueError("API 地址 (Base URL) 不能为空")

    url = clean if clean.endswith("/models") else f"{clean}/models"
    fallback = False
    if protocol == "gemini":
        headers = {"x-goog-api-key": api_key}
    elif protocol == "anthropic":
        if not clean.endswith(("/v1", "/models")):
            url = f"{clean}/v1/models"
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    else:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        fallback = not clean.endswith(("/v1", "/models"))
    async with timeout(30):
        async with await asyncio.to_thread(build_async_client, timeout_s=15.0, proxy_url=proxy_url) as client:
            body = await _read_catalogue(client, url, headers, retry_404=fallback)
            if body is None:
                body = await _read_catalogue(client, f"{clean}/v1/models", headers)
        try:
            return await asyncio.to_thread(_parse_catalogue, body, protocol)
        except (ValueError, TypeError, RecursionError):
            raise RuntimeError(model_failure("format").notice) from None
