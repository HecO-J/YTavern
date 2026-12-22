"""Offline integration of trace receipts with real commits and a mocked model stream."""
import asyncio
import unittest
from unittest.mock import patch

from backend.prompt.living_memory import LivingMemoryContext, render_tail
from backend.storage.repositories.library_schema import bump_library
from backend.storage.repositories.memory_trace import clear_trace
from tools.living_memory_turn_cases import OfflineTurnFixture
from tools.living_memory_chat_cases import LIVE_TEXT, SEED_TEXT, LivingMemoryChatFixture


class MemoryTraceTests(OfflineTurnFixture, LivingMemoryChatFixture, unittest.IsolatedAsyncioTestCase):
    def active(self, msg):
        with self.db.connect() as conn:
            return conn.execute("""SELECT w.id FROM messages m JOIN swipes w ON w.message_id=m.id
                AND w.swipe_index=m.active_swipe_index WHERE m.id=?""", (msg,)).fetchone()[0]

    async def trace(self, msg, *, expected=200, **changes):
        body = dict(character_id=self.rt.active_pack.id, session_id=self.main, branch_id="shore",
                    message_id=msg, swipe_id=self.active(msg))
        result = await self.http.post("/api/chat/memory-trace", json={**body, **changes})
        self.assertEqual(result.status_code, expected, result.text)
        if expected == 200:
            self.assertIn("no-store", result.headers["Cache-Control"])
        return result.json()

    async def test_old_database_upgrade_does_not_turn_partial_receipts_into_empty_ones(self):
        from backend.storage.repositories.memory_trace import has_trace, upgrade_trace
        with self.db.connect() as conn:
            self.assertTrue(has_trace(conn))
            conn.execute("DROP TABLE memory_trace_refs")
            with self.assertRaisesRegex(ValueError, "凭据不完整"):
                upgrade_trace(conn)
            conn.execute("DROP TABLE memory_trace")
            self.assertFalse(has_trace(conn))
            upgrade_trace(conn)
            self.assertTrue(has_trace(conn))

    async def test_successful_reply_survives_restart_without_storing_source_text(self):
        self.cfg["memory_settings"]["seed_memory_enabled"] = True
        self.add_live()
        msg, sent = await self.submit("走到灯塔了吗")
        self.assertIn(LIVE_TEXT, sent)
        self.assertIn(SEED_TEXT, sent)
        self.restart()
        result = await self.trace(msg)
        self.assertTrue(result["recorded"])
        self.assertFalse(result["incomplete"])
        self.assertEqual({i["text"] for i in result["items"]}, {LIVE_TEXT, SEED_TEXT})
        with self.db.connect() as conn:
            for table in ("memory_trace", "memory_trace_refs"):
                stored = str([tuple(r) for r in conn.execute(f"SELECT * FROM {table}")])
                for fragment in ("灯塔", "我们继续走", "考虑一下"):
                    self.assertNotIn(fragment, stored)
            conn.execute("UPDATE memory_items SET subject_scope='third_party' WHERE id='lighthouse'")
        result = await self.trace(msg)
        live, = [i for i in result["items"] if i["kind"] == "live"]
        self.assertTrue(live["changed"])
        self.assertEqual(live["text"], "")
        self.add_live(text_full="后来没有去灯塔。")
        result = await self.trace(msg)
        live, = [i for i in result["items"] if i["kind"] == "live"]
        self.assertTrue(live["changed"])
        self.assertEqual(live["text"], "")
        with self.db.connect() as conn:
            clear_trace(conn, "coast", "live", "lighthouse")
        result = await self.trace(msg)
        self.assertEqual([i["kind"] for i in result["items"]], ["seed"])
        self.assertTrue(result["incomplete"])

    async def test_edit_in_flight_before_send_never_reaches_the_adapter(self):
        from backend.storage.repositories.memory_trace import ensure_prompt_current

        def intervening_edit(db, character_id, stamp):
            with db.connect() as conn:
                bump_library(conn, character_id)
            ensure_prompt_current(db, character_id, stamp)

        self.add_live()
        events = self.rt.broker.subscribe(self.main)
        try:
            with patch("backend.services.turn_runner.ensure_prompt_current", side_effect=intervening_edit), \
                    patch("backend.services.turn_runner.get_llm_adapter") as adapter:
                result = await self.http.post("/api/chat/send", json={
                    "session_id": self.main, "text": "走到灯塔了吗", "enable_tts": False})
                self.assertEqual(result.status_code, 200, result.text)
                async with asyncio.timeout(10):
                    while (event := await events.get())["type"] not in {"turn_error", "turn_completed"}:
                        pass
                self.assertEqual(event.get("code"), "memory_updated", event)
                adapter.return_value.stream_chat.assert_not_called()
        finally:
            self.rt.broker.unsubscribe(self.main, events)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_trace").fetchone()[0], 0)

    async def test_failed_cancelled_and_retried_swipes_are_independent(self):
        self.add_live()
        msg, _ = await self.submit("走到灯塔了吗", outcome="reject")
        await self.submit(target=msg, outcome="cancel")
        await self.submit(target=msg, outcome="late_error")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_trace").fetchone()[0], 0)
        await self.submit(target=msg)
        old = self.active(msg)
        self.assertTrue((await self.trace(msg))["recorded"])
        await self.submit(target=msg)
        self.assertNotEqual(self.active(msg), old)
        await self.trace(msg, swipe_id=old, expected=404)
        self.assertTrue((await self.trace(msg))["recorded"])
        with self.db.connect() as conn:
            conn.execute("DELETE FROM messages WHERE id=?", (msg,))
            for table in ("memory_trace", "memory_trace_refs"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    async def test_unavailable_replies_are_never_reconstructed(self):
        self.add_live()
        _, old = self.send("灯塔", "旧回复")
        self.assertFalse((await self.trace(old))["recorded"])
        msg, _ = await self.submit("走到灯塔了吗")
        await self.trace(msg, branch_id="trial_branch", expected=404)
        await self.trace(msg, character_id="different", expected=409)
        with self.db.connect() as conn:
            conn.execute("UPDATE swipes SET display_text='改过的回复' WHERE id=?", (self.active(msg),))
        self.assertFalse((await self.trace(msg))["recorded"])
        self.rt.messages.patch_message(msg, is_hidden=True)
        await self.trace(msg, expected=404)
        trial, _ = await self.submit("走到灯塔了吗", session=self.trial)
        await self.trace(trial, session_id=self.trial, branch_id="trial_branch", expected=404)

    async def test_remote_chat_only_is_denied_even_on_direct_call(self):
        _, msg = self.send("灯塔", "旧回复")
        from fastapi import HTTPException, Request, Response
        from backend.routes.chat import MemoryTraceRequest, memory_trace
        request = Request(dict(type="http", app=self.client.app, tavern_remote_listener=True))
        body = MemoryTraceRequest(character_id=self.rt.active_pack.id, session_id=self.main,
                                  branch_id="shore", message_id=msg, swipe_id=self.active(msg))
        with self.assertRaises(HTTPException) as failure:
            memory_trace(request, Response(), body)
        self.assertEqual(failure.exception.status_code, 403)

    async def test_model_request_checks_library_version_even_if_clock_is_unchanged(self):
        from backend.storage.repositories.memory_trace import ensure_prompt_current, prompt_stamp
        stamp = prompt_stamp(self.db, "coast")
        with self.db.connect() as conn:
            bump_library(conn, "coast")
        with self.assertRaisesRegex(ValueError, "记忆已更新"):
            ensure_prompt_current(self.db, "coast", stamp)

    async def test_render_records_only_whole_groups_after_both_clips(self):
        self.add_live()
        context = LivingMemoryContext(memories=[self.live(), dict(self.live(), text_full="山"*3000)])
        render_tail(context, "", [], 1)
        self.assertEqual(len(context.complete_recalls), 1)
        self.assertTrue(context.recalls_clipped)
        render_tail(context, "", [], 1, grounding="海"*5000)
        self.assertFalse(context.complete_recalls)
        self.assertTrue(context.recalls_clipped)
        render_tail(context, "", [], 1, mode="pause")
        self.assertFalse(context.complete_recalls)
        self.assertFalse(context.recalls_clipped)
