"""Resolve a request once, before fitting history or serializing an adapter payload."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Optional, Sequence

from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.capabilities import resolve_capabilities
from backend.llm.catalog import lookup_catalog_entry
from backend.llm.contracts import ModelCapabilities, ResolvedGeneration
from backend.llm.vendors import resolve_dialect_id, resolve_vendor_id


_PROTECTED = {
    "messages", "input", "instructions", "contents", "system", "systemInstruction", "system_instruction",
    "model", "stream", "store", "extra_body",
}
_LENGTHS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens")
_SAMPLING = ("temperature", "top_p", "presence_penalty", "frequency_penalty")
_ALIASES = {
    "topP": "top_p", "presencePenalty": "presence_penalty", "frequencyPenalty": "frequency_penalty",
    "stopSequences": "stop", "stop_sequences": "stop", "thinkingBudget": "thinking_budget",
    "thinkingLevel": "thinking_level", "includeThoughts": "include_thoughts",
}
_BETA = "context-1m-2025-08-07"
RESPONSES_STATE_FIELDS = frozenset(("conversation", "previous_response_id"))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _integer(value: Any) -> Optional[int]:
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 18:
        try:
            return int(value)
        except ValueError:
            pass
    return None


def _length_field(protocol: str, caps: ModelCapabilities) -> str:
    if protocol == "openai_responses":
        return "max_output_tokens"
    if protocol == "gemini":
        return "maxOutputTokens"
    if protocol == "anthropic":
        return "max_tokens"
    return "max_completion_tokens" if caps.output_length_field == "max_completion_tokens" else "max_tokens"


@dataclass
class _Options:
    """Consume aliases at each layer so a later spelling wins over an earlier one."""

    length: int
    length_field: str
    sampling: dict[str, Any]
    body: dict[str, Any] = field(default_factory=dict)
    gemini_config: dict[str, Any] = field(default_factory=dict)
    enabled: Optional[bool] = None
    explicit_auto: bool = False
    effort: Optional[str] = None
    budget: Optional[int] = None
    level: Optional[str] = None
    clear_thinking: Optional[bool] = None

    def merge(self, source: Mapping[str, Any], *, config: bool = False) -> None:
        target = self.gemini_config if config else self.body
        for name in (self.length_field, *_LENGTHS):
            length = _integer(source.get(name))
            if length is not None and length > 0:
                self.length = length
                break
        for key, value in source.items():
            name = _ALIASES.get(key, key)
            if name in _PROTECTED or name in _LENGTHS or value is None:
                continue
            if name in self.sampling:
                self.sampling[name] = value
            elif name == "generationConfig":
                if not config and self.length_field == "maxOutputTokens":
                    self.merge(_mapping(value), config=True)
            elif name in ("thinkingConfig", "thinking_config"):
                nested = _mapping(value)
                budget = _integer(nested.get("thinkingBudget", nested.get("thinking_budget")))
                if budget is not None:
                    self.budget = budget
                self.level = nested.get("thinkingLevel", nested.get("thinking_level", self.level))
            elif name == "thinking":
                nested = _mapping(value)
                kind = nested.get("type", value)
                if isinstance(kind, bool):
                    self.enabled = kind
                elif kind in ("enabled", "adaptive", "disabled", "auto"):
                    self.explicit_auto = kind == "auto"
                    self.enabled = None if kind == "auto" else kind != "disabled"
                if "budget_tokens" in nested:
                    self.budget = _integer(nested["budget_tokens"])
                if type(nested.get("clear_thinking")) is bool:
                    self.clear_thinking = nested["clear_thinking"]
            elif name in ("reasoning", "output_config", "chat_template_kwargs"):
                nested = {k: v for k, v in _mapping(value).items() if k not in _PROTECTED}
                toggle = nested.pop("enable_thinking" if name == "chat_template_kwargs" else "enabled", None)
                if type(toggle) is bool:
                    self.enabled = toggle
                if "effort" in nested:
                    self.effort = nested.pop("effort")
                if nested and name != "reasoning":
                    target[name] = nested
            elif name in ("enable_thinking", "thinking_enabled"):
                if type(value) is bool:
                    self.enabled = value
            elif name == "reasoning_effort":
                self.effort = value
            elif name == "thinking_budget":
                self.budget = _integer(value)
            elif name == "thinking_level":
                self.level = value
            elif name == "clear_thinking":
                if type(value) is bool:
                    self.clear_thinking = value
            elif name not in ("include_thoughts", "thinking_mode", "generation_config"):
                target[name] = value


def _collect(profile: ConnectionProfile, params: GenerationParams, caps: ModelCapabilities, purpose: str) -> _Options:
    length = max(1, _integer(params.max_tokens) or 1)
    options = _Options(length, _length_field(profile.provider_type, caps),
                       {key: getattr(params, key) for key in (*_SAMPLING, "stop")})
    for source in (profile.extra_body, params.extra_params):
        options.merge(source)
        options.merge(_mapping(source.get("extra_body")))
    if purpose in ("test_quick", "test_configured"):
        options.length = min(length, options.length, 200 if purpose == "test_quick" else 300)
    for maximum in (profile.output_token_limit, caps.output_token_limit):
        limit = _integer(maximum)
        if limit and limit > 0:
            options.length = min(options.length, limit)
    if profile.provider_type != "openai_compat":
        options.body.pop("stream_options", None)
    if profile.provider_type == "openai_responses":
        for name in RESPONSES_STATE_FIELDS:
            options.body.pop(name, None)
    return options


@dataclass
class _Thinking:
    enabled: Optional[bool]
    effort: Optional[str] = None
    budget: Optional[int] = None
    level: Optional[str] = None
    body: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _choice(value: Any, choices: Sequence[str]) -> Optional[str]:
    key = value.strip().lower() if isinstance(value, str) else ""
    return key if key in choices else None


def _lowest(choices: Sequence[str]) -> Optional[str]:
    return next((v for v in ("minimal", "low", "medium", "high", "xhigh", "max") if v in choices),
                next((v for v in choices if v != "none"), None))


def _intent(options: _Options, caps: ModelCapabilities, mode: str) -> _Thinking:
    control = caps.thinking_control
    efforts = caps.supported_efforts
    effort = _choice(options.effort, efforts)
    enabled = options.enabled
    if mode == "native_on":
        enabled = True
    elif mode in ("native_off", "tag_fallback"):
        enabled = False
    elif enabled is None:
        if effort:
            enabled = effort != "none"
        elif control == "thinking_level" and options.level:
            enabled = True
        elif control in ("thinking_budget", "enable_thinking") and options.budget is not None:
            enabled = options.budget != 0
    if caps.thinking_required:
        if enabled is False:
            effort = _lowest(efforts)
        enabled = True
    elif control in ("none", "unknown", "unsupported", ""):
        return _Thinking(None)
    if enabled is not True or effort == "none":
        effort = None
    return _Thinking(enabled, effort)


def _anthropic(state: _Thinking, opts: _Options, caps: ModelCapabilities, mode: str) -> None:
    if state.enabled is None:
        return
    if state.enabled and caps.thinking_control == "adaptive":
        state.body["thinking"] = {"type": "adaptive"}
        state.effort = state.effort or _choice("medium", caps.supported_efforts) or _lowest(caps.supported_efforts)
        if state.effort:
            state.body["output_config"] = {**opts.body.pop("output_config", {}), "effort": state.effort}
        return
    state.effort = None
    if state.enabled:
        budget = 1024 if opts.budget is None else opts.budget
        if 1024 <= budget < opts.length:
            state.budget = budget
            state.body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            return
        if mode == "native_on" or caps.thinking_required:
            state.warnings.append("Claude 思考预算须满足 1024 ≤ budget_tokens < max_tokens，已保留原输出上限。")
        state.enabled = None if caps.thinking_required else False
    if state.enabled is False:
        state.body["thinking"] = {"type": "disabled"}


def _gemini(state: _Thinking, opts: _Options, caps: ModelCapabilities, mode: str) -> None:
    if state.enabled is None:
        return
    config = {}
    if caps.thinking_control == "thinking_level":
        levels = caps.supported_efforts
        level = _choice(opts.level, levels) or state.effort or _choice("medium", levels)
        if mode in ("native_off", "tag_fallback") or opts.enabled is False:
            level = _lowest(levels)
        state.level = level or _lowest(levels)
        if state.level:
            config["thinkingLevel"] = state.level
    elif caps.thinking_control == "thinking_budget":
        budget = opts.budget
        if not state.enabled:
            budget = 0
        elif caps.thinking_required and (mode in ("native_off", "tag_fallback") or budget == 0):
            budget = 128
        elif budget is None or budget == 0 or budget < -1:
            budget = 1024
        state.budget = budget
        config["thinkingBudget"] = budget
    state.effort = None
    if state.enabled:
        config["includeThoughts"] = True
    if config:
        opts.gemini_config["thinkingConfig"] = config


def _compatible(state: _Thinking, opts: _Options, caps: ModelCapabilities, dialect: str, responses: bool) -> None:
    enabled, effort = state.enabled, state.effort
    control = caps.thinking_control
    state.effort = None
    kwargs = opts.body.pop("chat_template_kwargs", {})
    if enabled is None:
        if (not responses and dialect == "doubao" and opts.explicit_auto
                and control == "thinking_toggle" and "auto" in caps.supported_modes):
            state.body["thinking"] = {"type": "auto"}
        return
    effort_only = dialect in ("openai", "minimax", "xai", "standard") or (
        dialect in ("kimi", "zhipu") and control == "reasoning_effort"
    )
    if responses or effort_only:
        if control != "reasoning_effort" and not caps.supported_efforts:
            return
        if enabled:
            effort = effort or _choice("medium", caps.supported_efforts) or _lowest(caps.supported_efforts)
        else:
            effort = _choice("none", caps.supported_efforts)
        if effort:
            state.effort = effort
            if responses:
                state.body["reasoning"] = {"effort": effort, **({"summary": "auto"} if enabled else {})}
            else:
                state.body["reasoning_effort"] = effort
    elif dialect in ("deepseek", "doubao", "kimi", "zhipu"):
        thinking = {"type": "enabled" if enabled else "disabled"}
        if dialect == "zhipu" and opts.clear_thinking is not None:
            thinking["clear_thinking"] = opts.clear_thinking
        state.body["thinking"] = thinking
        if enabled and effort and dialect in ("deepseek", "zhipu"):
            state.effort = effort
            state.body["reasoning_effort"] = effort
    elif dialect in ("qwen", "siliconflow"):
        state.body["enable_thinking"] = enabled
        if enabled:
            budget = opts.budget
            if dialect == "siliconflow":
                budget = 1024 if budget is None else budget
                if not 128 <= budget <= 32768:
                    state.warnings.append("硅基流动的 thinking_budget 已限制在 128–32768。")
                    budget = min(32768, max(128, budget))
            if budget is not None and budget > 0:
                state.budget = budget
                state.body["thinking_budget"] = budget
            elif dialect == "qwen" and effort:
                state.effort = effort
                state.body["reasoning_effort"] = effort
    elif dialect == "openrouter":
        state.effort = effort if enabled else None
        state.body["reasoning"] = {"effort": effort} if enabled and effort else {"enabled": enabled}
    elif dialect == "vllm":
        state.body["chat_template_kwargs"] = {**kwargs, "enable_thinking": enabled}


def _sampling(
    opts: _Options, state: _Thinking, caps: ModelCapabilities, protocol: str, dialect: str,
) -> dict[str, Any]:
    values = opts.sampling
    values.update(caps.forced_parameters)
    ignored = set(caps.ignored_parameters)
    if protocol == "openai_responses":
        ignored.update(("presence_penalty", "frequency_penalty", "stop"))
    elif protocol == "anthropic":
        ignored.update(("presence_penalty", "frequency_penalty"))
        if state.enabled:
            values["temperature"] = 1.0
    if state.enabled and protocol in ("openai_compat", "openai_responses"):
        if dialect == "deepseek":
            ignored.update(("temperature", "presence_penalty", "frequency_penalty"))
        elif dialect == "kimi" and caps.thinking_control == "thinking_toggle":
            ignored.update(_SAMPLING)
        elif dialect == "xai":
            ignored.update(("presence_penalty", "frequency_penalty", "stop"))
        elif dialect == "openai" or protocol == "openai_responses":
            ignored.update((*_SAMPLING, "stop", "logprobs", "top_logprobs"))
    for name in ignored:
        values[name] = None
        opts.body.pop(name, None)
        opts.gemini_config.pop(name, None)
    for name in _SAMPLING:
        number = values[name]
        if type(number) not in (int, float) or not -1e308 <= number <= 1e308 or not math.isfinite(number):
            values[name] = None
    if protocol == "anthropic" and values["temperature"] is not None:
        values["top_p"] = None
    stop = values["stop"]
    if isinstance(stop, str):
        stop = [stop]
    values["stop"] = tuple(s for s in stop if isinstance(s, str) and s) if isinstance(stop, (list, tuple)) else ()
    return values


def _headers(
    profile: ConnectionProfile, caps: ModelCapabilities, estimated_input_tokens: int,
) -> tuple[dict[str, str], Optional[str]]:
    headers = dict(profile.extra_headers)
    if (profile.provider_type != "anthropic" or caps.long_context_mode != "gateway_beta"
            or estimated_input_tokens <= 200_000):
        return headers, None
    beta = []
    for key in list(headers):
        if key.lower() == "anthropic-beta":
            beta.extend(name.strip() for name in headers.pop(key).split(",") if name.strip())
    headers["anthropic-beta"] = ",".join(dict.fromkeys([*beta, _BETA]))
    return headers, _BETA


def resolve_generation(
    profile: ConnectionProfile, params: GenerationParams, *, purpose: Optional[str] = None,
    messages: Optional[Sequence[Mapping[str, Any]]] = None, estimated_input_tokens: int = 0,
) -> ResolvedGeneration:
    """The caller serializes the typed length/sampling fields and the two disjoint bodies.

    Gemini's generationConfig is nested, so its complete wire value lives in vendor_body.
    No conversation data is copied into options or needed to estimate output.
    """
    protocol = profile.provider_type
    provider = vars(profile)
    vendor, dialect = resolve_vendor_id(provider), resolve_dialect_id(provider)
    caps = profile.capabilities or resolve_capabilities(provider, model_id=profile.model_id)
    purpose = purpose or params.purpose
    quick = purpose == "test_quick"
    mode = "native_off" if quick else profile.thinking_mode
    opts = _collect(profile, params, caps, purpose)
    if dialect == "qwen" and (opts.budget or 0) > 0:
        opts.effort = None
    state = _intent(opts, caps, mode)
    if (mode == "auto" and state.enabled is not False and state.effort is None
            and caps.thinking_control == "reasoning_effort"):
        entry = lookup_catalog_entry(vendor, dialect, protocol, profile.model_id)
        if entry and entry.default_effort:
            # A gateway can narrow the effort choices without changing the model's default mode.
            state.enabled = True
            preferred = (entry.default_effort, "medium", "low", "high", *caps.supported_efforts)
            state.effort = next((level for level in preferred
                                 if level != "none" and level in caps.supported_efforts), None)
    if protocol != "anthropic":
        opts.body.pop("output_config", None)
    if protocol != "openai_compat" or dialect != "vllm":
        opts.body.pop("chat_template_kwargs", None)
    if protocol == "anthropic":
        _anthropic(state, opts, caps, mode)
    elif protocol == "gemini":
        _gemini(state, opts, caps, mode)
    else:
        _compatible(state, opts, caps, dialect, protocol == "openai_responses")

    sampling = _sampling(opts, state, caps, protocol, dialect)
    if protocol == "gemini":
        config = opts.gemini_config
        config["maxOutputTokens"] = opts.length
        for name in ("temperature", "topP", "presencePenalty", "frequencyPenalty"):
            value = sampling[_ALIASES.get(name, name)]
            if value is not None:
                config[name] = value
        if sampling["stop"]:
            config["stopSequences"] = list(sampling["stop"])
        state.body["generationConfig"] = config

    headers, beta = _headers(profile, caps, estimated_input_tokens)
    reserved = opts.length
    if not caps.output_includes_reasoning and state.enabled and state.budget:
        reserved += max(0, state.budget)
    return ResolvedGeneration(
        model_id=profile.model_id, protocol=protocol, vendor=vendor, vendor_dialect=dialect, purpose=purpose,
        max_output_tokens=opts.length, output_length_field=opts.length_field, reserved_output_tokens=reserved,
        temperature=sampling["temperature"], top_p=sampling["top_p"], presence_penalty=sampling["presence_penalty"],
        frequency_penalty=sampling["frequency_penalty"], stop=sampling["stop"],
        thinking_enabled=state.enabled, reasoning_effort=state.effort, thinking_budget=state.budget,
        thinking_level=state.level, include_thoughts=protocol == "gemini" and state.enabled is True,
        soft_content_char_limit=120 if quick else params.soft_content_char_limit, extra_headers=headers,
        extra_body=opts.body, vendor_body=state.body, long_context_beta=beta,
        deep_thinking=bool(state.enabled and not quick and (
            mode == "native_on" or caps.thinking_required or state.effort in ("high", "xhigh", "max")
            or state.level == "high" or (state.budget or 0) >= 4096)),
        warnings=tuple(state.warnings),
    )
