"""Plan a complete-turn prefix for consolidation without advancing any cursor."""
from __future__ import annotations

from itertools import islice
from typing import Any, Literal, Sequence, Tuple

from backend.llm.contracts import WindowPlan

WINDOW_STRATEGIES = ("legacy_half", "watermark")
DEFAULT_HIGH_WATER_RATIO = 0.85
DEFAULT_LOW_WATER_RATIO = 0.65


def normalize_window_strategy(value: Any) -> Literal["legacy_half", "watermark"]:
    if isinstance(value, str) and value.strip().lower() == "watermark":
        return "watermark"
    return "legacy_half"


def _ratio(value: float, default: float) -> float:
    # Reject booleans, NaN and infinities as well as out-of-range settings.
    return value if type(value) in (int, float) and 0 < value <= 1 else default


def compute_watermark_bounds(
    max_window_turns: int, max_window_tokens: int, min_keep_turns: int,
    high_ratio: float = DEFAULT_HIGH_WATER_RATIO, low_ratio: float = DEFAULT_LOW_WATER_RATIO,
) -> Tuple[int, int, int, int]:
    """Return high/low tokens, then high/low turns, in WindowPlan field order."""
    high_ratio = _ratio(high_ratio, DEFAULT_HIGH_WATER_RATIO)
    low_ratio = _ratio(low_ratio, DEFAULT_LOW_WATER_RATIO)
    high_tokens = max(1, int(max_window_tokens * high_ratio))
    low_tokens = max(1, min(high_tokens, int(max_window_tokens * low_ratio)))
    high_turns = max(min_keep_turns + 1, int(max_window_turns * high_ratio))
    low_turns = max(min_keep_turns, min(high_turns - 1, int(max_window_turns * low_ratio)))
    return high_tokens, low_tokens, high_turns, low_turns


def plan_window_cut(
    completed_groups: Sequence[Tuple[int, int]], *,
    min_keep_turns: int, max_window_turns: int, max_window_tokens: int,
    strategy: str = "legacy_half", high_ratio: float = DEFAULT_HIGH_WATER_RATIO,
    low_ratio: float = DEFAULT_LOW_WATER_RATIO,
) -> WindowPlan:
    """Plan against oldest-first (row count, token count) groups of completed turns."""
    mode = normalize_window_strategy(strategy)
    minimum = max(12, min_keep_turns + 1)
    turns = len(completed_groups)
    cut = 0
    if mode == "legacy_half":
        # The low bounds are indicative only. Retry the oldest qualifying
        # window, even when the backlog has grown since the first attempt.
        high_tokens, high_turns = max_window_tokens, max_window_turns
        low_tokens = max(1, max_window_tokens // 2)
        low_turns = max(min_keep_turns, (max_window_turns + 1) // 2)
        tokens = 0
        for count, (_, cost) in enumerate(completed_groups, 1):
            tokens += cost
            if not cut and count >= minimum and (count >= high_turns or tokens >= high_tokens):
                cut = min(count - min_keep_turns, count // 2)
    else:
        tokens = sum(cost for _, cost in completed_groups)
        high_tokens, low_tokens, high_turns, low_turns = compute_watermark_bounds(
            max_window_turns, max_window_tokens, min_keep_turns, high_ratio, low_ratio)
        if turns >= minimum and (turns >= high_turns or tokens >= high_tokens):
            remaining = tokens
            # The keep floor wins even if one recent turn exceeds the budget.
            for _, cost in islice(completed_groups, turns - min_keep_turns):
                cut += 1
                remaining -= cost
                if turns - cut <= low_turns and remaining <= low_tokens:
                    break

    return WindowPlan(
        strategy=mode, should_seal=cut > 0, seal_group_count=cut,
        seal_row_count=sum(rows for rows, _ in islice(completed_groups, cut)),
        window_tokens=tokens, window_turns=turns,
        high_water_tokens=high_tokens, low_water_tokens=low_tokens,
        high_water_turns=high_turns, low_water_turns=low_turns,
    )
