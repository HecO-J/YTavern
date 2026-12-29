"""Offline checks for complete-turn sealing plans."""
from __future__ import annotations

import unittest

from backend.llm.contracts import WindowPlan
from backend.memory.window_policy import (
    WINDOW_STRATEGIES, compute_watermark_bounds, normalize_window_strategy, plan_window_cut,
)


class WindowSettingsTests(unittest.TestCase):
    def test_unknown_strategy_falls_back_to_legacy(self):
        self.assertEqual(WINDOW_STRATEGIES, ("legacy_half", "watermark"))
        self.assertEqual(normalize_window_strategy(" Watermark "), "watermark")
        for value in (None, False, "", "other", ["watermark"]):
            with self.subTest(value=value):
                self.assertEqual(normalize_window_strategy(value), "legacy_half")
        plan = plan_window_cut([(2, 10)] * 68, min_keep_turns=6, max_window_turns=80,
                               max_window_tokens=16000, strategy="other")
        self.assertEqual((plan.strategy, plan.should_seal), ("legacy_half", False))

    def test_bad_ratios_use_defaults_independently(self):
        for bad in (None, "bad", True, 0, -0.1, 1.1, float("nan"), float("inf")):
            with self.subTest(value=bad):
                self.assertEqual(compute_watermark_bounds(100, 1000, 6, bad, 0.5),
                                 (850, 500, 85, 50))
                self.assertEqual(compute_watermark_bounds(100, 1000, 6, 0.9, bad),
                                 (900, 650, 90, 65))

    def test_inverted_and_tiny_bounds_respect_keep_floor(self):
        self.assertEqual(compute_watermark_bounds(100, 1000, 6, 0.5, 0.9), (500, 500, 50, 49))
        self.assertEqual(compute_watermark_bounds(12, 1, 11), (1, 1, 12, 11))


class LegacyWindowTests(unittest.TestCase):
    def test_both_strategies_wait_for_twelve_turns_and_room_above_keep(self):
        for strategy in WINDOW_STRATEGIES:
            for turns, keep in ((0, 6), (11, 6), (12, 12), (20, 20)):
                with self.subTest(strategy=strategy, turns=turns, keep=keep):
                    plan = plan_window_cut([(2, 100)] * turns, strategy=strategy,
                                           min_keep_turns=keep, max_window_turns=80, max_window_tokens=1)
                    self.assertEqual((plan.should_seal, plan.seal_group_count, plan.seal_row_count),
                                     (False, 0, 0))

    def test_default_half_window_and_oldest_token_limited_retry(self):
        groups = [(2, 10)] * 80
        limits = dict(min_keep_turns=6, max_window_turns=80, max_window_tokens=16000)
        self.assertFalse(plan_window_cut(groups[:-1], **limits).should_seal)
        plan = plan_window_cut(groups, **limits)
        self.assertIsInstance(plan, WindowPlan)
        self.assertEqual((plan.strategy, plan.should_seal), ("legacy_half", True))
        self.assertEqual((plan.seal_group_count, plan.seal_row_count), (40, 80))

        limits["max_window_tokens"] = 1
        retry = plan_window_cut(groups, **limits)
        self.assertEqual((retry.seal_group_count, retry.seal_row_count), (6, 12))
        self.assertEqual((retry.window_turns, retry.window_tokens), (80, 800))

    def test_greeting_and_four_proactive_rows_belong_to_the_next_reply(self):
        groups = [(3, 10)] * 5 + [(2, 10)] * 7
        plan = plan_window_cut(groups, strategy="legacy_half", min_keep_turns=6,
                               max_window_turns=12, max_window_tokens=16000)
        self.assertEqual((plan.seal_group_count, plan.seal_row_count), (6, 17))

    def test_custom_keep_and_odd_backlog(self):
        for count, keep, limit, budget, expected in (
            (12, 10, 12, 1, 2), (20, 12, 20, 1, 1), (30, 6, 15, 16000, 7),
        ):
            with self.subTest(count=count, keep=keep):
                plan = plan_window_cut([(2, 10)] * count, min_keep_turns=keep,
                                       max_window_turns=limit, max_window_tokens=budget)
                self.assertEqual(plan.seal_group_count, expected)


class WatermarkTests(unittest.TestCase):
    def test_stable_prefix_until_high_water_then_one_cut_to_low_water(self):
        limits = dict(strategy="watermark", min_keep_turns=6,
                      max_window_turns=100, max_window_tokens=10000)
        groups = [(2, 100)] * 85
        for turns in range(65, 85):
            plan = plan_window_cut(groups[:turns], **limits)
            self.assertEqual((plan.should_seal, plan.seal_group_count, plan.seal_row_count),
                             (False, 0, 0))
        self.assertEqual(plan_window_cut(groups, **limits), WindowPlan(
            strategy="watermark", should_seal=True, seal_group_count=20, seal_row_count=40,
            window_tokens=8500, window_turns=85, high_water_tokens=8500, low_water_tokens=6500,
            high_water_turns=85, low_water_turns=65,
        ))

    def test_token_trigger_counts_only_the_shortest_complete_prefix(self):
        limits = dict(strategy="watermark", min_keep_turns=6, max_window_turns=100,
                      max_window_tokens=1000, high_ratio=0.8, low_ratio=0.5)
        groups = [(3, 75), (2, 224), (4, 1)] + [(2, 50)] * 10
        below = groups[:-1] + [(2, 49)]
        self.assertFalse(plan_window_cut(below, **limits).should_seal)
        plan = plan_window_cut(groups, **limits)
        self.assertEqual((plan.seal_group_count, plan.seal_row_count), (3, 9))
        self.assertFalse(plan_window_cut(groups[plan.seal_group_count:], **limits).should_seal)

    def test_turn_trigger_must_also_clear_token_low_water(self):
        # At 17 turns only four must go for the turn limit. Removing five
        # still leaves 651 tokens, one over the token target.
        groups = [(2, 10)] * 5 + [(2, 1)] + [(2, 50)] * 10 + [(2, 150)]
        plan = plan_window_cut(groups, strategy="watermark", min_keep_turns=6,
                               max_window_turns=20, max_window_tokens=1000)
        self.assertEqual((plan.window_tokens, plan.seal_group_count), (701, 6))

    def test_oversized_recent_turn_cannot_evict_the_minimum(self):
        groups = [(2, 1)] * 11 + [(2, 1_000_000)]
        plan = plan_window_cut(groups, strategy="watermark", min_keep_turns=10,
                               max_window_turns=80, max_window_tokens=16000)
        self.assertEqual((plan.should_seal, plan.seal_group_count, plan.seal_row_count), (True, 2, 4))

    def test_equal_token_bounds_still_seal_one_complete_group(self):
        plan = plan_window_cut([(3, 0)] + [(2, 0)] * 10 + [(2, 1)], strategy="watermark",
                               min_keep_turns=6, max_window_turns=80, max_window_tokens=1)
        self.assertEqual((plan.seal_group_count, plan.seal_row_count), (1, 3))

    def test_one_million_context_exact_token_boundary(self):
        limits = dict(strategy="watermark", min_keep_turns=6,
                      max_window_turns=2560, max_window_tokens=524288)
        groups = [(3, 104857)] + [(2, 340)] * 1000
        below = plan_window_cut(groups + [(2, 786)], **limits)
        self.assertEqual((below.window_tokens, below.should_seal), (445643, False))
        at_high = plan_window_cut(groups + [(2, 787)], **limits)
        self.assertEqual((at_high.seal_group_count, at_high.seal_row_count), (1, 3))

    def test_one_million_context_turn_boundary_and_full_backlog(self):
        limits = dict(strategy="watermark", min_keep_turns=6,
                      max_window_turns=2560, max_window_tokens=524288)
        self.assertEqual(compute_watermark_bounds(2560, 524288, 6), (445644, 340787, 2176, 1664))
        groups = [(2, 204)] * 2559 + [(2, 2252)]
        self.assertFalse(plan_window_cut(groups[:2175], **limits).should_seal)
        self.assertEqual(plan_window_cut(groups[:2176], **limits).seal_group_count, 512)
        plan = plan_window_cut(groups, **limits)
        self.assertEqual((plan.window_turns, plan.window_tokens), (2560, 524288))
        self.assertEqual((plan.seal_group_count, plan.seal_row_count), (900, 1800))


if __name__ == "__main__":
    unittest.main()
