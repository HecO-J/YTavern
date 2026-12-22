"""Offline acceptance for the request envelope. Only synthetic conversations are used."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend.llm.base import StreamChunk
from backend.services.connection_resolver import build_connection_profile, resolve_connection_from_config
from backend.prompt.context_budget import ContextBudgetError, estimate_input, input_limit
from backend.services.prompt_service import load_session_bundle
from tools.living_memory_chat_cases import LivingMemoryChatFixture


class CapacityTests(unittest.TestCase):
    def test_untrusted_metadata_and_dense_unicode_do_not_buy_space(self):
        from backend.llm.registry import _parse_catalogue
        for value in (None, False, True, 40.5, "bad"):
            body = json.dumps({"data":[{"id":"chat", "context_window":value}]})
            model, = _parse_catalogue(bytearray(body, "utf-8"), "openai_compat")
            self.assertNotIn("context_window", model)
        self.assertGreaterEqual(estimate_input([{"content":"😺" * 1200}], 0.6), 2400)

    def test_shared_separate_unknown_and_missing_space(self):
        self.assertEqual(input_limit(SimpleNamespace(context_window=1_048_576), 8192), 32000)
        self.assertEqual(input_limit(build_connection_profile({"context_window": "8192"}), 2048), 5735)
        self.assertEqual(input_limit(build_connection_profile({"input_token_limit": 8192}), 2048), 7783)
        self.assertEqual(input_limit(build_connection_profile({"context_window": "bad"}), 2048), 29082)
        self.assertEqual(input_limit(SimpleNamespace(context_window=1024), 2048), 0)
        self.assertEqual(input_limit(SimpleNamespace(context_window=1_048_576), 8192, 4096), 4096)

    def test_discovered_connections_and_overriding_generation_options(self):
        for protocol, allowed in (("openai_compat", 5735), ("anthropic", 5735), ("gemini", 7783)):
            cfg = {"providers":[dict(id="local", protocol=protocol, models=[dict(id="chat", context_window=8192)])]}
            _, profile = resolve_connection_from_config(cfg, "local", "chat")
            self.assertEqual(input_limit(profile, 2048), allowed)
            cfg["providers"][0]["models"][0]["context_window_override"] = 1048576
            _, profile = resolve_connection_from_config(cfg, "local", "chat")
            self.assertEqual(input_limit(profile, 2048), 32000)
        profile = build_connection_profile({"context_window":8192, "extra_body":{"extra_body":{"max_tokens":4096}}})
        self.assertEqual(input_limit(profile, 2048), 3687)


class ContextRequestTests(LivingMemoryChatFixture, unittest.TestCase):
    def test_no_model_or_recall_writes_when_output_reservation_exhausts_window(self):
        self.add_live()
        self.cfg["providers"][0]["models"][0]["context_window"] = 1024
        with patch("backend.services.turn_runner.get_profile_api_key") as key, \
             patch("backend.services.turn_runner.get_llm_adapter") as adapter:
            result = self.model_turn()
        self.assertEqual((result["type"], result["code"]), ("turn_error", "context"))
        self.assertIn("预算", result["notice"])
        key.assert_not_called()
        adapter.assert_not_called()
        self.assertEqual(self.live()["recall_count"], 0)
        self.assertIsNone(self.rt.prompt_snapshots.previous_prefix(self.main, "shore", None, record=False))

    def test_real_turn_dispatch_matches_inspected_history_after_capacity_cut(self):
        self.cfg["memory_settings"].update(max_context_tokens=2048)
        for i in range(8):
            self.send(f"来信{i}" + "行" * 220, "收到" * 110)
        preview = self.inspect("走到灯塔了吗")
        observed = []

        async def respond(profile, credential, messages, params):
            observed.append(messages)
            yield StreamChunk(kind="content_delta", text="我们到了。")
            yield StreamChunk(kind="done")

        with patch("backend.services.turn_runner.get_profile_api_key", return_value="fixture"), \
             patch("backend.services.turn_runner.get_llm_adapter", return_value=SimpleNamespace(stream_chat=respond)):
            result = self.model_turn()
        self.assertEqual(result["type"], "turn_completed", result)
        messages, = observed
        self.assertLessEqual(estimate_input(messages), 2048)
        self.assertEqual([(m["role"], m["content"]) for m in messages],
                         [(m["role"], m["content"]) for m in preview["messages"]])

    def test_expanded_documents_and_live_images_are_never_silently_cut(self):
        self.cfg["memory_settings"]["max_context_tokens"] = 2048
        attachment = dict(name="note.txt", kind="text", preview_text="手稿" * 2200)
        with self.assertRaises(ContextBudgetError):
            self.compile("说说看", pending_attachments=[attachment])
        bundle = load_session_bundle(self.rt, self.main)
        bundle["profile"].supports_vision = True
        frame = SimpleNamespace(content_blocks=lambda: [dict(type="text", text="当前画面"),
            dict(type="image_url", image_url={"url":"data:image/jpeg;base64,AA=="})])
        with self.assertRaises(ContextBudgetError):
            self.compile("画面里有什么", ephemeral_vision_frames=[frame, frame], bundle=bundle)

    def test_optional_plugin_can_yield_to_history_without_rerunning_hooks(self):
        self.cfg["memory_settings"]["max_context_tokens"] = 2048
        self.send("不要删掉这轮", "收到")
        with patch.object(self.rt, "plugin_manager") as plugins:
            plugins.run_before_prompt.return_value = {"extra_system_context": "过长的内容" * 700}
            bundle, compiled = self.compile("继续")
            plugins.run_before_prompt.assert_called_once()
        self.assertTrue(bundle["context_budget"]["plugin_omitted"])
        self.assertIn("不要删掉这轮", str(compiled.messages))
        self.assertNotIn("过长的内容", str(compiled.messages))

    def test_pending_seal_bridges_one_extra_turn_without_exceeding_capacity(self):
        self.cfg["memory_settings"].update(max_window_turns=12)
        for i in range(13):
            self.send(f"问候{i}。")
        usual = self.inspect("继续")
        self.assertNotIn("问候0。", str(usual["messages"]))
        with patch.object(self.rt.sleep_scheduler, "window_pending", return_value=True):
            pending = self.inspect("继续")
        self.assertIn("问候0。", str(pending["messages"]))
        self.assertTrue(pending["context_budget"]["summary_pending"])
        self.assertEqual(pending["static_prefix_sha256"], usual["static_prefix_sha256"])

    def test_bounded_read_respects_visibility_and_global_turn_counts(self):
        for i in range(15):
            pair = self.send(f"row{i}")
        for message_id in pair:
            self.rt.messages.patch_message(message_id, is_hidden=True)
        self.automatic("proactive", "午安")
        rows, counts = self.rt.memory.prompt_history(self.main, "shore", limit=7)
        self.assertEqual(len(rows), 7)
        self.assertEqual([m["raw_content"] for m in rows if m["role"] == "user"], ["row11", "row12", "row13"])
        self.assertEqual((counts["messages"], counts["turns"], counts["world_turns"]), (31, 15, 15))
        earlier, counts = self.rt.memory.prompt_history(self.main, "shore", limit=4, cutoff_before_seq=10)
        self.assertTrue(all(m["seq"] < 10 for m in earlier))
        self.assertEqual(len(earlier), 4)

    def test_tight_request_keeps_matching_pairs_and_prefix(self):
        self.cfg["memory_settings"].update(max_context_tokens=2048, auto_summarize=False)
        before = self.inspect("正在说的这句")
        for index in range(12):
            self.send(f"Q{index}-" + "甲" * 190, f"A{index}-" + "乙" * 190)
        result = self.inspect("正在说的这句")
        budget = result["context_budget"]
        self.assertEqual(budget["input_limit"], 2048)
        self.assertLessEqual(budget["estimated_input"], 2048)
        self.assertGreaterEqual(budget["estimated_input"], result["total_estimated_tokens"])
        self.assertGreater(budget["removed_for_capacity"], 0)
        self.assertEqual(result["messages"][-1]["content"], "正在说的这句")
        self.assertEqual(before["static_prefix_sha256"], result["static_prefix_sha256"])
        text = str(result["messages"])
        self.assertIn("A11-", text)
        for index in range(12):
            self.assertEqual(f"Q{index}-" in text, f"A{index}-" in text)
        self.assertEqual(len(self.rt.memory.get_active_branch_messages("main", "shore")), 24)

    def test_oversize_draft_and_isolated_chat_rejected_without_writes(self):
        self.cfg["memory_settings"]["max_context_tokens"] = 2048
        for sid in (self.main, self.trial):
            rv = self.client.post("/api/chat/inspect", json={"session_id": sid, "draft_text": "私" * 6000})
            self.assertEqual(rv.status_code, 422)
            self.assertIn("上下文", rv.json()["detail"])
            self.assertNotIn("私", rv.text)
        self.assertFalse(self.rt.memory.get_active_branch_messages("main", "shore"))
