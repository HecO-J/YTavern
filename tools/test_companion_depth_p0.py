"""Offline companion regressions, exercising real turn admission, SQLite and SSE."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend.core.config_defaults import DEFAULT_CONFIG
from backend.core.events import SessionEventBroker, TurnEpochGuard
from backend.llm.base import StreamChunk
from backend.memory.manager import MemoryManager
from backend.memory.promise_grounding import near_term_request
from backend.memory.sleep_consolidator import SleepConsolidator
from backend.services.runtime import AppRuntime
from backend.services.turn_runner import run_chat_turn_task
from backend.storage.db import TavernDB
from backend.storage.repositories.library_edits import change
from backend.storage.repositories.memory_library import Library
from backend.storage.repositories.promise_delivery import due_promise, record_delivery
from backend.storage.repositories.sleep_repo import iter_sleep_messages


class CompanionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = TavernDB(Path(folder) / "local.db")
        self.cfg = deepcopy(DEFAULT_CONFIG)
        self.cfg.update(active_provider_id="local", active_model_id="test", providers=[
            dict(id="local", base_url="http://localhost", models=[dict(id="test")])])
        for module in ("runtime", "prompt_service", "turn_runner"):
            self.enterContext(patch(f"backend.services.{module}.load_user_config", return_value=self.cfg))
        self.rt = AppRuntime(self.db, SessionEventBroker(), TurnEpochGuard(), MemoryManager(self.db), {})
        self.addCleanup(self.rt.memory.retriever_v2.close)
        self.addAsyncCleanup(self.rt.drain_turns)
        self.char = self.rt.active_pack.id
        self.db.create_session("s", "b", character_id=self.char)
        self.db.create_session("test", "trial", character_id=self.char)
        self.rt.broker.bind_loop(asyncio.get_running_loop())
        self.events = self.rt.broker.subscribe("s")
        self.reply = "好呀。"

        async def stream(*_):
            yield StreamChunk(kind="content_delta", text=self.reply)

        self.enterContext(patch("backend.services.song_store.list_songs", return_value=[]))
        self.enterContext(patch("backend.services.turn_runner.get_profile_api_key", return_value=""))
        self.enterContext(patch("backend.services.turn_runner.get_llm_adapter",
                                return_value=SimpleNamespace(stream_chat=stream)))

    async def send(self, text, session="s", enable_tts=False):
        queue = self.events if session == "s" else self.rt.broker.subscribe(session)
        result = await run_chat_turn_task(self.rt, session, text, enable_tts=enable_tts, playback_client="here")
        events = []
        async with asyncio.timeout(5):
            while True:
                event = await queue.get()
                events.append(event)
                self.assertNotIn(event["type"], {"turn_error", "turn_aborted"})
                if event["type"] == "turn_completed":
                    return result, events

    @staticmethod
    def expressions(events):
        return [e["data"] for e in events if e.get("data", {}).get("extras", {}).get("text_only")]

    async def test_text_only_sentences_are_paced_closed_mouth_and_targeted(self):
        self.reply = "[emo:story_calm]好呀。[emo:soft_gentle]在呢。"
        result, events = await self.send("在吗？", enable_tts=True)  # No engine installed.
        self.assertFalse(events[-1]["tts_expected"])
        self.assertFalse(any(e["type"].startswith(("speech_", "segment_")) for e in events))
        first, = self.expressions(events)
        self.assertEqual((first["emotion"], first["gaze_target"]), ("story_calm", "thinking_away"))
        self.assertEqual((first["turn_id"], first["epoch"]), (result["turn_id"], result["epoch"]))
        self.assertEqual((first["mouth_open"], first["mouth_form"], first["extras"]["playback_client"]), (0, 0, "here"))
        second, = self.expressions([await asyncio.wait_for(self.events.get(), 2)])
        self.assertEqual((second["emotion"], second["motion_cue"]), ("soft_gentle", "head_tilt"))
        for cue in (first, second):
            self.assertIs(cue["extras"]["mouth_closed"], True)
            self.assertIs(cue["extras"]["text_only_cue"], True)

    async def test_cancel_and_new_turn_revoke_queued_expressions(self):
        for stop in (True, False):
            self.reply = "[emo:story_calm]好呀。[emo:soft_gentle]在呢。"
            turn, events = await self.send("在吗？")
            self.assertEqual(len(self.expressions(events)), 1)
            if stop:
                self.rt.guard.abort_session("s")
            else:
                self.reply = "[emo:bright_smile]嗯！"
                _, events = await self.send("下一句")
                self.assertEqual([e["emotion"] for e in self.expressions(events)], ["bright_smile"])
            await asyncio.sleep(0.75)
            while not self.events.empty():
                self.assertNotEqual(self.events.get_nowait().get("data", {}).get("turn_id"), turn["turn_id"])

    def promises(self):
        return self.rt.memory_v2.list_rows("open_promises", self.char)

    async def sleep(self, now, proposals=(), resolved=()):
        async def complete(stage, *_):
            if stage == "reflect":
                return {"slots": []}
            return dict(recent_summary="聊了日常。", emotional_afterglow=dict(text="", sentiment="neutral", ttl_days=2),
                        memories=[], promises_upsert=list(proposals), promises_resolve_ids=list(resolved))

        with self.db.connect() as conn:
            rows = list(iter_sleep_messages(conn, "s", "b", -1))
        engine = SleepConsolidator(self.rt.memory_v2, now=lambda: now)
        self.assertTrue(await engine.consolidate("s", "b", rows, seal=False, complete_json=complete))

    async def test_short_reminder_is_pending_before_idle_and_sleep_cannot_duplicate_it(self):
        result, _ = await self.send("10分钟后提醒我拿快递")
        row, = self.promises()
        self.assertEqual((row["source_msg_id"], row["status"]), (result["user_message_id"], "pending"))
        sent = datetime.fromisoformat(self.rt.messages.get_message(row["source_msg_id"])["created_at"])
        trigger = datetime.fromisoformat(row["trigger_at"])
        self.assertEqual(trigger, sent + timedelta(minutes=10))
        with self.db.connect() as conn:
            self.assertIsNone(due_promise(conn, self.char, "s", "b", sent))
            self.assertEqual(due_promise(conn, self.char, "s", "b", trigger)["id"], row["id"])
        await self.sleep(sent, [dict(content="提醒你去拿快递", promise_type="scheduled_event",
                                     source_msg_id=row["source_msg_id"], trigger_at=row["trigger_at"])])
        self.assertEqual(len(self.promises()), 1)

    async def test_trial_and_disabled_memory_do_not_capture_reminders(self):
        await self.send("半小时后叫我", session="test")
        self.cfg["memory_settings"]["auto_summarize"] = False
        await self.send("半小时后叫我")
        self.assertEqual(self.promises(), [])

    async def test_sleep_deduplicates_a_reschedule_from_a_new_source(self):
        await self.send("半小时后提醒我拿快递")
        original, = self.promises()
        moved, _ = await self.send("10分钟后再提醒我拿快递")
        row, = self.promises()
        self.assertNotEqual(row["trigger_at"], original["trigger_at"])
        trigger = datetime.fromisoformat(row["trigger_at"])
        await self.sleep(trigger - timedelta(minutes=9), [
            dict(content="提醒拿快递", promise_type="scheduled_event",
                 source_msg_id=moved["user_message_id"], trigger_at=(trigger + timedelta(seconds=30)).isoformat())])
        self.assertEqual([(r["id"], r["trigger_at"], r["status"]) for r in self.promises()],
                         [(original["id"], row["trigger_at"], "pending")])

    async def test_edit_replaces_fast_reminder_during_sleep(self):
        await self.send("10分钟后提醒我拿快递")
        row, = self.promises()
        trigger = datetime.fromisoformat(row["trigger_at"])
        self.rt.messages.patch_message(row["source_msg_id"], raw_content="10分钟后提醒我喝水")
        with self.db.connect() as conn:
            self.assertIsNone(due_promise(conn, self.char, "s", "b", trigger))
        await self.sleep(trigger - timedelta(minutes=9), [
            dict(content="提醒你喝水", promise_type="scheduled_event",
                 source_msg_id=row["source_msg_id"], trigger_at=row["trigger_at"])])
        self.assertEqual([r["content"] for r in self.promises() if r["status"] == "pending"], ["提醒你喝水"])

    async def test_hidden_or_deleted_source_invalidates_pending_fast_reminder(self):
        for hide in (True, False):
            result, _ = await self.send("10分钟后提醒我拿快递")
            mid = result["user_message_id"]
            if hide:
                self.rt.messages.patch_message(mid, is_hidden=True)
                self.rt.messages.patch_message(mid, is_hidden=False)
            else:
                self.rt.messages.delete_message(mid, truncate_after=True)
            self.assertFalse(any(r["status"] == "pending" for r in self.promises()))

    async def test_delivery_rechecks_visibility_even_for_legacy_hidden_sources(self):
        await self.send("10分钟后提醒我拿快递")
        row, = self.promises()
        trigger = datetime.fromisoformat(row["trigger_at"])
        with self.db.connect() as conn:
            due = due_promise(conn, self.char, "s", "b", trigger)
            conn.execute("UPDATE messages SET is_hidden=1 WHERE id=?", (row["source_msg_id"],))
            self.assertIsNone(due_promise(conn, self.char, "s", "b", trigger))
            self.assertFalse(record_delivery(conn, due, self.char, "s", "b", trigger, 2))

    def test_direct_time_and_negative_evidence(self):
        now = datetime.fromisoformat("2026-06-10T10:00:00+08:00")
        for text, minutes in [("半小时后叫我", 30), ("10:15提醒我喝水", 15), ("十点半提醒我拿快递", 30),
                              ("二十分钟后提醒我起床", 20), ("10点半叫我吃饭", 30), ("说好了十分钟后一起复习", 10),
                              ("10分钟后叫我起床", 10), ("半小时后叫我开会", 30), ("10分钟后叫我一下", 10)]:
            self.assertEqual(near_term_request("u", text, "好", now)[1], now + timedelta(minutes=minutes))
        for text in ("他说10分钟后提醒我取件", "10分钟后不要提醒我取件", "“10分钟后提醒我取件”", "半小时后我要开会",
                     "10:99提醒我起床", "明天10:30提醒我开会", "如果10分钟后提醒我呢？", "10分钟后提醒我和半小时后叫我",
                     "十分钟后一起复习吗？", "我们没说好十分钟后一起复习"):
            self.assertIsNone(near_term_request("u", text, "好", now), text)

    def test_quick_capture_rejects_translation_nicknames_and_declined_requests(self):
        now = datetime.now().astimezone()
        for text, reply in (("10分钟后提醒我这句话怎么翻译", "好"),
                            ("10分钟后叫我小王", "好的，小王"),
                            ("10分钟后叫我开心果", "好"),
                            ("10分钟后叫我小可爱", "好"),
                            ("10分钟后提醒我喝水用英语怎么表达", "好"),
                            ("10分钟后提醒我喝水怎么说", "好"),
                            ("10分钟后提醒我喝水怎么写", "好"),
                            ("10分钟后提醒我喝水什么意思", "好"),
                            ("说好了十分钟后一起复习用英语怎么表达", "好"),
                            ("10分钟后提醒我喝水", "抱歉，我无法做到。"),
                            ("10分钟后提醒我喝水", "我做不到"),
                            ("10分钟后提醒我喝水", "没法帮你提醒"),
                            ("10分钟后提醒我喝水", "无法设置提醒"),
                            ("10分钟后提醒我拿快递", "抱歉，我没法设置提醒。"),
                            ("10分钟后提醒我拿快递", "抱歉，我没有定时提醒的能力。"),
                            ("10分钟后叫我", "对不起，我做不到。"),
                            ("10分钟后提醒我拿快递", "我暂时无法主动提醒你。")):
            with self.subTest(text=text, reply=reply):
                self.assertIsNone(near_term_request("u", text, reply, now))

    async def notify(self):
        await self.send("10分钟后提醒我拿快递")
        row, = self.promises()
        now = datetime.fromisoformat(row["trigger_at"])
        with self.db.connect() as conn:
            due = due_promise(conn, self.char, "s", "b", now)
            self.assertTrue(record_delivery(conn, due, self.char, "s", "b", now, 2))
        return now

    def reply_at(self, now, text):
        with patch("backend.storage.repositories.message_repo.utc_now_iso", return_value=now.isoformat()):
            self.rt.messages.create_turn_messages("s", "b", text, [] if text else [{"name": "image"}], "")
        with self.db.connect() as conn:
            self.assertFalse(self.rt.messages.awaiting_proactive_reply(conn, "s", "b"))
        return self.promises()[0]

    async def test_reply_releases_gate_without_inventing_completion(self):
        now = await self.notify()
        for text in ("", "等一下", "我还没去", "我已经吃完了", "拿完了吗？", "先聊点别的"):
            self.assertEqual(self.reply_at(now, text)["status"], "notified")
        self.assertEqual(self.reply_at(now, "拿完了")["status"], "resolved")

    async def test_departure_and_other_time_cancellations_only_acknowledge(self):
        now = await self.notify()
        for text in ("我去了", "这就去", "马上就去", "明天不用提醒我了", "下周不用提醒",
                     "取消10分钟后拿快递的提醒"):
            with self.subTest(text=text):
                self.assertEqual(self.reply_at(now, text)["status"], "notified")

    async def test_explicit_completion_only_closes_the_notified_item(self):
        await self.send("半小时后提醒我喝水")
        await self.send("10分钟后提醒我拿快递")
        rows = {r["content"]: r for r in self.promises()}
        now = datetime.fromisoformat(rows["提醒你拿快递"]["trigger_at"])
        with self.db.connect() as conn:
            due = due_promise(conn, self.char, "s", "b", now)
            self.assertTrue(record_delivery(conn, due, self.char, "s", "b", now, 2))
        self.reply_at(now, "已经去了")
        self.assertEqual({r["content"]: r["status"] for r in self.promises()},
                         {"提醒你拿快递": "resolved", "提醒你喝水": "pending"})

    async def test_explicit_done_after_an_acknowledgement(self):
        now = await self.notify()
        self.assertEqual(self.reply_at(now, "我来啦。")["status"], "notified")
        self.assertEqual(self.reply_at(now, "搞定了")["status"], "resolved")

    async def test_shared_noun_cannot_change_a_different_action(self):
        now = await self.notify()
        for text in ("取消寄快递的提醒", "我拿快递的时候已经把作业写完了", "快递改到10点半送了",
                     "快递改到10分钟后送了", "取消快递的提醒", "我寄完快递了", "我去拿快递了",
                     "我已经做完了", "我已经把作业写完了，拿快递的事等下再说"):
            with self.subTest(text=text):
                self.assertEqual(self.reply_at(now, text)["status"], "notified")
        self.assertEqual(self.reply_at(now, "我已经拿完快递了")["status"], "resolved")

    async def test_explicit_cancellation_matches_action_and_object(self):
        now = await self.notify()
        self.assertEqual(self.reply_at(now, "取消拿快递的提醒")["status"], "expired")

    async def test_sleep_cannot_override_an_ambiguous_reply_even_if_model_proposes_completion(self):
        await self.send("10分钟后提醒我拿快递")
        row, = self.promises()
        await self.send("取消寄快递的提醒")
        await self.send("我拿快递的时候已经把作业写完了")
        await self.send("取消快递的提醒")
        await self.sleep(datetime.now().astimezone(), resolved=[row["id"]])
        self.assertEqual(self.promises()[0]["status"], "pending")

    async def test_shared_subject_does_not_merge_distinct_tasks_or_nonoverlapping_windows(self):
        await self.send("10分钟后提醒我拿快递")
        row, = self.promises()
        trigger = datetime.fromisoformat(row["trigger_at"])
        other, _ = await self.send("等会儿提醒我寄快递")
        later, _ = await self.send("晚点还要提醒我拿快递")
        await self.sleep(trigger - timedelta(minutes=9), [
            dict(content="提醒寄快递", promise_type="scheduled_event",
                 source_msg_id=other["user_message_id"], trigger_at=row["trigger_at"]),
            dict(content="提醒拿快递", promise_type="scheduled_event",
                 source_msg_id=later["user_message_id"], trigger_at=(trigger + timedelta(hours=2)).isoformat())])
        self.assertCountEqual([r["content"] for r in self.promises()], ["提醒你拿快递", "提醒寄快递", "提醒拿快递"])

    async def test_reschedule_preserves_daily_usage_and_cancellation_is_not_completion(self):
        now = await self.notify()
        row = self.reply_at(now, "10分钟后再提醒我")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(datetime.fromisoformat(row["trigger_at"]), now + timedelta(minutes=10))
        self.assertEqual(self.reply_at(now, "取消提醒")["status"], "expired")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT delivered FROM proactive_daily_usage").fetchone()[0], 1)
            self.assertIsNone(due_promise(conn, self.char, "s", "b", now + timedelta(minutes=11)))

    async def test_dormant_restore_has_a_bounded_grace_without_changing_evidence(self):
        now = datetime.now().astimezone()
        day = (now.date() - timedelta(days=90)).isoformat()
        self.rt.memory_v2.save("memory_items", self.char, dict(
            id="old", text_full="旧日琐事", category="one_off_event", durability="temporary_state",
            source_date=day, importance=2, is_archived_dormant=1))
        with self.db.connect() as conn:
            lib = Library(conn, self.db, self.rt.active_pack, "local")
            row = lib.entry("live", "old")
            change(lib, dict(kind="live", id="old", action="enable", version=row["version"], request_id="wake"))
            for i in range(12):
                row = lib.entry("live", "old")
                change(lib, dict(kind="live", id="old", action="unfavorite" if i % 2 else "favorite",
                                 version=row["version"], request_id=f"toggle-{i}"))
            self.assertEqual(len(lib.history("live", "old")), 10)
        for days, archived in [(1, 0), (15, 1)]:
            await self.send("你好")
            await self.sleep(now + timedelta(days=days))
            row = self.rt.memory_v2.get("memory_items", self.char, "old")
            self.assertEqual((row["is_archived_dormant"], row["source_date"], row["recall_count"]),
                             (archived, day, 0))
