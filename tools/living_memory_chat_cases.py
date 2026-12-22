"""Exercise living-memory retrieval through the prompt service and the HTTP inspector."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core.character_pack import CharacterPack
from backend.core.config_defaults import DEFAULT_CONFIG
from backend.core.events import SessionEventBroker, TurnEpochGuard
from backend.llm.base import StreamChunk
from backend.memory.manager import MemoryManager
from backend.prompt.preset_manager import PrefixCacheError
from backend.routes.chat import router
from backend.services.prompt_service import compile_session_prompt, load_session_bundle
from backend.services.runtime import AppRuntime
from backend.services.turn_runner import run_chat_turn_task
from backend.storage.db import TavernDB


NOW = datetime(2032, 4, 1, 12, tzinfo=timezone.utc)
LIVE_TEXT = "我们曾在灯塔一起看过日出。"
SEED_TEXT = "我小时候在灯塔边看过白色海鸟。"


class LivingMemoryChatFixture:
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = TavernDB(root / "tavern.db")
        self.rt = AppRuntime(self.db, SessionEventBroker(), TurnEpochGuard(), MemoryManager(self.db), {})
        self.addCleanup(self.rt.memory.retriever_v2.close)
        pack = CharacterPack("coast", root / "pack", "user", user_data_dir=root,
                             default_preset_id="fixture", seed_memory_dir="factory")
        seed_dir = pack.pack_root / pack.seed_memory_dir
        seed_dir.mkdir(parents=True)
        self.card = pack.pack_root / "card.json"
        self.card.write_text("{}", encoding="utf-8")
        self.seed_file = seed_dir / "seed_memories.json"
        seed = dict(id="seed_aabbccddeeff", source_type="seed", category="milestone", importance=5,
                    durability="milestone_event", text_full=SEED_TEXT, embed_text="灯塔 海鸟",
                    topic_cluster="海鸟", subject_scope="self")
        self.seed_file.write_text(json.dumps([seed], ensure_ascii=False), encoding="utf-8")
        self.rt.apply_character_pack(pack, resources=({}, {}, []))
        self.main = self.db.create_session("main", "shore", character_id=pack.id)["session_id"]
        self.trial = self.db.create_session("trial", "trial_branch", character_id=pack.id)["session_id"]
        self.cfg = deepcopy(DEFAULT_CONFIG)
        self.cfg["memory_settings"]["seed_memory_enabled"] = False
        self.enterContext(patch("backend.services.prompt_service.load_user_config", return_value=self.cfg))
        self.enterContext(patch("backend.services.prompt_service.local_now", return_value=NOW))
        app = FastAPI()
        app.state.rt = self.rt
        app.include_router(router)
        self.client = self.enterContext(TestClient(app))

    def add_live(self, **fields):
        row = dict(id="lighthouse", category="milestone", durability="milestone_event", importance=5,
                   text_full=LIVE_TEXT, embed_text="灯塔 日出", topic_cluster="日出")
        self.rt.memory_v2.save("memory_items", "coast", {**row, **fields})

    def live(self):
        return self.rt.memory_v2.get("memory_items", "coast", "lighthouse")

    def send(self, text, answer="知道了", attachments=None):
        user, assistant, swipe = self.rt.messages.create_turn_messages("main", "shore", text, attachments or [], "")
        if answer:
            self.rt.messages.update_swipe_result(swipe, raw_content=answer, display_text=answer, thought_text="")
        return user, assistant

    def automatic(self, source, text):
        _, swipe = self.rt.messages.create_proactive_assistant_message("main", "shore", source)
        self.rt.messages.update_swipe_result(swipe, raw_content=text, display_text=text, thought_text="")

    def compile(self, draft="", sid="main", **opts):
        return compile_session_prompt(self.rt, sid, draft, **opts)

    def inspect(self, draft="", **body):
        response = self.client.post("/api/chat/inspect", json={"session_id": self.main, "draft_text": draft, **body})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def model_turn(self):
        async def run():
            self.rt.broker.bind_loop(asyncio.get_running_loop())
            events = self.rt.broker.subscribe(self.main)
            try:
                await run_chat_turn_task(self.rt, self.main, user_text="走到灯塔了吗", enable_tts=False)
                async with asyncio.timeout(8):
                    while True:
                        event = await events.get()
                        if event["type"] in {"turn_error", "turn_completed"}:
                            return event
            finally:
                self.rt.broker.unsubscribe(self.main, events)
        return asyncio.run(run())


class LivingMemoryChatTests(LivingMemoryChatFixture, unittest.TestCase):
    def test_missing_value_prompts_for_clarification_only_in_the_tail(self):
        self.add_live()
        _, missing = self.compile("灯塔的门票多少钱？", read_only=True)
        _, ordinary = self.compile("早上好", read_only=True)
        self.add_live(text_full="灯塔的门票是十五元。", embed_text="灯塔 门票 多少钱")
        _, known = self.compile("灯塔的门票多少钱？", read_only=True)
        self.assertEqual(missing.static_prefix_sha256, ordinary.static_prefix_sha256)
        self.assertIn("不确定就直说", missing.messages[-2]["content"])
        self.assertNotIn("不确定就直说", str(ordinary.messages))
        self.assertNotIn("不确定就直说", str(known.messages))
        self.assertIn("十五元", str(known.messages))

    def test_preview_and_saved_turn_share_attachment_query_and_cooldown_clock_across_epoch(self):
        self.add_live(cooldown_until_turn=4)
        self.send("这句已结算的地名是松江")
        self.rt.memory_v2.save("rolling_context_state", "coast", dict(primary_session_id="main",
                               primary_branch_id="shore", last_settled_seq=1, afterglow_sentiment="negative",
                               afterglow_expires_at=(NOW + timedelta(hours=2)).isoformat()))
        self.automatic("proactive", "带上雨伞。")
        self.automatic("screen_watch", "窗边换了台灯。")
        self.automatic("sing_outro", "唱完了。")
        hidden = self.send("这一句已隐藏的地名是黄浦")
        for message_id in hidden:
            self.rt.messages.patch_message(message_id, is_hidden=True)
        self.send("我整理了旅行笔记", "有照片吗")
        attachments = [{"kind": "text", "name": "行程.txt", "preview_text": "灯塔日出"}]
        preview = self.inspect("嗯", attachments=attachments)
        self.assertIn(LIVE_TEXT, str(preview["messages"]))
        diagnostic = preview["retrieval"]
        self.assertIn("灯塔", diagnostic["query"])
        self.assertIn("旅行笔记", diagnostic["query"])
        for phrase in ("松江", "黄浦", "陪伴模式", "画面有变化", "完整歌曲"):
            self.assertNotIn(phrase, diagnostic["query"])
        self.assertTrue(diagnostic["low_mood_guard"])
        self.assertIn("安抚", str(preview["messages"]))
        self.assertEqual([m["id"] for m in diagnostic["selected"]], ["lighthouse"])
        self.assertIsInstance(diagnostic["candidates"], list)
        self.assertIsInstance(diagnostic["blocked"], list)
        self.assertGreaterEqual(diagnostic["elapsed_ms"], 0)
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (0, 4))
        self.send("嗯", answer="", attachments=attachments)
        bundle, compiled = self.compile(read_only=False, ephemeral_vision_summary="一幅新挂画")
        self.assertEqual(bundle["retrieval"]["query"], diagnostic["query"])
        self.assertNotIn("挂画", bundle["retrieval"]["query"])
        self.assertIn(LIVE_TEXT, str(compiled.messages[compiled.static_prefix_message_count:]))
        self.assertNotIn(LIVE_TEXT, str(compiled.messages[:compiled.static_prefix_message_count]))
        self.assertEqual(compiled.static_prefix_sha256, preview["static_prefix_sha256"])
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (1, 8))

    def test_cutoff_trial_and_inactive_branch_only_read_factory_memories(self):
        self.add_live()
        self.cfg["memory_settings"]["seed_memory_enabled"] = True
        original_seed = self.seed_file.read_bytes()
        _, past = self.send("我们以前在灯塔看过海鸟吗")
        self.send("未来才出现的游乐园")
        cutoff = self.rt.messages.get_message(past)["seq"]
        # A saved branch can predate promotion to the companion timeline.
        self.rt.memory_v2.switch_primary("coast", self.trial)
        branch = self.rt.sessions.fork_branch("main", "旁支", past, switch_to=False)
        self.rt.memory_v2.switch_primary("coast", self.main)
        for sid, opts in (("main", {"cutoff_before_seq": cutoff}), ("trial", {}), ("main", {"branch_id": branch})):
            with self.subTest(sid=sid, opts=opts):
                bundle, compiled = self.compile("灯塔海鸟", sid=sid, read_only=False, **opts)
                self.assertIn(SEED_TEXT, str(compiled.messages))
                self.assertNotIn(LIVE_TEXT, str(compiled.messages))
                self.assertNotIn("游乐园", str(bundle["retrieval"]))
                self.assertNotIn("lighthouse", str(bundle["retrieval"]))
        # Switching the primary conversation archives the outgoing one.
        self.rt.sessions.change_library("coast", [self.trial], "unarchive", current=lambda: True)
        self.rt.sessions.update_session("trial", {"is_test_session": 0})
        self.assertFalse(self.rt.sessions.get_session("trial")["is_primary_companion"])
        self.assertNotIn(LIVE_TEXT, str(self.compile("灯塔", sid="trial", read_only=False)[1].messages))
        self.assertEqual(self.live()["recall_count"], 0)
        self.assertEqual(self.seed_file.read_bytes(), original_seed)

    def test_proactive_reason_or_recent_user_drives_query_and_other_special_turns_skip_it(self):
        self.add_live()
        self.send("我画了灯塔的草图")
        hinted, with_hint = self.compile(turn_source="proactive", proactive_hint="问一下灯塔日出的照片")
        self.assertIn(LIVE_TEXT, str(with_hint.messages))
        self.assertIn("灯塔日出", hinted["retrieval"]["query"])
        self.assertNotIn("陪伴模式", hinted["retrieval"]["query"])
        recent, _ = self.compile(turn_source="proactive")
        self.assertIn("灯塔的草图", recent["retrieval"]["query"])
        for source in ("screen_watch", "sing_outro"):
            bundle, compiled = self.compile(turn_source=source, proactive_hint="灯塔", read_only=False)
            self.assertNotIn(LIVE_TEXT, str(compiled.messages))
            self.assertEqual(bundle["retrieval"]["selected"], [])
            self.assertEqual(bundle["retrieval"]["skip_reason"], source)
        self.assertEqual(self.live()["recall_count"], 0)

    def test_inspect_compares_with_last_formal_prefix_without_advancing_it(self):
        first = self.inspect("出发吗")
        self.assertIn("static_prefix_matches_previous", first)
        self.assertIsNone(first["static_prefix_matches_previous"])
        self.send("出发吗", answer="")
        _, formal = self.compile(read_only=False)
        same = self.inspect("接着走")
        self.assertTrue(same["static_prefix_matches_previous"])
        self.assertEqual(same["previous_static_prefix_sha256"], formal.static_prefix_sha256)
        self.card.write_text(json.dumps({"description": "我喜欢清早沿着海岸散步。"}), encoding="utf-8")
        for _ in range(2):
            changed = self.inspect("现在呢")
            self.assertFalse(changed["static_prefix_matches_previous"])
            self.assertEqual(changed["previous_static_prefix_sha256"], formal.static_prefix_sha256)
        self.assertIsNone(self.inspect("隔离试聊", session_id=self.trial)["static_prefix_matches_previous"])

    def test_failed_lint_and_cancelled_turn_do_not_reinforce_memory(self):
        self.add_live()
        self.send("灯塔景色如何", answer="")
        self.assertIn(LIVE_TEXT, str(self.inspect()["messages"]))
        self.card.write_text(json.dumps({"description": "{{time}}"}), encoding="utf-8")
        with self.assertRaises(PrefixCacheError):
            self.compile(read_only=False)
        self.assertEqual(self.live()["recall_count"], 0)
        self.card.write_text("{}", encoding="utf-8")
        self.compile(read_only=False, turn_is_current=lambda: False)
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (0, 0))
        self.assertIsNone(self.inspect()["static_prefix_matches_previous"])

    def test_recall_off_and_legacy_preserve_their_prompt_paths(self):
        self.add_live()
        self.cfg["memory_settings"]["recall_mode"] = "off"
        muted = self.inspect("灯塔")
        self.assertIn("retrieval", muted)
        self.assertEqual(muted["retrieval"]["skip_reason"], "off")
        self.assertEqual(muted["retrieval"]["selected"], [])
        self.assertNotIn(LIVE_TEXT, str(muted["messages"]))
        self.cfg["memory_settings"].update(engine_version="legacy", recall_mode="hybrid")
        legacy = self.inspect("灯塔")
        self.assertIn("static_base", legacy["token_breakdown"])
        self.assertNotIn(LIVE_TEXT, str(legacy["messages"]))

    def test_missing_character_pack_cannot_retrieve_the_fallback_characters_memories(self):
        self.add_live()
        self.cfg["memory_settings"]["seed_memory_enabled"] = True
        orphan = self.db.create_session("removed", "removed_branch", character_id="retired")
        with patch("backend.core.character_pack.list_character_packs", return_value=[self.rt.active_pack]):
            response = self.inspect("灯塔的日出和海鸟", session_id=orphan["session_id"])
        self.assertNotIn(LIVE_TEXT, str(response))
        self.assertNotIn(SEED_TEXT, str(response))
        self.assertEqual(response["retrieval"]["selected"], [])
        self.assertEqual(response["retrieval"]["skip_reason"], "character_unavailable")

    def test_local_slash_reply_preserves_recall_counters_and_previous_provider_prefix(self):
        self.send("收拾背包", answer="")
        _, before = self.compile(read_only=False)
        self.add_live()
        self.card.write_text(json.dumps({"description": "我喜欢画风景。"}), encoding="utf-8")
        self.rt.plugin_manager = SimpleNamespace(hosts=["local"], run_before_prompt=lambda character, text: {
            "slash_reply": "行程已记好。" if text == "/灯塔" else "",
        })
        self.send("/灯塔", answer="")
        bundle, local = self.compile(read_only=False)
        self.assertEqual(bundle["plugin_slash_reply"], "行程已记好。")
        self.assertNotEqual(local.static_prefix_sha256, before.static_prefix_sha256)
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (0, 0))
        after = self.inspect("灯塔的日出")
        self.assertEqual(after["previous_static_prefix_sha256"], before.static_prefix_sha256)
        self.assertFalse(after["static_prefix_matches_previous"])
        self.assertIn(LIVE_TEXT, str(after["messages"]))

    def test_engine_switch_compares_with_the_last_nonempty_provider_prefix(self):
        self.cfg["memory_settings"]["engine_version"] = "legacy"
        self.send("到海边了", answer="")
        _, legacy = self.compile(read_only=False)
        self.assertGreater(legacy.static_prefix_message_count, 0)
        self.assertEqual(len(legacy.static_prefix_sha256), 64)
        self.cfg["memory_settings"]["engine_version"] = "v2"
        preview = self.inspect("再往前走")
        self.assertEqual(preview["previous_static_prefix_sha256"], legacy.static_prefix_sha256)
        self.assertFalse(preview["static_prefix_matches_previous"])

        self.cfg["memory_settings"]["engine_version"] = "legacy"
        bundle = load_session_bundle(self.rt, "main")
        bundle["preset"] = {"prompts": [{"identifier": "chatHistory"}],
                            "prompt_order": [{"order": [{"identifier": "chatHistory"}]}]}
        _, empty = self.compile(read_only=False, bundle=bundle)
        self.assertEqual(empty.static_prefix_message_count, 0)
        self.cfg["memory_settings"]["engine_version"] = "v2"
        self.assertIsNone(self.inspect("继续走走")["static_prefix_matches_previous"])

    def test_missing_provider_configuration_leaves_recalls_and_prefix_untouched(self):
        self.add_live()
        with patch("backend.services.turn_runner.get_profile_api_key", return_value=""), \
             patch("backend.services.turn_runner.get_llm_adapter") as adapter:
            error = self.model_turn()
        self.assertEqual(error["type"], "turn_error")
        self.assertIn("尚未填写", error["error"])
        adapter.assert_not_called()
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (0, 0))
        self.assertIsNone(self.inspect()["previous_static_prefix_sha256"])

    def test_provider_rejecting_the_first_event_does_not_reinforce_recalls(self):
        self.add_live()
        self.cfg["providers"][0]["base_url"] = "http://localhost"
        async def reject(profile, credential, messages, params):
            self.assertIn(LIVE_TEXT, str(messages))
            yield StreamChunk(kind="error", error_message="模型拒收了这次请求。")

        with patch("backend.services.turn_runner.get_profile_api_key", return_value=""), \
             patch("backend.services.turn_runner.get_llm_adapter", return_value=SimpleNamespace(stream_chat=reject)):
            error = self.model_turn()
        self.assertEqual(error["type"], "turn_error")
        self.assertIn("模型拒收", error["error"])
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (0, 0))
        self.assertIsNone(self.inspect()["previous_static_prefix_sha256"])

    def test_first_model_event_records_recall_and_prefix_exactly_once(self):
        self.add_live()
        self.cfg["providers"][0]["base_url"] = "http://localhost"
        observed = []
        async def accept(profile, credential, messages, params):
            self.assertIn(LIVE_TEXT, str(messages))
            observed.append((self.live()["recall_count"], self.inspect()["static_prefix_matches_previous"]))
            yield StreamChunk(kind="thought_delta", text="回忆一下路线。")
            observed.append((self.live()["recall_count"], self.inspect()["static_prefix_matches_previous"]))
            yield StreamChunk(kind="content_delta", text="我们快到了。")
            yield StreamChunk(kind="done")

        with patch("backend.services.turn_runner.get_profile_api_key", return_value=""), \
             patch("backend.services.turn_runner.get_llm_adapter", return_value=SimpleNamespace(stream_chat=accept)):
            completed = self.model_turn()
        self.assertEqual(completed["type"], "turn_completed", completed)
        self.assertEqual(observed, [(0, None), (1, True)])
        self.assertEqual((self.live()["recall_count"], self.live()["cooldown_until_turn"]), (1, 5))

    def test_turn_cancelled_before_the_first_model_event_preserves_recall(self):
        self.add_live()
        self.cfg["providers"][0]["base_url"] = "http://localhost"
        async def interrupted(profile, credential, messages, params):
            self.rt.guard.abort_session(self.main)
            yield StreamChunk(kind="content_delta", text="这一句来晚了。")

        with patch("backend.services.turn_runner.get_profile_api_key", return_value=""), \
             patch("backend.services.turn_runner.get_llm_adapter", return_value=SimpleNamespace(stream_chat=interrupted)):
            completed = self.model_turn()
        self.assertTrue(completed["cancelled"])
        self.assertEqual(self.live()["recall_count"], 0)
        self.assertIsNone(self.inspect()["previous_static_prefix_sha256"])
