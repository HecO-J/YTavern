"""Shared model capabilities, resolved generation options and stream signals."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Dict, Literal, Mapping, Optional, Tuple

from backend.core.security import public_settings, redact_text


KnownProtocol = Literal["openai_compat", "openai_responses", "anthropic", "gemini"]
CapabilitySource = Literal["user", "remote", "catalog", "fallback"]
VendorGroup = Literal["domestic", "global", "aggregate_local", "custom"]
ThinkingMode = Literal["auto", "native_on", "native_off", "tag_fallback"]
LongContextMode = Literal["standard", "native_1m", "gateway_beta"]
GenerationPurpose = Literal["chat", "test_quick", "test_configured", "vision", "sleep", "summary"]


@dataclass(frozen=True)
class StreamStatus:
    phase: Literal["waiting_headers", "waiting_first_token", "queued", "reasoning"]
    elapsed_ms: int = 0


@dataclass(frozen=True)
class StreamLifecycle:
    """Internal adapter signals consumed by LLMAdapter.stream_chat."""

    event: Literal["headers_received", "heartbeat", "tail_grace"]
    status_code: int = 200
    elapsed_ms: int = 0
    grace_s: float = 2.5
    pending_finish_reason: str = ""


def _public_value(value: Any) -> Any:
    """Copy capability data into JSON types without stringifying arbitrary objects."""
    if isinstance(value, Mapping):
        return {
            key: _public_value(item) for key, item in value.items()
            if isinstance(key, str) and key.casefold() not in {
                "key", "headers", "extra_headers", "extra_body", "messages", "prompt", "content",
                "input", "system", "base_url", "proxy_url",
            }
        }
    if isinstance(value, (tuple, list)):
        return [_public_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value) if "://" not in value else ""
    if value is None or type(value) in (bool, int) or (type(value) is float and math.isfinite(value)):
        return value
    return None


@dataclass(frozen=True)
class ModelCapabilities:
    context_window: Optional[int] = None
    input_token_limit: Optional[int] = None
    output_token_limit: Optional[int] = None
    supports_vision: Optional[bool] = None
    thinking_control: str = "none"
    thinking_required: bool = False
    supported_modes: Tuple[str, ...] = ("auto", "native_on", "native_off", "tag_fallback")
    supported_efforts: Tuple[str, ...] = ()
    output_length_field: str = "max_tokens"
    output_includes_reasoning: bool = True
    cache_mode: str = "unknown"
    long_context_mode: str = "standard"
    ignored_parameters: Tuple[str, ...] = ()
    forced_parameters: Mapping[str, Any] = field(default_factory=dict)
    sources: Mapping[str, str] = field(default_factory=dict)

    def to_public_dict(self) -> Dict[str, Any]:
        vision = {True: "supported", False: "unsupported", None: "unknown"}[self.supports_vision]
        if self.thinking_required:
            thinking = "required"
        elif self.thinking_control in ("none", "unsupported"):
            thinking = "unsupported"
        elif self.thinking_control in ("", "unknown"):
            thinking = "unknown"
        else:
            thinking = "optional"

        return public_settings(_public_value({
            "context_window": self.context_window,
            "input_token_limit": self.input_token_limit,
            "output_token_limit": self.output_token_limit,
            "vision": vision,
            "thinking": thinking,
            "thinking_control": self.thinking_control,
            "supported_modes": self.supported_modes,
            "supported_efforts": self.supported_efforts,
            "cache": self.cache_mode,
            "long_context_mode": self.long_context_mode,
            "sources": self.sources,
            "ignored_parameters": self.ignored_parameters,
            "forced_parameters": self.forced_parameters,
        }))


@dataclass(frozen=True)
class ResolvedGeneration:
    model_id: str
    protocol: str
    vendor: str
    vendor_dialect: str
    purpose: str
    max_output_tokens: int
    output_length_field: str
    reserved_output_tokens: int
    temperature: Optional[float]
    top_p: Optional[float]
    presence_penalty: Optional[float]
    frequency_penalty: Optional[float]
    stop: Tuple[str, ...]
    thinking_enabled: Optional[bool]
    reasoning_effort: Optional[str]
    thinking_budget: Optional[int]
    thinking_level: Optional[str]
    include_thoughts: bool
    soft_content_char_limit: int
    extra_headers: Mapping[str, str]
    extra_body: Mapping[str, Any]
    vendor_body: Mapping[str, Any]
    deep_thinking: bool
    long_context_beta: Optional[str] = None
    warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowPlan:
    strategy: Literal["legacy_half", "watermark"]
    should_seal: bool
    seal_group_count: int
    seal_row_count: int
    window_tokens: int
    window_turns: int
    high_water_tokens: int
    low_water_tokens: int
    high_water_turns: int
    low_water_turns: int
