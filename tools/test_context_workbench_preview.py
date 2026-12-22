"""The workbench uses the normal prompt compiler without sending a turn or persisting a draft."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from backend.core.model_selection import ModelSelectionError
from backend.prompt.world_info import WorldInfoEngine
from backend.services.prompt_service import load_session_bundle
from tools.living_memory_chat_cases import LIVE_TEXT, LivingMemoryChatFixture


class WorkbenchPreviewTests(LivingMemoryChatFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(self.rt.memory.retriever_v2.embedder, "is_ready", return_value=False))

    def test_offline_with_unconfigured_model_leaves_no_side_effects(self):
        self.cfg["providers"] = []
        self.add_live()
        self.send("你好")
        original = deepcopy(self.cfg)
        before = self.live()
        with patch.object(self.rt, "plugin_manager") as plugins, \
                patch("backend.services.turn_runner.get_profile_api_key") as key, \
                patch("backend.services.turn_runner.get_llm_adapter") as model, \
                patch.object(self.rt.memory.retriever_v2, "retrieve",
                             wraps=self.rt.memory.retriever_v2.retrieve) as retrieve:
            result = self.inspect("还记得灯塔日出吗？", context_draft={}, branch_id="shore", character_id="coast")
            plugins.run_before_prompt.assert_not_called()
            model.assert_not_called()
            key.assert_not_called()
            self.assertFalse(retrieve.call_args.kwargs["prepare_vectors"])
        self.assertIn(LIVE_TEXT, str(result["messages"]))
        self.assertFalse(result["workbench"]["model_configured"])
        self.assertTrue(result["workbench"]["plugins_skipped"])
        self.assertEqual(self.cfg, original)
        self.assertEqual(self.live(), before)
        self.assertFalse(self.rt.prompt_snapshots._snapshots)
        self.assertFalse(self.rt.prompt_snapshots._prefixes)
        self.assertFalse(self.rt.wi_states)
        self.assertEqual(len(self.rt.memory.get_active_branch_messages(self.main, "shore")), 2)
        with self.assertRaises(ModelSelectionError):
            self.compile("普通对话仍需配置模型")

    def test_draft_limits_only_affect_this_preview_and_cues_do_not_pad_user_counts(self):
        for i in range(15):
            self.send(f"往事{i}", "长回复" * 130)
        self.automatic("proactive", "雨停了")
        original = deepcopy(self.cfg)
        before = self.inspect("继续", context_draft={})
        draft = self.inspect("继续", context_draft={"max_window_turns": 12, "max_context_tokens": 2048})
        self.assertEqual(self.cfg, original)
        self.assertEqual(before["workbench"]["retained_history_turns"], 15)
        self.assertFalse(before["workbench"]["window_due"])
        meta = draft["workbench"]
        self.assertTrue(meta["window_enabled"] and meta["consolidation_enabled"] and meta["window_due"])
        self.assertEqual(meta["completed_turns"], 15)
        self.assertGreater(meta["removed_for_budget"], 0)
        self.assertEqual(draft["context_budget"]["removed_for_window"], 3)
        self.assertEqual(meta["retained_history_turns"] + meta["removed_for_budget"], 12)
        self.assertLessEqual(draft["context_budget"]["estimated_input"], 2048)
        self.assertEqual(draft["messages"][-1]["content"], "继续")
        self.assertEqual(before["messages"], self.inspect("继续", context_draft={})["messages"])
        self.assertNotIn("workbench", self.inspect("继续"))

    def test_recall_filter_is_local_to_the_draft(self):
        self.add_live()
        query = "走到灯塔了吗"
        before = self.inspect(query, context_draft={})
        self.assertIn(LIVE_TEXT, str(before["messages"]))
        flow = {"nodes": [{"id": "in", "type": "source"}, {"id": "out", "type": "sink"},
                          {"id": "n1", "type": "kind", "value": "seed"}],
                "edges": [["in", "n1"], ["n1", "out"]]}
        draft = self.inspect(query, context_draft={"recall_flow": flow})
        self.assertNotIn(LIVE_TEXT, str(draft["messages"]))
        self.assertTrue(draft["retrieval"]["flow"]["items"])
        self.assertFalse(draft["retrieval"]["selected"])
        self.assertIn(LIVE_TEXT, str(self.inspect(query, context_draft={})["messages"]))
        self.assertEqual(self.live()["recall_count"], 0)

    def test_empty_trial_and_inline_attachment_are_permitted(self):
        trial = self.inspect(session_id=self.trial, context_draft={})
        self.assertFalse(trial["workbench"]["window_enabled"])
        self.assertFalse(trial["workbench"]["consolidation_enabled"])
        self.assertEqual(trial["workbench"]["retained_history_turns"], 0)
        result = self.inspect(attachments=[{"kind": "text", "name": "note.txt", "preview_text": "附件正文"}],
                              context_draft={})
        self.assertIn("附件正文", result["messages"][-1]["content"])

    def test_pending_and_hidden_replies_cannot_trigger_the_window(self):
        for i in range(11):
            self.send(f"已完成{i}")
        for message in self.send("已隐藏"):
            self.rt.messages.patch_message(message, is_hidden=True)
        self.send("未完成", answer="")
        result = self.inspect("试写", context_draft={"max_window_tokens": 1})
        self.assertEqual(result["workbench"]["completed_turns"], 11)
        self.assertFalse(result["workbench"]["window_due"])
        self.assertNotIn("已隐藏", str(result["messages"]))

    def test_long_history_reports_only_the_bounded_visible_suffix(self):
        for i in range(50):
            self.send(f"已完成{i}")
        result = self.inspect("下一句", context_draft={"max_window_turns": 12})
        meta = result["workbench"]
        self.assertTrue(meta["history_truncated"])
        self.assertTrue(meta["window_due"])
        self.assertLess(meta["completed_turns"], 50)
        self.assertEqual(meta["retained_history_turns"], 12)
        self.assertEqual(meta["completed_turns"], 12 + result["context_budget"]["removed_for_window"])

    def test_branch_change_during_compilation_discards_stale_result(self):
        self.send("不能回到另一条分支的预览")
        session = self.rt.sessions.get_session(self.main)
        with patch("backend.routes.chat._require_active_session",
                   side_effect=[session, {**session, "active_branch_id": "another_branch"}]):
            response = self.client.post("/api/chat/inspect", json={
                "session_id": self.main, "branch_id": "shore", "context_draft": {},
            })
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("不能回到另一条分支的预览", response.text)

    def test_world_counts_match_actual_compilation(self):
        bundle = load_session_bundle(self.rt, self.main)
        bundle["world_info"] = WorldInfoEngine([
            {"uid": "a", "constant": True, "content": "海岸"},
            {"uid": "b", "key": ["灯塔"], "content": "岸边", "comment": "位置"},
            {"uid": "c", "key": ["咖啡馆"], "content": "城区", "comment": "无关"},
        ])
        with patch("backend.services.prompt_service.load_session_bundle", return_value=bundle):
            result = self.inspect("我们去灯塔吧", context_draft={})
        self.assertEqual(result["workbench"]["world_constant_count"], 1)
        self.assertEqual(result["workbench"]["world_dynamic_count"], 1)
        self.assertEqual(result["activated_world_info"], ["位置"])

    def test_cold_world_timers_replay_once_per_preview_across_budget_cuts(self):
        self.send("远处有座灯塔")
        for i in range(1, 50):
            self.send("路过沙滩" if i == 38 else f"往事{i}", "长回复" * 130)
        bundle = load_session_bundle(self.rt, self.main)
        bundle["world_info"] = WorldInfoEngine([
            {"uid": "a", "key": ["灯塔"], "sticky": 51, "content": "海风", "comment": "锁存"},
            {"uid": "b", "key": ["沙滩"], "scan_depth": 30, "content": "白沙", "comment": "随原话移出"},
        ])
        draft = {"max_window_turns": 12, "max_context_tokens": 2048}
        with patch("backend.services.prompt_service.load_session_bundle", return_value=bundle), \
                patch.object(self.rt.memory, "earlier_world_history",
                             wraps=self.rt.memory.earlier_world_history) as earlier:
            trial = self.inspect("继续", context_draft=draft)
            self.assertGreater(trial["workbench"]["removed_for_budget"], 0)
            self.assertEqual(trial["activated_world_info"], ["锁存"])
            earlier.assert_called_once()
            self.assertFalse(self.rt.wi_states)
            self.send("又一轮")
            self.assertEqual(self.inspect("继续", context_draft=draft)["activated_world_info"], [])
            self.assertEqual(earlier.call_count, 2)
            self.assertFalse(self.rt.wi_states)

    def test_no_timer_or_disabled_world_does_not_read_archived_history(self):
        for i in range(50):
            self.send(f"往事{i}")
        bundle = load_session_bundle(self.rt, self.main)
        entry = {"uid": "a", "key": ["灯塔"], "content": "海岸", "comment": "位置"}
        bundle["world_info"] = WorldInfoEngine([entry])
        with patch("backend.services.prompt_service.load_session_bundle", return_value=bundle), \
                patch.object(self.rt.memory, "earlier_world_history") as earlier:
            draft = {"max_window_turns": 12}
            self.assertEqual(self.inspect("灯塔", context_draft=draft)["activated_world_info"], ["位置"])
            bundle["world_info"] = WorldInfoEngine([{**entry, "cooldown": 4}])
            bundle["preset"] = {"prompts": [{"identifier": "worldInfoAfter", "enabled": False}]}
            self.assertFalse(self.inspect("灯塔", context_draft=draft)["activated_world_info"])
            earlier.assert_not_called()

    def test_invalid_or_stale_requests_stop_before_compiling(self):
        fixtures = [
            (409, {"character_id": "switched"}),
            (409, {"branch_id": "trial_branch"}),
            (400, {"attachments": [{"url": "https://example.invalid/test"}]}),
            (422, {"context_draft": None}),
            (422, {"context_draft": {"max_window_turns": 11}}),
            (422, {"context_draft": {"max_context_tokens": "32000"}}),
            (422, {"context_draft": {"max_window_tokens": True}}),
            (422, {"context_draft": {"recall_mode": "off"}}),
            (422, {"context_draft": {"recall_flow": {"nodes": [], "edges": []}}}),
        ]
        with patch("backend.routes.chat.compile_session_prompt") as compile_request:
            for expected, body in fixtures:
                with self.subTest(request=body):
                    response = self.client.post("/api/chat/inspect", json={
                        "session_id": self.main, "context_draft": {}, **body,
                    })
                    self.assertEqual(response.status_code, expected, response.text)
            compile_request.assert_not_called()
