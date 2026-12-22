"""Offline input estimates shared by interactive turns and background work."""
from __future__ import annotations

import re

from backend.prompt.preset_manager import estimate_tokens_offline

_ASTRAL = re.compile(r"[\U00010000-\U0010ffff]")


class ContextBudgetError(ValueError):
    def __init__(self):
        super().__init__("上下文长度超出本轮预算，请缩短消息、减少附件或检查模型窗口与回复上限。")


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


def input_limit(profile, output_tokens: int, target: int = 32000) -> int:
    """Reserve replies only in shared windows. Keep room for tokenizer variance."""
    shared = positive_limit(getattr(profile, "context_window", None))
    separate = positive_limit(getattr(profile, "input_token_limit", None))
    if not shared and not separate:
        shared = 32768
    extra = getattr(profile, "extra_body", {}) or {}
    for options in (extra, extra.get("extra_body"), extra.get("generationConfig")):
        if isinstance(options, dict):
            for key in ("max_tokens", "max_completion_tokens", "maxOutputTokens"):
                output_tokens = max(output_tokens, positive_limit(options.get(key)) or 0)
    for size, reserved in ((shared, output_tokens), (separate, 0)):
        if size:
            margin = min(2048, max(64, size // 20))
            target = min(target, size - margin - max(0, reserved))
    return max(0, target)


def _text_cost(text, scale: float):
    # The general estimator assigns 0.55 to punctuation and emoji alike.
    # Reserve at least two tokens per supplementary code point for this guard.
    return estimate_tokens_offline(text, scale) + round(1.5 * len(_ASTRAL.findall(text)))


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


def fit_request(render, history, song, compact_song, plugin, limit: int, scale: float):
    """Re-render after a cut so world triggers and references match the retained turns."""
    report = dict(input_limit=limit, removed_for_capacity=0, song_reduced=False, plugin_omitted=False)
    while True:
        compiled = render(history, song, plugin)
        cost = max(compiled.total_estimated_tokens, estimate_input(compiled.messages, scale))
        if cost <= limit:
            report.update(estimated_input=cost,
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
