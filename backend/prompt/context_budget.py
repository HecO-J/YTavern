"""Offline input estimates shared by interactive turns and background work."""
from __future__ import annotations

import json
from typing import Mapping

from backend.core.config_normalize import context_strategy_bounds
from backend.llm.contracts import ResolvedGeneration
from backend.prompt.token_cost import adaptive_safety_margin, text_token_stats


class ContextBudgetError(ValueError):
    def __init__(self):
        super().__init__("上下文长度超出本轮预算，请缩短消息、减少附件或检查模型窗口与回复上限。")


def read_calibration(db, profile) -> tuple[float, int]:
    """Prefer this connection's observation, including an observed ratio of one."""
    from backend.llm.capabilities import calibration_key

    key = calibration_key(profile)
    legacy = f"{profile.provider_type}:{profile.model_id}"
    with db.connect() as conn:
        row = conn.execute("""SELECT ema_ratio, samples FROM token_calibration
                              WHERE provider_key IN (?, ?) ORDER BY provider_key = ? DESC LIMIT 1""",
                           (key, legacy, key)).fetchone()
    return (float(row["ema_ratio"]), int(row["samples"])) if row else (1.0, 0)


_TOOL_FIELDS = frozenset((
    "tools", "functions", "tool_choice", "function_call", "parallel_tool_calls", "toolConfig", "tool_config",
    "function_declarations", "functionDeclarations",
))
_INPUT_FIELDS = _TOOL_FIELDS | {
    "response_format", "schema", "json_schema", "response_schema", "responseSchema", "response_json_schema",
    "responseJsonSchema", "guided_json", "structured_outputs", "output_format", "format",
}


def without_tools(options: Mapping) -> dict:
    """Remove chat tools and forced calls without editing user settings or schema properties."""
    body = {k: v for k, v in options.items() if k not in _TOOL_FIELDS}
    for wrapper in ("extra_body", "generationConfig", "generation_config", "chat_template_kwargs"):
        if isinstance(body.get(wrapper), Mapping):
            body[wrapper] = without_tools(body[wrapper])
    return body


def _input_definitions(body):
    fields = {k: v for k, v in body.items() if k in _INPUT_FIELDS and v is not None}
    for wrapper in ("generationConfig", "generation_config", "output_config", "text", "chat_template_kwargs"):
        if isinstance(body.get(wrapper), Mapping):
            nested = _input_definitions(body[wrapper])
            if nested:
                fields[wrapper] = nested
    return fields


def structured_input_cost(profile, output_tokens, scale=1.0):
    """Price the merged request once, including provider-specific schema containers."""
    if isinstance(output_tokens, ResolvedGeneration):
        body = {**output_tokens.extra_body, **output_tokens.vendor_body}
    else:
        body = getattr(profile, "extra_body", None)
        if not isinstance(body, Mapping):
            return 0
        if isinstance(body.get("extra_body"), Mapping):
            body = {**body, **body["extra_body"]}
    fields = _input_definitions(body)
    if not fields:
        return 0
    return _text_cost(json.dumps(fields, ensure_ascii=False, separators=(",", ":")), max(1.0, scale))


def positive_limit(value) -> int | None:
    if type(value) not in (int, str):
        return None
    try:
        n = int(value)
    except (ValueError, OverflowError, TypeError):
        return None
    return n if n > 0 else None


def history_row_limit(limits, windowed: bool) -> int:
    """Allow room for the song director, paired turns and automatic interjections."""
    if windowed:
        return max(96, 4 * (limits["max_window_turns"] + 6))
    # Even one-character messages consume format tokens in the envelope.
    return limits["max_context_tokens"] // 5 + 4


def _reserved_output(profile, output_tokens: int | ResolvedGeneration) -> int:
    # Resolved requests already include provider caps and any separate reasoning
    # allowance. Applying raw overrides again could undo a cap or count it twice.
    if isinstance(output_tokens, ResolvedGeneration):
        return output_tokens.reserved_output_tokens
    caps = getattr(profile, "capabilities", None)
    if getattr(caps, "output_includes_reasoning", True) is False:
        # Older callers supply only the preset length. Ask the dialect to resolve
        # its separate thinking budget, including toggles and provider bounds.
        from backend.llm.base import GenerationParams
        from backend.llm.generation import resolve_generation

        return resolve_generation(profile, GenerationParams(max_tokens=output_tokens)).reserved_output_tokens
    reserved = positive_limit(output_tokens) or 0
    extra = getattr(profile, "extra_body", None)
    if not isinstance(extra, Mapping):
        return reserved
    for options in (extra, extra.get("extra_body")):
        if not isinstance(options, Mapping):
            continue
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens"):
            reserved = max(reserved, positive_limit(options.get(key)) or 0)
        config = options.get("generationConfig")
        if isinstance(config, Mapping):
            reserved = max(reserved, positive_limit(config.get("maxOutputTokens")) or 0)
    return reserved


def budget_details(
    profile, output_tokens: int | ResolvedGeneration, target: int = 32000, *,
    window_strategy: str = "legacy_half", calibration_samples: int = 0, ema_ratio: float = 1.0,
) -> dict:
    """Keep nominal model capacities, the user's target and the actual input limit distinct."""
    caps = getattr(profile, "capabilities", None)
    shared = (positive_limit(getattr(profile, "context_window", None))
              or positive_limit(getattr(caps, "context_window", None)))
    separate = (positive_limit(getattr(profile, "input_token_limit", None))
                or positive_limit(getattr(caps, "input_token_limit", None)))
    fallback = not shared and not separate
    if fallback:
        shared = 32768
    reserved = _reserved_output(profile, output_tokens)
    # An input-only limit (e.g. Gemini) does not include the response. If both
    # limits are known, report the margin and source of the tighter constraint.
    constraints = []
    for field, size, charge in (("context_window", shared, reserved), ("input_token_limit", separate, 0)):
        if size:
            margin = adaptive_safety_margin(size, calibration_samples=calibration_samples, ema_ratio=ema_ratio)
            constraints.append((size - margin - charge, margin, field))
    capacity, margin, field = min(constraints)
    structured = structured_input_cost(profile, output_tokens, ema_ratio)
    source = "fallback" if fallback else getattr(caps, "sources", {}).get(field, "remote")
    context_cap, window_cap, turns_cap = context_strategy_bounds(window_strategy)
    return dict(
        target=target, input_limit=max(0, min(target, capacity) - structured),
        structured_input_tokens=structured,
        model_context_window=shared, model_input_limit=separate,
        reserved_output_tokens=reserved, safety_margin_tokens=margin, capacity_source=source,
        window_strategy=window_strategy, max_allowed_context_tokens=context_cap,
        max_allowed_window_tokens=window_cap, max_allowed_window_turns=turns_cap,
    )


def input_limit(
    profile, output_tokens: int | ResolvedGeneration, target: int = 32000, *,
    calibration_samples: int = 0, ema_ratio: float = 1.0,
) -> int:
    return budget_details(profile, output_tokens, target, calibration_samples=calibration_samples,
                          ema_ratio=ema_ratio)["input_limit"]


def _text_cost(text, scale: float):
    # The general estimator assigns 0.55 to punctuation and emoji alike.
    # Reserve at least two tokens per supplementary code point for this guard.
    if not text:
        return 0
    _, _, _, supplementary, raw = text_token_stats(text)
    return max(1, round(raw * scale)) + round(1.5 * supplementary)


def _content_cost(content, scale: float) -> int:
    if isinstance(content, str):
        return _text_cost(content, scale)
    return sum(1024 if block.get("type") == "image_url" else
               _text_cost(block.get("text", ""), scale) for block in content)


def estimate_input(messages, scale: float = 1.0) -> int:
    # Message separators, role tags and image encoding also occupy input.
    # A low EMA must not expand the safety envelope.
    return 3 + sum(5 + _content_cost(message["content"], max(1.0, scale)) for message in messages)


def _cut_index(history, excess: int, scale: float) -> int:
    """Return a safe new start, protecting the final user group and continuation."""
    cost = cut = 0
    for i, row in enumerate(history):
        if i and row.get("role") == "user":
            cut = i
            if cost >= excess:
                break
        cost += 5 + _text_cost(row.get("raw_content") or row.get("display_text") or "", max(1., scale))
        cost += 1024 * len(row.get("image_blocks") or [])
        cost += _content_cost(row.get("vision_blocks") or [], max(1., scale))
    return cut


def fit_request(render, history, song, compact_song, plugin, limit: int, scale: float, *, structured_tokens: int = 0):
    """Fit messages into their remaining allowance and report the entire model input."""
    report = dict(input_limit=limit + structured_tokens, message_input_limit=limit,
                  removed_for_capacity=0, song_reduced=False, plugin_omitted=False)
    while True:
        compiled = render(history, song, plugin)
        cost = max(compiled.total_estimated_tokens, estimate_input(compiled.messages, scale))
        if cost <= limit:
            # Both vendor context selection and subsequent EMA observations use
            # whole-request estimates. Add the reserved definitions exactly once.
            if structured_tokens:
                compiled.token_breakdown["structured_input"] = structured_tokens
                compiled.total_estimated_tokens += structured_tokens
            report.update(estimated_input=cost + structured_tokens,
                          retained_user_messages=sum(m["role"] == "user" for m in history))
            return compiled, report
        if song and not report["song_reduced"]:
            reduced = compact_song()
            if _text_cost(reduced, scale) < _text_cost(song, scale):
                report["song_reduced"] = True
                song = reduced
                continue
        if plugin:
            report["plugin_omitted"] = True
            plugin = ""
            continue
        cut = _cut_index(history, cost - limit, scale)
        if not cut:
            raise ContextBudgetError()
        report["removed_for_capacity"] += sum(m["role"] == "user" for m in history[:cut])
        history = history[cut:]
