"""Sparse model-family rules. More specific series precede their parent series."""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class CatalogEntry:
    pattern: str
    capabilities: Mapping[str, Any]
    default_effort: Optional[str] = None


_M = 1_048_576
_K256 = 262_144
_EFFORTS = ("low", "medium", "high")
_DEEPSEEK = ("low", "high", "max")
_SAMPLING = ("temperature", "top_p", "presence_penalty", "frequency_penalty")
_KIMI_FIXED = (*_SAMPLING, "n")
_QWEN4_EFFORTS = ("none", "minimal", *_EFFORTS, "xhigh", "max")
_COMPLETION = "max_completion_tokens"


def _rule(
    pattern: str, window: Optional[int] = None, control: str = "none", *,
    required: bool = False, efforts: tuple[str, ...] = (), default_effort: Optional[str] = None, **fields: Any,
) -> CatalogEntry:
    if window:
        fields["context_window"] = window
    fields["thinking_control"] = control
    fields["thinking_required"] = required
    if efforts:
        fields["supported_efforts"] = efforts
    return CatalogEntry(pattern, MappingProxyType(fields), default_effort)


_OPENAI = dict(output_length_field=_COMPLETION, cache_mode="automatic", supports_vision=True)
_CLAUDE = dict(cache_mode="explicit", supports_vision=True)
_GEMINI = dict(input_token_limit=_M, output_length_field="maxOutputTokens", supports_vision=True)
_GROK = dict(ignored_parameters=("presence_penalty", "frequency_penalty", "stop"), efforts=_EFFORTS)

_RULES = {
    "deepseek": (
        _rule(r"deepseek-(?:v4(?:\.\d+)?-)?flash", _M, "thinking_toggle",
              efforts=_DEEPSEEK, supports_vision=True, cache_mode="automatic"),
        _rule(r"deepseek-v4(?:\.\d+)?-pro", _M, "thinking_toggle",
              efforts=_DEEPSEEK, supports_vision=False, cache_mode="automatic"),
        _rule("deepseek-reasoner", 128_000, "thinking_toggle", required=True,
              efforts=_DEEPSEEK, supports_vision=False, cache_mode="automatic"),
        _rule("deepseek-chat", 128_000, supports_vision=False, cache_mode="automatic"),
    ),
    "openai": (
        # A model can default to reasoning while still accepting an explicit "none".
        _rule(r"gpt-6(?:\.\d+)?-astra|gpt-6\.\d+-sol", _M, "reasoning_effort", required=True,
              efforts=(*_EFFORTS, "xhigh", "max"), **_OPENAI),
        _rule(r"gpt-(?:5\.6|6)", _M, "reasoning_effort", default_effort="medium",
              efforts=("none", *_EFFORTS, "xhigh", "max"), **_OPENAI),
        _rule(r"gpt-5\.5-pro", _M, "reasoning_effort", required=True, default_effort="high",
              efforts=("medium", "high", "xhigh"), **_OPENAI),
        _rule(r"gpt-5\.[24]-pro", _M, "reasoning_effort", required=True,
              efforts=("medium", "high", "xhigh"), **_OPENAI),
        _rule("gpt-5-pro", _M, "reasoning_effort", required=True, efforts=("high",), **_OPENAI),
        _rule(r"gpt-5\.[23]-codex", _M, "reasoning_effort", required=True,
              efforts=(*_EFFORTS, "xhigh"), **_OPENAI),
        _rule(r"gpt-5\.5", _M, "reasoning_effort", default_effort="medium",
              efforts=("none", *_EFFORTS, "xhigh"), **_OPENAI),
        _rule(r"gpt-5\.1", _M, "reasoning_effort", efforts=("none", *_EFFORTS), **_OPENAI),
        _rule(r"gpt-5\.[2-4]", _M, "reasoning_effort",
              efforts=("none", *_EFFORTS, "xhigh"), **_OPENAI),
        _rule("gpt-5", _M, "reasoning_effort", required=True, efforts=("minimal", *_EFFORTS), **_OPENAI),
        _rule(r"gpt-4\.1", _M, **_OPENAI),
        _rule("gpt-4o", 128_000, supports_vision=True, cache_mode="automatic"),
        _rule(r"o[134]", 200_000, "reasoning_effort", required=True,
              efforts=_EFFORTS, ignored_parameters=(*_SAMPLING, "stop"), **_OPENAI),
    ),
    "anthropic": (
        _rule(r"claude-(?:sonnet|opus)-(?:5|4[-.]6)", _M, "adaptive",
              efforts=(*_EFFORTS, "max"), long_context_mode="native_1m", **_CLAUDE),
        _rule(r"claude-(?:sonnet-4|opus-4|3-)", 200_000, "thinking_budget",
              long_context_mode="standard", **_CLAUDE),
    ),
    "gemini": (
        _rule("gemini-3.*flash", control="thinking_level", required=True,
              efforts=("minimal", *_EFFORTS), **_GEMINI),
        _rule("gemini-3", control="thinking_level", required=True, efforts=_EFFORTS, **_GEMINI),
        _rule(r"gemini-2\.5-pro", control="thinking_budget", required=True, **_GEMINI),
        _rule(r"gemini-2\.5-flash", control="thinking_budget", **_GEMINI),
    ),
    "qwen": (
        # DashScope max_tokens covers the entire output for Qwen4 Max only.
        _rule("qwen4-max", _M, "enable_thinking", efforts=_QWEN4_EFFORTS, output_includes_reasoning=True),
        _rule("qwen4", control="enable_thinking", efforts=_QWEN4_EFFORTS, output_includes_reasoning=False),
        _rule(r"qwen.*-(?:vl|vision)", _K256, "enable_thinking", supports_vision=True,
              output_includes_reasoning=False),
        _rule("qwen-(?:long|plus|flash)", _M, "enable_thinking", output_includes_reasoning=False),
        _rule("qwen(?:3|-max)", _K256, "enable_thinking", output_includes_reasoning=False),
    ),
    "doubao": (
        _rule(r"doubao-(?:seed|1\.5|2).*?(?:vision|vl)", _K256, "thinking_toggle", supports_vision=True),
        _rule(r"doubao-(?:seed|1\.5|2).*1m", _M, "thinking_toggle"),
        _rule(r"doubao-(?:seed|1\.5|2)", _K256, "thinking_toggle"),
    ),
    "kimi": (
        _rule("kimi-k3", _M, "reasoning_effort", required=True, efforts=("low", "high", "max"),
              ignored_parameters=_KIMI_FIXED),
        _rule(r"kimi-k2\.7", _K256, "thinking_toggle", required=True, ignored_parameters=_KIMI_FIXED),
        _rule(r"kimi-k2\.6", _K256, "thinking_toggle", ignored_parameters=_KIMI_FIXED),
        _rule("kimi-k2", _K256, "thinking_toggle"),
        _rule("moonshot-v1-128k", 128_000),
    ),
    "zhipu": (
        _rule(r"glm-5(?:\.\d+)?-?v", _K256, "reasoning_effort", required=True,
              efforts=_EFFORTS, supports_vision=True),
        _rule("glm-5", _K256, "reasoning_effort", required=True, efforts=_EFFORTS),
        _rule(r"glm-4(?:\.\d+)?-?v", _K256, "thinking_toggle", supports_vision=True),
        _rule("glm-4", _K256, "thinking_toggle"),
    ),
    "minimax": (
        _rule("minimax-m[24]", _M, "reasoning_effort", efforts=_EFFORTS, output_length_field=_COMPLETION),
        _rule("minimax-text-01", _M, output_length_field=_COMPLETION),
    ),
    "xai": (
        _rule("grok-4.*non-reasoning", 2 * _M),
        _rule("grok-4.*fast", 2 * _M, "reasoning_effort", required=True, **_GROK),
        _rule("grok-4", _M, "reasoning_effort", required=True, **_GROK),
        _rule("grok-3.*(?:mini|reasoning)", _M, "reasoning_effort", **_GROK),
        _rule("grok-3", _M),
    ),
    "openrouter": (_rule("", control="reasoning", efforts=("minimal", *_EFFORTS, "xhigh")),),
    "siliconflow": (_rule("", control="enable_thinking", output_includes_reasoning=False),),
    "ollama": (_rule(""),),
    "lmstudio": (_rule(""),),
    "vllm": (_rule("", control="chat_template_kwargs"),),
}


def lookup_catalog_entry(vendor: str, dialect: str, protocol: str, model_id: str) -> Optional[CatalogEntry]:
    key = vendor
    if key not in _RULES:
        key = dialect
        if protocol in ("anthropic", "gemini"):
            key = protocol
        elif protocol == "openai_responses" and key in ("", "standard"):
            key = "openai"
    mid = model_id.strip().lower().removeprefix("models/")
    return next((rule for rule in _RULES.get(key, ()) if re.match(rule.pattern, mid)), None)
