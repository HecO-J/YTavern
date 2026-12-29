"""Offline compatibility and workbench checks for opt-in long contexts."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.core.config_manager import load_user_config, migrate_and_save_config, update_user_config
from backend.core.config_normalize import context_limits, context_strategy_bounds
from backend.llm.base import ConnectionProfile, GenerationParams, StreamChunk
from backend.llm.capabilities import calibration_key, resolve_capabilities
from backend.llm.generation import resolve_generation
from backend.memory.sleep_budget import (
    SleepBudget, consolidation_messages, extraction_batch, extraction_prefix, fits, reflection_batch,
)
from backend.memory.sleep_consolidator import _ask
from backend.prompt import token_cost
from backend.prompt.context_budget import ContextBudgetError, budget_details, estimate_input, input_limit
from backend.prompt.preset_manager import estimate_tokens, estimate_tokens_offline
from backend.routes.chat import ContextDraft
from backend.services.sleep_scheduler import summary_target
from backend.services.turn_commit import _calibrate
from tools.living_memory_chat_cases import LIVE_TEXT, LivingMemoryChatFixture


MILLION = 1_048_576
LARGE_DRAFT = dict(window_strategy="watermark", max_context_tokens=MILLION,
                   max_window_tokens=MILLION, max_window_turns=2_560)


class PolicyTests(unittest.TestCase):
    def test_explicit_32k_summary_survives_a_smaller_legacy_chat_window(self):
        settings = dict(window_strategy="legacy_half", max_context_tokens=8192)
        self.assertEqual(summary_target(context_limits(settings)), 8192)
        settings["summarizer_max_context_tokens"] = 32_000
        self.assertEqual(summary_target(context_limits(settings)), 32_000)

    def test_only_watermark_unlocks_the_larger_limits(self):
        self.assertEqual(context_strategy_bounds("legacy_half"), (131_072, 131_072, 512))
        self.assertEqual(context_strategy_bounds("watermark"), (MILLION, MILLION, 2_560))
        for size in (131_072, 262_144, MILLION, MILLION + 1):
            with self.subTest(size=size):
                limits = context_limits(dict(LARGE_DRAFT, max_context_tokens=str(size),
                                             max_window_tokens=size, max_window_turns=2_561))
                self.assertEqual(limits["max_context_tokens"], min(size, MILLION))
                self.assertEqual(limits["max_window_tokens"], min(size, MILLION))
                self.assertEqual(limits["max_window_turns"], 2_560)
                self.assertEqual(limits["summarizer_max_context_tokens"], 32_000)
        for strategy in ("legacy_half", None, "unknown", ["watermark"]):
            with self.subTest(strategy=strategy):
                limits = context_limits(dict(LARGE_DRAFT, window_strategy=strategy, min_keep_turns_v2=999))
                self.assertEqual(limits["window_strategy"], "legacy_half")
                self.assertEqual((limits["max_context_tokens"], limits["max_window_tokens"],
                                  limits["max_window_turns"], limits["min_keep_turns_v2"]),
                                 (131_072, 131_072, 512, 511))

    def test_summary_default_is_distinct_from_invalid_and_explicit_targets(self):
        self.assertEqual(context_limits(dict(max_context_tokens=8192))["summarizer_max_context_tokens"], 8192)
        for raw, expected in ((True, 32_000), (None, 32_000), ("bad", 32_000), (1, 2048),
                              ("65536", 65_536), (MILLION, 131_072)):
            with self.subTest(raw=raw):
                settings = dict(max_context_tokens=8192, summarizer_max_context_tokens=raw)
                self.assertEqual(context_limits(settings)["summarizer_max_context_tokens"], expected)

    def test_healthy_old_config_keeps_its_summary_cost_and_bytes_until_save(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for target in (8192, 16_384, 131_072):
            with self.subTest(target=target):
                path = root / f"{target}.json"
                cfg = migrate_and_save_config(path)
                old = cfg["memory_settings"]
                old.pop("window_strategy")
                old.pop("summarizer_max_context_tokens")
                old["max_context_tokens"] = target
                path.write_text(json.dumps(cfg, indent=3), encoding="utf-8")
                before = path.read_bytes()
                with patch("backend.core.config_manager.write_document") as write:
                    for load in (migrate_and_save_config, load_user_config):
                        memory = load(path)["memory_settings"]
                        self.assertEqual(memory["window_strategy"], "legacy_half")
                        self.assertEqual(memory["summarizer_max_context_tokens"], min(target, 32_000))
                    write.assert_not_called()
                self.assertEqual(path.read_bytes(), before)
                update_user_config({"memory_settings": LARGE_DRAFT}, path)
                saved = load_user_config(path)["memory_settings"]
                self.assertEqual({key: saved[key] for key in LARGE_DRAFT}, LARGE_DRAFT)
                self.assertEqual(saved["summarizer_max_context_tokens"], min(target, 32_000))

    def test_draft_uses_explicit_or_saved_strategy_and_rejects_invalid_fields(self):
        self.assertEqual(ContextDraft(**LARGE_DRAFT).max_window_turns, 2_560)
        with patch("backend.routes.chat.load_user_config", return_value={"memory_settings": LARGE_DRAFT}):
            self.assertEqual(ContextDraft(max_context_tokens=MILLION).max_context_tokens, MILLION)
            for key, value in (("max_window_turns", 513), ("max_window_tokens", 131_073),
                               ("max_context_tokens", 131_073)):
                with self.assertRaises(ValidationError):
                    ContextDraft(window_strategy="legacy_half", **{key: value})
        with patch("backend.routes.chat.load_user_config",
                   return_value={"memory_settings": {"window_strategy": "legacy_half"}}):
            with self.assertRaises(ValidationError):
                ContextDraft(max_window_turns=513)
        for key, value in (("max_context_tokens", MILLION + 1), ("max_window_tokens", MILLION + 1),
                           ("max_window_turns", 2561), ("window_strategy", "bad"), ("unknown", 1),
                           ("summarizer_max_context_tokens", 2047), ("summarizer_max_context_tokens", 131_073),
                           ("summarizer_max_context_tokens", "8192")):
            with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                ContextDraft(**{**LARGE_DRAFT, key: value})


class BudgetTests(unittest.TestCase):
    def test_provider_definitions_consume_target_and_capacity_exactly_once(self):
        schema = dict(type="object", description="项目" * 700)
        for protocol, body in (
            ("openai_compat", {"tools": [dict(type="function", function=schema)]}),
            ("openai_compat", {"functions": [schema]}),
            ("openai_compat", {"response_format": {"type": "json_schema", "json_schema": schema}}),
            ("openai_compat", {"json_schema": schema}),
            ("openai_compat", {"schema": {"description": "文" * 4000}}),
            ("openai_responses", {"text": {"format": schema}}),
            ("gemini", {"generationConfig": {"responseSchema": schema}}),
            ("anthropic", {"output_config": {"format": schema}}),
        ):
            with self.subTest(protocol=protocol, fields=list(body)):
                profile = ConnectionProfile("test", "test", provider_type=protocol, context_window=16_384,
                                            extra_body={"extra_body": body})
                resolved = resolve_generation(profile, GenerationParams(max_tokens=2048))
                wire = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
                charge = token_cost.estimate_text_tokens(wire, ema_ratio=1.6)
                for output in (2048, resolved):
                    report = budget_details(profile, output, 8192, ema_ratio=1.6)
                    self.assertEqual(report["structured_input_tokens"], charge)
                    self.assertEqual(report["input_limit"], 8192 - charge)
                    self.assertEqual(input_limit(profile, output, 32_000, ema_ratio=1.6),
                                     16_384 - 819 - 2048 - charge)

    def test_summary_scale_limits_adjudication_and_reflection_as_well_as_extraction(self):
        candidates = [dict(id=str(i), text_full="旧" * 120, subject_scope="user",
                           evidence_refs_json=json.dumps([{"date": "2032-04-01"}])) for i in range(30)]
        raw = reflection_batch("反思", candidates, [], 2048)
        budget = SleepBudget(2048, 1.6)
        scaled = reflection_batch("反思", candidates, [], budget)
        self.assertLess(len(scaled["memories"]), len(raw["memories"]))
        self.assertLessEqual(estimate_input(consolidation_messages("反思", scaled), 1.6), 2048)
        collisions = {"collisions": ["事实" * 800]}
        self.assertTrue(fits("裁决", collisions, 2048))
        self.assertFalse(fits("裁决", collisions, budget))
        with self.assertRaises(ContextBudgetError):
            asyncio.run(_ask(self.fail, "adjudicate", "裁决", collisions, budget))
        self.assertFalse(fits("裁决", collisions, SleepBudget(1200, .5)))

    def test_projection_and_exact_extraction_never_split_equal_sequence_groups(self):
        rows = [dict(id=str(i), role="assistant" if i % 2 else "user", source="chat", seq=seq,
                     display_text="文" * 120, raw_content="") for i, seq in enumerate((0, 1, 2, 3, 3, 4, 5, 6))]
        projected = extraction_prefix(rows, sum(token_cost.estimate_row_cost(r) for r in rows[:4]))
        self.assertEqual(projected, rows[:6])
        lines = [dict(id=row["id"], text=row["display_text"]) for row in rows]
        known = {row["id"] for row in rows}

        def extract(messages, budget):
            snap = SimpleNamespace(messages=messages, promises=[])
            return extraction_batch(snap, "提取", "今天", "", lines[:len(messages)], known, [], budget)

        _, partial = extract(rows[:4], 32_000)
        limit = estimate_input(consolidation_messages("提取", partial), 1.6)
        count, batch = extract(rows, SleepBudget(limit, 1.6))
        self.assertEqual(count, 2)
        self.assertEqual(batch["extract_ids"], ["0", "1"])
        rows[2]["seq"] = 1
        with self.assertRaises(ContextBudgetError):
            extract(rows, SleepBudget(limit, 1.6))

    def test_assistant_tails_complete_a_sequence_unless_a_new_user_shares_it(self):
        rows = [dict(id=str(i), role=role, source=source, seq=seq, display_text="说话", raw_content="")
                for i, (role, source, seq) in enumerate((
                    ("user", "chat", 0), ("assistant", "chat", 1), ("assistant", "chat", 1),
                    ("assistant", "proactive", 1), ("user", "chat", 2), ("assistant", "chat", 3)))]
        self.assertEqual(extraction_prefix(iter(rows), 1), rows[:4])
        rows[4]["seq"] = 1
        self.assertEqual(extraction_prefix(iter(rows), 1), rows)
        self.assertFalse(extraction_prefix(iter(rows[:-1]), 1))

    def test_token_statistics_are_shared_across_scales_and_envelope_checks(self):
        text = "中a😺" * 10_000
        with patch.object(token_cost, "DEFAULT_TOKEN_COST_CACHE", token_cost.TokenCostCache()), \
                patch.object(token_cost, "_measure", wraps=token_cost._measure) as measure:
            self.assertEqual(estimate_tokens(text), 17_500)
            self.assertEqual(estimate_tokens_offline(text, scale=1.2), 21_000)
            self.assertEqual(estimate_input([{"content": text}], 1.2), 8 + 21_000 + 15_000)
            measure.assert_called_once()

    def test_long_margin_reflects_sample_count_and_drift(self):
        profile = SimpleNamespace(context_window=MILLION)
        for samples, ratio, margin in ((0, 1.0, 31_457), (5, 1.0, 20_971), (5, 1.3, 31_457), (2, .7, 32_768)):
            with self.subTest(samples=samples, ratio=ratio):
                limit = input_limit(profile, 8192, MILLION, calibration_samples=samples, ema_ratio=ratio)
                self.assertEqual(limit, MILLION - margin - 8192)
        profile.context_window = 131_072
        self.assertEqual(input_limit(profile, 8192, MILLION, ema_ratio=1.8), 131_072 - 2048 - 8192)

    def test_length_aliases_and_input_only_capacity(self):
        for options in ({"max_tokens": 4096}, {"max_completion_tokens": "4096"},
                        {"max_output_tokens": 4096}, {"generationConfig": {"maxOutputTokens": 4096}}):
            for body in (options, {"extra_body": options}):
                with self.subTest(body=body):
                    profile = SimpleNamespace(context_window=8192, extra_body=body)
                    self.assertEqual(input_limit(profile, 2048), 3687)
        profile = SimpleNamespace(input_token_limit=MILLION, extra_body={"generationConfig": {"maxOutputTokens": 8192}})
        report = budget_details(profile, 2048, MILLION, window_strategy="watermark")
        self.assertIsNone(report["model_context_window"])
        self.assertEqual(report["model_input_limit"], MILLION)
        self.assertEqual(report["reserved_output_tokens"], 8192)
        self.assertEqual(report["input_limit"], MILLION - 31_457)
        self.assertEqual(budget_details(SimpleNamespace(), 2048)["capacity_source"], "fallback")

    def test_resolved_length_reserves_separate_thinking_once(self):
        profile = ConnectionProfile(id="sf", name="fixture", vendor="siliconflow", model_id="example",
                                    thinking_mode="native_on", extra_body={"thinking_budget": 4096})
        profile.capabilities = resolve_capabilities(vars(profile), {"id": profile.model_id,
                                                                   "context_window_override": MILLION})
        resolved = resolve_generation(profile, GenerationParams(max_tokens=2048))
        for output in (resolved, 2048):
            report = budget_details(profile, output, MILLION, window_strategy="watermark")
            self.assertEqual(report["capacity_source"], "user")
            self.assertEqual(report["reserved_output_tokens"], 6144)
            self.assertEqual(report["input_limit"], MILLION - 31_457 - 6144)
        profile.extra_body["max_tokens"] = 65536
        self.assertEqual(input_limit(profile, resolved, MILLION), MILLION - 31_457 - 6144)


class InspectAndCalibrationTests(LivingMemoryChatFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(self.rt.memory.retriever_v2.embedder, "is_ready", return_value=False))

    def test_chat_prunes_history_after_tool_reservation_and_rejects_oversize_schema(self):
        self.cfg["memory_settings"].update(auto_summarize=False, max_context_tokens=32_000, recall_mode="off")
        for i in range(12):
            self.send(f"原文{i}" + "稿" * 1000, "答" * 1000)
        baseline, _ = self.compile("继续")
        body = {"tools": [dict(name="search", description="选项" * 9_000)]}
        self.cfg["providers"][0]["extra_body"] = body
        bundle, compiled = self.compile("继续")
        report = bundle["context_budget"]
        cost = token_cost.estimate_text_tokens(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
        self.assertEqual(report["input_limit"], 32_000)
        self.assertEqual(report["message_input_limit"], 32_000 - cost)
        self.assertEqual(report["estimated_input"], estimate_input(compiled.messages) + cost)
        self.assertLess(report["retained_user_messages"], baseline["context_budget"]["retained_user_messages"])
        self.assertLessEqual(estimate_input(compiled.messages) + cost, 32_000)
        self.assertEqual(compiled.total_estimated_tokens, sum(compiled.token_breakdown.values()))
        self.assertEqual(compiled.token_breakdown["structured_input"], cost)
        body["extra_body"] = {"response_format": {"type": "json_schema", "json_schema": {"description": "文" * 20_000}}}
        with self.assertRaises(ContextBudgetError):
            self.compile("继续")

    def test_inspect_and_compiler_reserve_the_same_separate_thinking_budget(self):
        provider = self.cfg["providers"][0]
        provider.update(vendor="siliconflow", extra_body={"thinking_budget": 4096})
        provider["models"][0].update(context_window_override=16_384, thinking_mode="native_on")
        bundle, _ = self.compile("继续", read_only=True)
        report = self.inspect("继续", context_draft={}, include_messages=False)["context_budget"]
        output = int(bundle["preset"].get("max_tokens", 2048))
        self.assertEqual(report["capacity_source"], "user")
        self.assertEqual(report["reserved_output_tokens"], output + 4096)
        self.assertEqual(report["input_limit"], 16_384 - 819 - output - 4096)
        self.assertEqual(bundle["context_budget"]["input_limit"], report["input_limit"])
        self.assertEqual(report["max_allowed_window_turns"], 512)

    def test_lightweight_million_preview_fits_large_text_without_returning_it(self):
        self.cfg["memory_settings"]["recall_mode"] = "off"
        self.send("历史标记" + "文" * 840_000)
        original = deepcopy(self.cfg)
        report = self.inspect("草稿标记" + "文" * 160_000, include_messages=False,
                              context_draft=dict(LARGE_DRAFT, summarizer_max_context_tokens=8192))
        budget = report["context_budget"]
        self.assertEqual((budget["target"], budget["model_context_window"]), (MILLION, MILLION))
        self.assertIn("model_input_limit", budget)
        self.assertIn(budget["capacity_source"], ("remote", "catalog"))
        self.assertEqual(budget["safety_margin_tokens"], 31_457)
        self.assertEqual(budget["input_limit"], MILLION - 31_457 - budget["reserved_output_tokens"])
        self.assertGreater(budget["estimated_input"], 920_000)
        self.assertEqual((budget["max_allowed_context_tokens"], budget["max_allowed_window_tokens"],
                          budget["max_allowed_window_turns"]), (MILLION, MILLION, 2_560))
        self.assertNotIn("messages", report)
        self.assertNotIn("retrieval", report)
        self.assertNotIn("草稿标记", str(report))
        self.assertNotIn("历史标记", str(report))
        self.assertIn("static_prefix_sha256", report)
        self.assertIn("token_breakdown", report)
        self.assertEqual(self.cfg, original)

    def test_lightweight_preview_does_not_iterate_compiled_messages_or_expose_hits(self):
        self.add_live()
        query = "还记得灯塔日出吗？"
        full = self.inspect(query, context_draft={})
        self.assertIn(LIVE_TEXT, str(full["messages"]))
        bundle, compiled = self.compile(query, read_only=True, context_draft={})
        compiled.messages = None  # Any attempt to build even an intermediate list must fail.
        with patch("backend.routes.chat.compile_session_prompt", return_value=(bundle, compiled)):
            light = self.inspect(query, context_draft={}, include_messages=False)
        self.assertEqual(light["context_budget"], full["context_budget"])
        self.assertEqual(light["workbench"]["selected_count"], len(full["retrieval"]["selected"]))
        self.assertNotIn(LIVE_TEXT, str(light))
        self.assertNotIn(query, str(light))

    def test_chat_only_budget_contains_numbers_and_flags_only(self):
        async def remote(scope, receive, send):
            device = SimpleNamespace(permission="chat_only")
            await self.client.app(dict(scope, tavern_remote_device=device), receive, send)

        with TestClient(remote) as client:
            response = client.post("/api/chat/inspect", json=dict(
                session_id=self.main, draft_text="私密草稿", context_draft=LARGE_DRAFT, include_messages=True))
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertNotIn("私密草稿", response.text)
        self.assertTrue(result["workbench"]["redacted"])
        self.assertNotIn("messages", result)
        budget = result["context_budget"]
        self.assertEqual(budget["max_allowed_window_turns"], 2560)
        self.assertEqual(budget["model_context_window"], MILLION)
        self.assertTrue(all(type(value) in (int, bool) for value in budget.values()))

    def test_incomplete_cancelled_and_zero_usage_never_train_vendor_ema(self):
        profile = ConnectionProfile(id="fixture", name="test", model_id="same", vendor="openai")
        ctx = SimpleNamespace(rt=self.rt, cancelled=lambda: False)
        usage = dict(prompt_tokens=125, usage_incomplete=True)
        stream = SimpleNamespace(usage_info=usage, restored=lambda: False)
        reply = SimpleNamespace(ctx=ctx, profile=profile, raw_est=100, stream=stream)
        repo = self.rt.memory_repo
        with patch.object(repo, "record_token_calibration") as record:
            self.assertTrue(_calibrate(reply))
            usage.update(usage_incomplete=False, prompt_tokens=0)
            self.assertTrue(_calibrate(reply))
            usage["prompt_tokens"] = 125
            ctx.cancelled = lambda: True
            self.assertTrue(_calibrate(reply))
            record.assert_not_called()

    def test_incomplete_tail_preserves_swipe_usage_but_skips_calibration(self):
        async def stream(profile, credential, messages, params):
            yield StreamChunk(kind="content_delta", text="已收到。")
            yield StreamChunk(kind="usage", prompt_tokens=123, cached_tokens=45, completion_tokens=6,
                              reasoning_tokens=2, cache_write_tokens=3)
            yield StreamChunk(kind="done", usage_incomplete=True)

        with patch("backend.services.turn_runner.get_profile_api_key", return_value="fixture"), \
                patch("backend.services.turn_runner.get_llm_adapter", return_value=SimpleNamespace(stream_chat=stream)), \
                patch.object(self.rt.memory_repo, "record_token_calibration") as record:
            event = self.model_turn()
            self.assertEqual(event["type"], "turn_completed", event)
            record.assert_not_called()
        with self.db.connect() as conn:
            saved = conn.execute("SELECT prompt_tokens,cached_tokens,completion_tokens FROM swipes WHERE id=?",
                                 (event["swipe_id"],)).fetchone()
        self.assertEqual(tuple(saved), (123, 45, 6))

    def test_same_model_id_has_independent_vendor_ema_and_preserves_legacy_data(self):
        repo = self.rt.memory_repo
        repo.record_token_calibration("openai_compat:same", 100, 110)
        for vendor, actual in (("openai", 125), ("siliconflow", 75)):
            profile = ConnectionProfile(id="fixture", name="test", model_id="same", vendor=vendor)
            stream = SimpleNamespace(usage_info=dict(prompt_tokens=actual), restored=lambda: False)
            ctx = SimpleNamespace(rt=self.rt, cancelled=lambda: False)
            self.assertTrue(_calibrate(SimpleNamespace(ctx=ctx, profile=profile, raw_est=100, stream=stream)))
        for vendor, expected in (("openai", 1.25), ("siliconflow", .75)):
            profile = ConnectionProfile(id="fixture", name="test", model_id="same", vendor=vendor)
            self.assertEqual(repo.get_ema_ratio(calibration_key(profile)), expected)
        self.assertEqual(repo.get_ema_ratio("openai_compat:same"), 1.1)


if __name__ == "__main__":
    unittest.main()
