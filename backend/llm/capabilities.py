"""Normalize catalogue data and resolve each capability independently."""
from __future__ import annotations

from dataclasses import fields
import json
import math
import re
from typing import Any, Dict, Mapping, Optional, get_args

from backend.llm.base import ConnectionProfile
from backend.llm.catalog import lookup_catalog_entry
from backend.llm.contracts import KnownProtocol, LongContextMode, ModelCapabilities, ThinkingMode
from backend.llm.vendors import VENDOR_SPECS, resolve_dialect_id, resolve_vendor_id


_LIMITS = ("context_window", "input_token_limit", "output_token_limit")
_SAMPLING = ("temperature", "top_p", "presence_penalty", "frequency_penalty")
_OPTIONS = {
    "output_length_field": ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens"),
    "long_context_mode": get_args(LongContextMode),
    "cache_mode": ("unknown", "none", "automatic", "explicit"),
    "thinking_control": (
        "unknown", "none", "unsupported", "thinking_toggle", "reasoning_effort", "enable_thinking",
        "reasoning", "adaptive", "thinking_budget", "thinking_level", "chat_template_kwargs",
    ),
}
_FIELDS = tuple(f.name for f in fields(ModelCapabilities) if f.name != "sources")
_PRIORITY = {"fallback": 0, "catalog": 1, "remote": 2, "user": 3}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _limit(value: Any) -> Optional[int]:
    if type(value) is str and value.strip().isascii() and value.strip().isdigit() and len(value) <= 18:
        value = int(value)
    return value if type(value) is int and value > 0 else None


def _tokens(value: Any) -> Optional[tuple[str, ...]]:
    if not isinstance(value, (list, tuple)):
        return None
    valid = tuple(dict.fromkeys(item.strip().lower() for item in value
                                if isinstance(item, str) and re.fullmatch(r"[\w.-]{1,64}", item.strip())))
    return valid if valid or not value else None


def _value(field: str, value: Any) -> Any:
    if field in _LIMITS:
        return _limit(value)
    if field in ("supports_vision", "thinking_required", "output_includes_reasoning"):
        return value if type(value) is bool else None
    if field in _OPTIONS:
        return value if value in _OPTIONS[field] else None
    if field in ("supported_efforts", "ignored_parameters", "supported_modes"):
        items = _tokens(value)
        if field == "supported_modes" and items is not None:
            return tuple(item for item in items if item in get_args(ThinkingMode)) or None
        return items
    if field == "forced_parameters" and isinstance(value, Mapping):
        # A remote catalogue cannot inject arbitrary request fields or change a conversation.
        clean = {key: number for key, number in value.items() if key in _SAMPLING
                 and type(number) in (float, int) and -100 <= number <= 100 and math.isfinite(number)}
        return clean if clean or not value else None
    return None


def extract_remote_capabilities(protocol: str, vendor: str, raw_item: Mapping[str, Any]) -> Dict[str, Any]:
    """Return only declarations from /models. No model-name guesses or user choices."""
    result: Dict[str, Any] = {}
    top = _mapping(raw_item.get("top_provider"))
    limits = {
        "context_window": (raw_item.get("context_window"), raw_item.get("context_length"), top.get("context_length")),
        "input_token_limit": (raw_item.get("inputTokenLimit"), raw_item.get("input_token_limit"),
                              raw_item.get("max_input_tokens")),
        "output_token_limit": (raw_item.get("outputTokenLimit"), raw_item.get("max_output_tokens"),
                               top.get("max_completion_tokens"), raw_item.get("max_completion_tokens"),
                               raw_item.get("max_tokens"), raw_item.get("output_token_limit")),
    }
    for field, candidates in limits.items():
        for candidate in candidates:
            if (number := _limit(candidate)) is not None:
                result[field] = number
                break
    if protocol == "gemini" and "context_window" in result:
        result.setdefault("input_token_limit", result.pop("context_window"))

    for field in _FIELDS:
        if field not in _LIMITS and field in raw_item:
            value = _value(field, raw_item[field])
            if value is not None:
                result[field] = list(value) if isinstance(value, tuple) else value

    architecture = _mapping(raw_item.get("architecture"))
    modalities = _tokens(raw_item.get("input_modalities")) or _tokens(architecture.get("input_modalities"))
    if modalities and any(kind in ("image", "images", "vision") for kind in modalities):
        result["supports_vision"] = True
    elif modalities and "text" in modalities:
        result["supports_vision"] = False
    levels = _tokens(_mapping(raw_item.get("effort")).get("supported_levels"))
    if levels:
        result["supported_efforts"] = list(levels)
        if protocol in ("openai_compat", "openai_responses"):
            control = {"deepseek": "thinking_toggle", "openrouter": "reasoning",
                       "qwen": "enable_thinking", "siliconflow": "enable_thinking"}.get(vendor, "reasoning_effort")
            result.setdefault("thinking_control", control)
    parameters = _tokens(raw_item.get("supported_parameters"))
    if parameters is not None and vendor == "openrouter":
        reasoning = any(name in parameters for name in ("reasoning", "reasoning_effort", "include_reasoning"))
        result.setdefault("thinking_control", "reasoning" if reasoning else "none")
        result.setdefault("ignored_parameters", [k for k in (*_SAMPLING, "stop") if k not in parameters])
    return result


def _overrides(source: Mapping[str, Any]) -> Dict[str, Any]:
    overrides = dict(_mapping(source.get("capability_overrides")))
    for field in _FIELDS:
        key = "vision_override" if field == "supports_vision" else field + "_override"
        if key in source:
            overrides[field] = source[key]
    if "long_context_mode" in source:
        overrides.setdefault("long_context_mode", source["long_context_mode"])
    return overrides


def resolve_capabilities(
    provider: Mapping[str, Any], model: Optional[Mapping[str, Any]] = None, *, model_id: str = "",
) -> ModelCapabilities:
    if model is None:
        model_id = model_id or str(provider.get("model_id") or "")
        model = next((m for m in provider.get("models") or ()
                      if isinstance(m, Mapping) and m.get("id") == model_id), {})
    mid = model_id or str(model.get("id") or model.get("model_id") or provider.get("model_id") or "")
    vendor = resolve_vendor_id(provider)
    protocol = str(provider.get("protocol") or provider.get("provider_type") or VENDOR_SPECS[vendor].protocol)
    entry = lookup_catalog_entry(vendor, resolve_dialect_id(provider), protocol, mid)
    catalog = entry.capabilities if entry else {}
    remote = dict(_mapping(model.get("remote_capabilities")))
    legacy = {k: model.get(k) for k in _LIMITS}
    if model.get("supported_efforts"):
        legacy["supported_efforts"] = model["supported_efforts"]
    user = _overrides(model)
    defaults = _overrides(provider)
    # Previously supports_vision was the only switch. New catalogue rows can also
    # contain a display copy of that field, which must not become a user override.
    if "supports_vision" not in remote and "vision_override" not in model:
        if model.get("supports_vision") is False or protocol in get_args(KnownProtocol):
            user.setdefault("supports_vision", model.get("supports_vision"))
    if protocol == "gemini":
        # Older Gemini rows call the *input* limit context_window. Never subtract
        # reserved output from it a second time in the shared-window calculator.
        for layer in (legacy, remote, defaults, user):
            window = _limit(layer.pop("context_window", None))
            if window and (layer is user or layer is defaults or not _limit(layer.get("input_token_limit"))):
                layer["input_token_limit"] = window

    # Responses and the native protocols have a single wire spelling, even when
    # the same vendor catalogue also describes its Chat Completions offering.
    native_length = {"openai_responses": "max_output_tokens", "gemini": "maxOutputTokens", "anthropic": "max_tokens"}
    fallback = ModelCapabilities(
        thinking_control="unknown", supported_modes=("auto", "tag_fallback"),
        output_length_field=native_length.get(protocol, "max_tokens"),
    )
    values, sources = {}, {}
    layers = (("user", user), ("user", defaults), ("remote", remote), ("remote", legacy), ("catalog", catalog))
    for field in _FIELDS:
        values[field], sources[field] = getattr(fallback, field), "fallback"
        for source, layer in layers:
            if field in layer and (value := _value(field, layer[field])) is not None:
                if field == "output_length_field" and protocol in native_length and value != native_length[protocol]:
                    continue
                values[field], sources[field] = value, source
                break

    # A catalogue restriction is mandatory even when /models advertises a shorter list.
    if fixed := catalog.get("ignored_parameters"):
        values["ignored_parameters"] = tuple(dict.fromkeys((*fixed, *values["ignored_parameters"])))

    # A newer declaration of no reasoning supersedes stale, lower-priority requirements.
    control = values["thinking_control"]
    control_source = sources["thinking_control"]
    if control in ("none", "unsupported"):
        for field, disabled in (("thinking_required", False), ("supported_efforts", ())):
            if _PRIORITY[control_source] > _PRIORITY[sources[field]]:
                values[field], sources[field] = disabled, control_source
    # Derive choices only after applying overrides, including an explicit required=False.
    if sources["supported_modes"] == "fallback":
        if values["thinking_required"]:
            values["supported_modes"] = ("auto", "native_on")
        elif control not in ("none", "unsupported", "unknown"):
            values["supported_modes"] = get_args(ThinkingMode)
        sources["supported_modes"] = max(control_source, sources["thinking_required"], key=_PRIORITY.get)
    elif values["thinking_required"]:
        allowed = tuple(m for m in values["supported_modes"] if m in ("auto", "native_on"))
        values["supported_modes"] = allowed or ("auto",)
    return ModelCapabilities(**values, sources=sources)


def calibration_key(profile: ConnectionProfile) -> str:
    """A JSON tuple keeps IDs containing '/', ':', quotes or Unicode unambiguous."""
    vendor = profile.vendor or resolve_vendor_id(vars(profile))
    dialect = profile.vendor_dialect or resolve_dialect_id(vars(profile))
    return json.dumps([profile.provider_type, vendor, dialect, profile.id, profile.model_id],
                      ensure_ascii=False, separators=(",", ":"))
