"""Offline, synthetic long-context integration tests. HTTP never leaves MockTransport."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from backend.attachments import registry
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.capabilities import calibration_key
from backend.llm.contracts import ModelCapabilities
from backend.prompt import token_cost
from backend.prompt.context_budget import estimate_input
from backend.prompt.world_info import WorldInfoEngine
from backend.services.connection_resolver import resolve_connection_from_config
from backend.services.prompt_service import load_session_bundle
from backend.services.sleep_scheduler import _consolidation_params, _fragment, preview_window_status
from backend.storage.repositories.sleep_repo import SleepRepository, StaleFragment, iter_sleep_messages
from tools.living_memory_chat_cases import LivingMemoryChatFixture, NOW
from tools.test_model_stream_completion import ANTHROPIC, OPENAI


MILLION = 1_048_576
LARGE = dict(window_strategy="watermark", max_window_turns=2560, max_window_tokens=MILLION,
             max_context_tokens=MILLION, summarizer_max_context_tokens=32_000, recall_mode="off")


async def wire_bytes(protocol, bundle, compiled):
    """Capture the real adapter's HTTP bytes with an entirely local, successful SSE response."""
    adapter, delta, finish = protocol
    bodies = []

    def respond(request):
        bodies.append(request.content)
        return httpx.Response(200, text="".join(f"data: {json.dumps(frame)}\n\n" for frame in (delta, finish)))

    params = GenerationParams(resolved=bundle["resolved_generation"])
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with patch(adapter.__module__ + ".build_async_client", return_value=client):
        events = [event async for event in adapter().stream_chat(bundle["profile"], "", compiled.messages, params)]
    if events[-1].kind != "done":
        raise AssertionError(events[-1].kind)
    body, = bodies
    return body


class LongContextTests(LivingMemoryChatFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.settings = self.cfg["memory_settings"]
        self.settings.update(LARGE)
        self.enterContext(patch("backend.services.song_store.list_songs", return_value=[]))

    def seed(self, start, size, content, attachment=None):
        """Insert consecutive synthetic pairs in one transaction without constructing a whole corpus."""
        stamp = NOW.isoformat()
        seqs = range(start, start + size)
        with self.db.connect() as conn:
            conn.executemany("""INSERT INTO messages(id,session_id,branch_id,seq,role,created_at,updated_at)
                VALUES(?,'main','shore',?,?,?,?)""",
                ((f"m{i}", i, "assistant" if (i - start) % 2 else "user", stamp, stamp) for i in seqs))
            conn.executemany("""INSERT INTO swipes(id,message_id,swipe_index,raw_content,display_text,
                attachments_json,created_at) VALUES(?,?,0,?,?,?,?)""",
                ((f"s{i}", f"m{i}", text, text, attachment(i) if attachment else "[]", stamp)
                 for i in seqs for text in (content(i),)))

    def capture_sleep(self):
        self.enterContext(patch("backend.services.sleep_scheduler.load_user_config", return_value=self.cfg))
        self.enterContext(patch("backend.services.sleep_scheduler.get_profile_api_key", return_value=""))
        self.cfg["providers"][0]["base_url"] = "http://localhost"
        calls = []

        async def complete(profile, credential, messages, params):
            calls.append((profile, messages, params.resolved))
            return {"content": json.dumps(dict(recent_summary="整理完毕", memories=[], promises_upsert=[],
                                               promises_resolve_ids=[], emotional_afterglow=dict(
                                                   text="", sentiment="neutral", ttl_days=2)))}

        self.enterContext(patch("backend.services.sleep_scheduler.get_llm_adapter",
                                return_value=SimpleNamespace(complete_once=complete)))
        return calls

    def sleep_state(self):
        return self.rt.memory_v2.get("rolling_context_state", "coast", "coast") or {}

    def run_sleep(self, reason="window"):
        return asyncio.run(self.rt.sleep_scheduler.run_due(self.main, "shore", reason, now=NOW))

    def add_reply_tails(self, seqs, source):
        stamp = NOW.isoformat()
        with self.db.connect() as conn:
            for seq in seqs:
                mid = f"tail{seq}"
                conn.execute("""INSERT INTO messages(id,session_id,branch_id,seq,role,source,created_at,updated_at)
                                VALUES(?,'main','shore',?,'assistant',?,?,?)""", (mid, seq, source, stamp, stamp))
                conn.execute("""INSERT INTO swipes(id,message_id,swipe_index,raw_content,display_text,created_at)
                                VALUES(?,?,0,'补充','补充',?)""", (f"s{mid}", mid, stamp))

    def test_first_reply_with_same_seq_continuation_seals_at_keep_floor(self):
        calls = self.capture_sleep()
        self.settings.update(window_strategy="legacy_half", max_window_turns=12, min_keep_turns_v2=11)
        self.seed(0, 22, str)
        self.add_reply_tails([1], "chat")
        self.assertFalse(self.run_sleep())
        self.seed(22, 2, str)
        plan = self.inspect("继续", context_draft={})["workbench"]["window_plan"]
        self.assertEqual((plan["window_turns"], plan["seal_group_count"], plan["seal_row_count"]), (12, 1, 3))
        self.assertTrue(self.run_sleep())
        self.assertEqual(json.loads(calls[0][1][1]["content"])["extract_ids"], ["m0", "m1", "tail1"])
        self.assertEqual(self.sleep_state()["last_settled_msg_id"], "tail1")
        self.assertEqual(self.sleep_state()["last_settled_seq"], 1)

    def test_all_replies_with_same_seq_proactive_messages_allow_window_and_manual_progress(self):
        calls = self.capture_sleep()
        self.settings.update(window_strategy="legacy_half", max_window_turns=12, min_keep_turns_v2=6)
        self.seed(0, 48, str)
        self.add_reply_tails(range(1, 48, 2), "proactive")
        for n, reason in enumerate(("window", "manual", "window", "manual"), 1):
            with self.subTest(batch=n, reason=reason):
                self.assertTrue(self.run_sleep(reason))
                end = 12 * n - 1
                expected = [mid for seq in range(end - 10, end + 1, 2)
                            for mid in (f"m{seq - 1}", f"m{seq}", f"tail{seq}")]
                self.assertEqual(json.loads(calls[-1][1][1]["content"])["extract_ids"], expected)
                self.assertEqual(self.sleep_state()["last_extracted_seq"], end)
                self.assertEqual(self.sleep_state()["last_settled_seq"], min(end, 35))
        self.assertFalse(self.run_sleep("manual"))
        self.assertEqual(len(calls), 4)

    def test_stale_active_index_and_regenerating_swipe_use_chat_evidence_through_commit(self):
        calls = self.capture_sleep()
        self.settings.update(window_strategy="legacy_half", max_window_turns=12)
        self.seed(0, 24, lambda i: f"原文{i}")
        with self.db.connect() as conn:
            conn.execute("UPDATE messages SET active_swipe_index=9 WHERE id IN ('m1','m3')")
            conn.execute("""INSERT INTO swipes(id,message_id,swipe_index,display_text,reply_status,created_at)
                            VALUES('draft','m3',9,'未完成','regenerating','now')""")
        rows = self.rt.memory.get_active_branch_messages(self.main, "shore")
        store = SleepRepository(self.rt.memory_v2)
        snap = store.snapshot(self.main, "shore", rows[:12], True, None)
        evidence = store.evidence_sources(snap, {"m1": {None}, "m3": {None}})
        self.assertEqual([evidence[mid]["swipe_id"] for mid in ("m1", "m3")], ["s1", "s3"])
        self.assertTrue(self.run_sleep())
        payload = json.loads(calls[0][1][1]["content"])
        self.assertEqual([line["text"] for line in payload["messages"]], [r["display_text"] for r in rows[:12]])
        self.assertEqual(self.sleep_state()["last_settled_seq"], 11)

    def test_missing_visible_swipe_blocks_both_cursors_and_invalidates_an_open_snapshot(self):
        calls = self.capture_sleep()
        self.settings.update(max_window_turns=12)
        self.seed(0, 30, lambda i: str(i))
        with self.db.connect() as conn:
            conn.execute("UPDATE messages SET seq=1 WHERE id='m2'")
            rows = list(iter_sleep_messages(conn, self.main, "shore", -1, 9))
        store = SleepRepository(self.rt.memory_v2)
        snap = store.snapshot(self.main, "shore", rows, True, None)
        with self.db.connect() as conn:
            conn.execute("UPDATE swipes SET reply_status='regenerating' WHERE id='s2'")
            self.assertEqual([r["id"] for r in iter_sleep_messages(conn, self.main, "shore", -1)], ["m0"])
        with self.assertRaises(StaleFragment):
            store.before_request(snap)
        self.assertFalse(self.run_sleep())
        with self.db.connect() as conn:
            conn.execute("DELETE FROM swipes WHERE id='s2'")
        self.assertFalse(self.run_sleep("manual"))
        self.assertFalse(calls)
        for key in ("last_settled_seq", "last_extracted_seq"):
            self.assertEqual(self.sleep_state().get(key, -1), -1)

    def test_half_window_retreats_before_same_seq_question_or_whole_next_exchange(self):
        calls = self.capture_sleep()
        self.settings.update(window_strategy="legacy_half", max_window_turns=12)
        self.seed(0, 24, lambda i: f"段落{i}")
        for tied in (("m12",), ("m12", "m13")):
            with self.subTest(tied=tied), self.db.connect() as conn:
                conn.executemany("UPDATE messages SET seq=11 WHERE id=?", [(mid,) for mid in tied])
                rows = list(iter_sleep_messages(conn, self.main, "shore", -1))
                plan = preview_window_status(rows, self.settings)
                self.assertEqual((plan.seal_group_count, plan.seal_row_count), (5, 10))
                self.assertEqual(rows[9]["id"], "m9")
        self.assertTrue(self.run_sleep())
        self.assertEqual(self.sleep_state()["last_settled_seq"], 9)
        self.assertEqual(json.loads(calls[0][1][1]["content"])["extract_ids"], [f"m{i}" for i in range(10)])
        self.seed(24, 10, lambda i: f"新增{i}")
        self.assertTrue(self.run_sleep())
        self.assertEqual(json.loads(calls[1][1][1]["content"])["extract_ids"], [f"m{i}" for i in range(10, 22)])

    def test_first_tied_exchange_waits_for_keep_floor_then_advances_as_one_unit(self):
        calls = self.capture_sleep()
        self.settings.update(window_strategy="legacy_half", max_window_turns=12, min_keep_turns_v2=11)
        self.seed(0, 24, lambda i: f"原话{i}")
        with self.db.connect() as conn:
            conn.execute("UPDATE messages SET seq=1 WHERE id IN ('m2','m3')")
            rows = list(iter_sleep_messages(conn, self.main, "shore", -1, 1))
        with self.assertRaises(StaleFragment):
            SleepRepository(self.rt.memory_v2).snapshot(self.main, "shore", rows[:2], True, None)
        self.assertFalse(self.run_sleep())
        self.assertFalse(calls)
        self.seed(24, 2, lambda i: f"新增{i}")
        self.assertTrue(self.run_sleep())
        self.assertEqual(json.loads(calls[0][1][1]["content"])["extract_ids"], ["m0", "m1", "m2", "m3"])
        self.assertEqual(self.sleep_state()["last_settled_seq"], 1)
        self.assertEqual(self.sleep_state()["last_settled_msg_id"], "m3")

    def test_explicit_half_window_summary_uses_own_ema_schema_and_keyless_lan_profile(self):
        calls = self.capture_sleep()
        self.settings.update(window_strategy="legacy_half", max_window_turns=12,
                             max_context_tokens=8192, summarizer_max_context_tokens=32_000)
        self.seed(0, 24, lambda i: str(i) + "稿" * 2100)
        schema = {"type": "json_schema", "json_schema": {"name": "summary", "description": "说明" * 1800}}
        body = dict(tools=[dict(name="lookup", description="大" * 40_000)], tool_choice="auto",
                    extra_body=dict(functions=[dict(name="search")], function_call="auto", response_format=schema))
        provider = dict(id="lan", name="lan", vendor="vllm", protocol="openai_compat", requires_key=False,
                        base_url="http://192.168.1.10:8000/v1", extra_body=body,
                        models=[dict(id="summary", context_window=131_072)])
        self.cfg["providers"].append(provider)
        self.cfg.update(summarizer_provider_id="lan", summarizer_model_id="summary")
        _, summary = resolve_connection_from_config(self.cfg, "lan", "summary")
        chat = load_session_bundle(self.rt, self.main)["profile"]
        for key, actual in ((calibration_key(chat), 75), ("openai_compat:summary", 110),
                            (calibration_key(summary), 160)):
            self.rt.memory_repo.record_token_calibration(key, 100, actual)
        self.assertTrue(self.run_sleep(), self.sleep_state())
        (profile, messages, resolved), = calls
        self.assertFalse(profile.requires_key)
        self.assertIn("tools", body)
        self.assertIn("functions", body["extra_body"])
        self.assertEqual(profile.extra_body, {"extra_body": {"response_format": schema}})
        self.assertEqual(resolved.extra_body["response_format"], schema)
        self.assertFalse(resolved.extra_body.keys() & {"tools", "functions", "tool_choice", "function_call"})
        schema_cost = token_cost.estimate_text_tokens(
            json.dumps(dict(response_format=schema), ensure_ascii=False, separators=(",", ":")), ema_ratio=1.6)
        self.assertLessEqual(estimate_input(messages, 1.6) + schema_cost, 32_000)
        self.assertGreater(estimate_input(messages), 8192)
        ids = json.loads(messages[1]["content"])["extract_ids"]
        self.assertLess(len(ids), 12)
        self.assertEqual(self.sleep_state()["last_settled_seq"], len(ids) - 1)

    def test_key_required_profile_cannot_run_without_a_credential(self):
        calls = self.capture_sleep()
        self.cfg["providers"][0].update(base_url="https://example.invalid", requires_key=True)
        self.seed(0, 2, lambda i: str(i))
        self.assertFalse(self.run_sleep("manual"))
        self.assertFalse(calls)
        self.assertEqual(self.sleep_state()["last_extracted_seq"], -1)

    def test_top_level_schema_reduces_both_chat_and_sleep_allowances(self):
        calls = self.capture_sleep()
        self.settings.update(max_context_tokens=32_000, max_window_turns=12, summarizer_max_context_tokens=8192)
        body = {"schema": {"type": "object", "description": "文" * 4000}}
        self.cfg["providers"][0]["extra_body"] = body
        self.seed(0, 24, lambda i: str(i) + "稿" * 850)
        charge = token_cost.estimate_text_tokens(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
        bundle, compiled = self.compile("继续")
        report = bundle["context_budget"]
        self.assertEqual(report["message_input_limit"], 32_000 - charge)
        self.assertEqual(report["estimated_input"], estimate_input(compiled.messages) + charge)
        self.assertTrue(self.run_sleep())
        (_, messages, resolved), = calls
        self.assertEqual(resolved.extra_body["schema"], body["schema"])
        self.assertLessEqual(estimate_input(messages) + charge, 8192)
        self.assertGreater(estimate_input(messages) + charge + 2 * token_cost.estimate_text_tokens("稿" * 850), 8192)

    def test_send_replaces_client_document_costs_before_persistence(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(registry, "UPLOADS_DIR", root))
        self.enterContext(patch("backend.routes.chat.UPLOADS_DIR", root))
        self.enterContext(patch("backend.routes.chat.load_user_config", return_value=self.cfg))
        self.enterContext(patch("backend.services.turn_runner.load_user_config", return_value=self.cfg))

        async def finish(ctx):
            ctx.rt.guard.release_turn(ctx.turn_id)

        self.enterContext(patch("backend.services.turn_runner._execute_turn_stream", finish))
        upload = self.client.post("/api/chat/upload", params=dict(filename="notes.txt", pack=self.rt.active_pack.id),
                                  content=("文" * 16_000).encode()).raise_for_status().json()
        original = {k: v for k, v in upload.items() if k.startswith("expanded_")}
        self.assertGreater(original["expanded_token_cost"], 14_500)
        bare = {k: v for k, v in upload.items() if k not in original}
        invalid = dict(bare, stored_name="att_unknown_notes.txt", url="")
        with patch.object(registry.get_attachment_registry(), "extract_text_from_file",
                          side_effect=AssertionError("read before authorizing the batch")):
            rejected = self.client.post("/api/chat/send", json=dict(session_id=self.main, attachments=[bare, invalid]))
            self.assertEqual(rejected.status_code, 400)
        forged = dict(expanded_token_cost=1, text_token_cost=1, expanded_token_stats=[1, 0],
                      expanded_text_sha256="0" * 64, preview_text="")
        items = [dict(upload, **forged), dict(bare, text_token_cost=1), bare,
                 dict(upload, expanded_token_cost=900_000), dict(kind="text", name="inline.txt", **forged)]
        response = self.client.post("/api/chat/send", json=dict(session_id=self.main, text="阅读", attachments=items))
        self.assertEqual(response.status_code, 200, response.text)
        with self.db.connect() as conn:
            raw, = conn.execute("SELECT attachments_json FROM swipes WHERE message_id=?",
                                (response.json()["user_message_id"],)).fetchone()
        saved = json.loads(raw)
        for item in saved[:-1]:
            self.assertEqual({k: item.get(k) for k in original}, original)
        self.assertFalse(saved[-1].keys() & original.keys())
        self.assertTrue(all("text_token_cost" not in item for item in saved))

    def test_warm_short_file_cost_cannot_hide_a_different_upload_with_the_same_preview(self):
        self.capture_sleep()
        self.settings.update(max_window_turns=100, max_window_tokens=17_000)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(registry, "UPLOADS_DIR", root))
        name = "notes.txt"
        preview = "原" * 250
        full = preview + "文" * (16_000 - len(preview))
        (root / "short.txt").write_bytes(preview.encode())
        (root / "long.txt").write_bytes(full.encode())
        parser, parsed = registry.get_attachment_registry().parse_upload(name, preview.encode())
        short = parser.to_descriptor("short", name, "short.txt", parsed, len(preview.encode()))
        short["preview_text"] = preview
        self.assertLess(token_cost.estimate_row_cost(dict(attachments=[short])), 300)
        # A historical row copied all expanded_* fields, including the unrounded stats.
        copied = dict(short, id="long", stored_name="long.txt", url="/api/uploads/long.txt", size=len(full.encode()))
        row = dict(raw_content="0", attachments_json=json.dumps([copied]))
        self.seed(0, 24, str, lambda i: row["attachments_json"] if i == 0 else "[]")
        expected = estimate_input([dict(content="0\n\n" + parser.to_prompt_text(full, name))]) - 3
        self.assertAlmostEqual(expected, 14_742, delta=5)
        self.assertEqual(token_cost.estimate_row_cost(row), expected)
        plan = self.inspect("继续", context_draft={})["workbench"]["window_plan"]
        self.assertGreater(plan["window_tokens"], plan["high_water_tokens"])
        self.assertTrue(plan["should_seal"])
        self.assertTrue(self.run_sleep())
        self.assertEqual(self.sleep_state()["last_settled_seq"], 1)

    def test_real_document_crosses_high_water_and_old_descriptors_are_priced_outside_sqlite(self):
        self.capture_sleep()
        self.settings.update(max_window_turns=100, max_window_tokens=17_000)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(registry, "UPLOADS_DIR", root))
        raw = ("原" * 16_000 + "省略" * 10_000).encode()
        (root / "notes.txt").write_bytes(raw)
        parsers = registry.get_attachment_registry()
        parser, parsed = parsers.parse_upload("notes.txt", raw)
        descriptor = parser.to_descriptor("document", "notes.txt", "notes.txt", parsed, len(raw))
        self.assertEqual(len(descriptor["preview_text"]), 200)
        self.assertGreater(descriptor["expanded_token_cost"], 14_500)
        self.assertLess(descriptor["expanded_token_cost"], 15_000)
        block = parser.to_prompt_text(parsed.extracted_text, "notes.txt")
        self.assertEqual(descriptor["expanded_text_sha256"], hashlib.sha256(block.encode()).hexdigest())
        self.assertNotIn("extracted_text", descriptor)
        self.seed(0, 24, lambda i: str(i), lambda i: json.dumps([descriptor]) if i == 0 else "[]")
        service = self.rt.sleep_scheduler
        connect = self.db.connect
        open_reads = []

        @contextmanager
        def tracked():
            with connect() as conn:
                open_reads.append(conn)
                try:
                    yield conn
                finally:
                    open_reads.remove(conn)

        self.enterContext(patch.object(self.db, "connect", tracked))
        reads = []
        extract = parsers.extract_text_from_file

        def observed(*args, **kwargs):
            reads.append(len(open_reads))
            return extract(*args, **kwargs)

        self.enterContext(patch.object(parsers, "extract_text_from_file", observed))
        fresh = service._prepare(self.main, "shore", "window", NOW, None)
        self.assertTrue(fresh[4])
        self.assertEqual(reads, [])
        preview, compiled = self.compile("继续", context_draft={})
        self.assertTrue(preview["workbench"]["window_due"])
        self.assertEqual(preview["context_budget"]["removed_for_capacity"], 0)
        self.assertIn(block, str(next(m["content"] for m in compiled.messages if m["role"] == "user")))
        self.assertEqual(reads, [0])
        # Change only the clipped tail. The cached upload must be remeasured
        # once for this file version even though its prompt digest is unchanged.
        (root / "notes.txt").write_bytes(raw + b"!")
        legacy = {k: v for k, v in descriptor.items() if not k.startswith("expanded_")}
        short = parser.to_descriptor("small", "notes.txt", "notes.txt", parser.parse_bytes(b"x", "notes.txt"), 1)
        _, _, _, supp, raw_cost = token_cost.text_token_stats("字")
        unrelated = dict(legacy, expanded_text_sha256=hashlib.sha256("字".encode()).hexdigest(),
                         expanded_token_cost=1, expanded_token_stats=[raw_cost, supp], preview_text="")
        reads.clear()
        for case, item in (
            ("missing digest", dict(legacy, expanded_token_cost=500, expanded_token_stats=[500, 0])),
            ("below preview", dict(short, preview_text=descriptor["preview_text"])),
            ("cached text without a file label", unrelated),
            ("forged cost", dict(descriptor, expanded_token_cost=1, expanded_token_stats=[1, 0], preview_text="")),
            ("mismatched stats", dict(descriptor, expanded_token_cost=500)),
            ("legacy alias", dict(legacy, text_token_cost=1)),
            ("missing cost", legacy),
        ):
            with self.subTest(case=case):
                with self.db.connect() as conn:
                    conn.execute("UPDATE swipes SET attachments_json=? WHERE id='s0'", (json.dumps([item]),))
                old = service._prepare(self.main, "shore", "window", NOW, None)
                self.assertIsNotNone(old)
                self.assertTrue(old[4])
                self.assertEqual([r["id"] for r in old[0]], [r["id"] for r in fresh[0]])
                self.assertEqual(reads, [0])
        self.assertEqual(reads, [0])
        old_preview, _ = self.compile("继续", context_draft={})
        self.assertEqual(old_preview["workbench"]["window_plan"], preview["workbench"]["window_plan"])
        self.assertEqual(reads, [0, 0])

    def test_truncated_preview_uses_unsettled_window_for_due_status(self):
        self.settings.update(max_context_tokens=2048, max_window_turns=100)
        self.seed(0, 170, lambda i: f"行{i}" + "甲" * 90)
        for settled, due in ((-1, True), (1, False)):
            with self.subTest(settled=settled):
                self.rt.memory_v2.save("rolling_context_state", "coast", dict(
                    primary_session_id=self.main, primary_branch_id="shore", last_settled_seq=settled,
                    recent_summary="上次记录" if settled >= 0 else ""))
                report = self.inspect("继续", context_draft={}, include_messages=False)["workbench"]
                self.assertTrue(report["history_truncated"])
                self.assertLess(report["completed_turns"], 85)
                self.assertEqual(report["window_plan"]["window_turns"], 85 if due else 84)
                self.assertEqual(report["window_due"], due)
                self.assertEqual(report["window_plan"]["should_seal"], due)

    def test_cold_world_replay_includes_earlier_ids_at_the_first_paged_sequence(self):
        self.settings.update(max_context_tokens=2048)
        self.seed(0, 100, lambda i: "远山" if i == 16 else f"行{i}" + "文" * 90)
        with self.db.connect() as conn:
            conn.execute("UPDATE messages SET seq=17 WHERE id IN ('m16','m18')")
        bundle = load_session_bundle(self.rt, self.main)
        bundle["world_info"] = WorldInfoEngine([
            dict(uid="a", key=["远山"], sticky=60, content="晴朗", comment="远处景色")])
        with patch.object(self.rt.memory, "earlier_world_history",
                          wraps=self.rt.memory.earlier_world_history) as earlier:
            _, compiled = self.compile("继续", bundle=bundle, context_draft={})
        earlier.assert_called_once_with(self.main, "shore", 17, "m18")
        self.assertEqual(compiled.activated_world_info, ["远处景色"])

    def test_interrupted_reply_never_receives_the_anthropic_wire_breakpoint(self):
        self.seed(0, 4, lambda i: f"段落{i}")
        bundle = load_session_bundle(self.rt, self.main)
        bundle["profile"] = ConnectionProfile("test", "test", provider_type="anthropic", vendor="anthropic",
                                              model_id="fixture", base_url="https://example.invalid")
        for status in ("stopped", "interrupted", "interrupted:timeout", "failed:network"):
            with self.subTest(status=status):
                with self.db.connect() as conn:
                    conn.execute("UPDATE swipes SET reply_status=? WHERE id='s3'", (status,))
                _, compiled = self.compile("继续", bundle=bundle)
                end = compiled.stable_history_end_index
                self.assertEqual(compiled.messages[end]["content"], "段落1")
                self.assertEqual(compiled.messages[end + 2]["reply_status"], status)
                data = json.loads(asyncio.run(wire_bytes(ANTHROPIC, bundle, compiled)))
                turns = [m["content"] for m in data["messages"] if m["role"] == "assistant"]
                self.assertIn("cache_control", turns[0][-1])
                self.assertEqual(turns[1], "段落3")

    @contextmanager
    def history_reads(self):
        """Count materialized swipe bodies and actual SQLite page queries, excluding counter scans."""
        bodies, pages = [], []
        connect = self.db.connect

        def observe(cursor, values):
            row = sqlite3.Row(cursor, values)
            if "swipe_id" in row.keys() and "thought_text" in row.keys():
                bodies.append(row["seq"])
            return row

        @contextmanager
        def traced():
            with connect() as conn:
                conn.row_factory = observe
                conn.set_trace_callback(lambda sql: pages.append(sql) if "AS swipe_id" in sql else None)
                yield conn

        with patch.object(self.db, "connect", traced), \
                patch.object(self.rt.memory, "prompt_history", side_effect=AssertionError("fixed row read")), \
                patch.object(self.rt.memory, "get_active_branch_messages", side_effect=AssertionError("full read")):
            yield bodies, pages

    def test_mass_short_messages_and_mixed_100k_500k_1m_envelopes(self):
        self.settings["auto_summarize"] = False
        self.seed(0, 20_000, lambda i: "问" if not i % 2 else "答")
        with self.history_reads() as (bodies, pages):
            bundle, _ = self.compile("继续", context_draft={})
        self.assertEqual(len(bodies), 6000)
        self.assertEqual(bodies[-1], 14_000)
        self.assertTrue(bundle["workbench"]["history_truncated"])
        self.assertGreater(len(pages), 1)
        self.assertTrue(all("LIMIT 256" in sql or "LIMIT 112" in sql for sql in pages))
        self.assertTrue(all("(m.seq, m.id) <" in sql for sql in pages[1:]))

        document = json.dumps([dict(kind="text", name="长文.txt", preview_text="合成附件" * 4000)],
                              ensure_ascii=False)
        self.seed(20_000, 5000, lambda i: f"第{i}条" + "海岸风声" * 54 + "😸🌊" * 9,
                  lambda i: document if i % 1000 == 998 else "[]")
        for target in (100_000, 500_000, MILLION):
            with self.subTest(target=target), self.history_reads() as (bodies, pages):
                start = perf_counter()
                bundle, compiled = self.compile("继续", context_draft={"max_context_tokens": target})
                elapsed = perf_counter() - start
                report = bundle["context_budget"]
                limit = min(target, MILLION - 31_457 - report["reserved_output_tokens"])
                self.assertEqual(report["target"], target)
                self.assertEqual(report["model_context_window"], MILLION)
                self.assertEqual(report["safety_margin_tokens"], 31_457)
                self.assertEqual(report["input_limit"], limit)
                self.assertEqual(report["estimated_input"], estimate_input(compiled.messages))
                self.assertLessEqual(report["estimated_input"], limit)
                self.assertGreater(report["estimated_input"], limit * 0.97)
                self.assertIn("合成附件", compiled.messages[compiled.stable_history_end_index - 1]["content"])
                self.assertGreater(len(pages), 1)
                self.assertLess(len(bodies), 5000)
                self.assertEqual(bodies, list(range(24_999, 24_999 - len(bodies), -1)))
                self.assertLess(elapsed, 12, f"{target}: {elapsed:.3f}s")
                print(f"target={target} input={report['estimated_input']} rows={len(bodies)}/25000 "
                      f"pages={len(pages)} compile={elapsed:.3f}s")

    def test_fit_reuses_one_measurement_for_a_million_character_message(self):
        text = "海" * 1_000_000
        self.send(text)
        measurements = []
        measure = token_cost._measure

        def count(value):
            if value == text:
                measurements.append(len(value))
            return measure(value)

        with patch.object(token_cost, "DEFAULT_TOKEN_COST_CACHE", token_cost.TokenCostCache()), \
                patch.object(token_cost, "_measure", count), patch.object(self.rt, "plugin_manager") as plugins:
            plugins.run_before_prompt.return_value = {"extra_system_context": "临时" * 100_000}
            bundle, compiled = self.compile("下一步")
        self.assertTrue(bundle["context_budget"]["plugin_omitted"])
        self.assertEqual(measurements, [len(text)])
        self.assertEqual(bundle["context_budget"]["estimated_input"], estimate_input(compiled.messages))

    def test_history_off_reads_only_current_question_and_placeholder(self):
        self.seed(0, 300, lambda i: f"旧内容{i}")
        user, _ = self.send("本轮问题", answer="")
        bundle = load_session_bundle(self.rt, self.main)
        bundle["preset"] = {"prompt_order": [{"order": [{"identifier": "chatHistory", "enabled": False}]}]}
        with self.history_reads() as (bodies, pages):
            _, compiled = self.compile(bundle=bundle, read_only=False)
            self.assertEqual(bodies, [301, 300])
            self.assertIn("LIMIT 2", pages[0])
        self.assertEqual(compiled.messages[-1]["content"], "本轮问题")
        self.assertNotIn("旧内容", str(compiled.messages))
        self.rt.messages.patch_message(user, is_hidden=True)
        _, hidden = self.compile(bundle=bundle, read_only=False)
        self.assertNotIn("本轮问题", str(hidden.messages))
        self.assertNotIn("旧内容", str(hidden.messages))

    def test_vendor_scoped_calibration_precedes_legacy_even_at_ratio_one(self):
        bundle = load_session_bundle(self.rt, self.main)
        repo = self.rt.memory_repo
        profiles = [ConnectionProfile(id="same", name="test", model_id="shared", vendor=vendor,
                                      context_window=MILLION) for vendor in ("openai", "siliconflow", "qwen")]
        for _ in range(5):
            repo.record_token_calibration("openai_compat:shared", 100, 110)
            repo.record_token_calibration(calibration_key(profiles[0]), 100, 130)
        repo.record_token_calibration(calibration_key(profiles[1]), 100, 100)
        for profile, expected, samples, margin in zip(profiles, (1.3, 1., 1.1), (5, 1, 5), (31457, 31457, 20971)):
            with self.subTest(vendor=profile.vendor):
                bundle["profile"] = profile
                result, compiled = self.compile("海风" * 100, bundle=bundle)
                report = result["context_budget"]
                self.assertAlmostEqual(result["token_scale"], expected)
                self.assertEqual(report["calibration_samples"], samples)
                self.assertEqual(report["safety_margin_tokens"], margin)
                self.assertEqual(report["input_limit"], MILLION - margin - report["reserved_output_tokens"])
                self.assertEqual(compiled.token_breakdown["l3"], round(184 * expected))
        self.assertEqual(repo.get_ema_ratio("openai_compat:shared"), 1.1)

    def test_same_swipe_edit_regeneration_visibility_and_active_fork_reprice_l3(self):
        repo = self.rt.messages
        user, assistant, swipe = repo.create_turn_messages(self.trial, "trial_branch", "原问题", [], "")
        repo.update_swipe_result(swipe, thought_text="", raw_content="原答", display_text="原答")

        def check(expected):
            bundle, compiled = self.compile("继续", sid=self.trial)
            turns = [m["content"] for m in compiled.messages if m["role"] != "system"]
            self.assertEqual(turns, [*expected, "继续"])
            with patch.object(token_cost, "DEFAULT_TOKEN_COST_CACHE", token_cost.TokenCostCache(max_entries=0)):
                self.assertEqual(bundle["context_budget"]["estimated_input"], estimate_input(compiled.messages))
                self.assertEqual(compiled.token_breakdown["l3"],
                                 sum(token_cost.estimate_text_tokens(t) for t in turns))
            return bundle["context_budget"]["estimated_input"]

        initial = check(["原问题", "原答"])
        edited, answer = "海" * 400, "🌊" * 300
        repo.patch_message(user, raw_content=edited)
        self.assertGreater(check([edited, "原答"]), initial)
        pending, _ = repo.add_swipe_placeholder(assistant, "fixture", stage=True)
        check([edited, "原答"])
        repo.update_swipe_result(pending, thought_text="", raw_content=answer, display_text=answer)
        cost = check([edited, answer])
        repo.patch_message(assistant, is_hidden=True)
        self.assertLess(check([edited]), cost)
        repo.patch_message(assistant, is_hidden=False)
        self.rt.sessions.fork_branch(self.trial, "分支", assistant)
        branch_user, _, _ = repo.create_turn_messages(
            self.trial, self.rt.sessions.get_session(self.trial)["active_branch_id"], "分支问题", [], "")
        repo.patch_message(branch_user, raw_content="分支改写")
        check([edited, answer, "分支改写"])
        self.rt.sessions.update_session(self.trial, {"active_branch_id": "trial_branch"})
        self.assertEqual(check([edited, answer]), cost)

    def test_legacy_default_retains_the_eightieth_reply_boundary(self):
        self.settings.pop("window_strategy")
        self.settings.update(max_window_turns=80, max_window_tokens=16_000)
        self.automatic("proactive", "开场")
        self.seed(1, 160, lambda i: f"短句{i}")
        rows = self.rt.memory.get_active_branch_messages(self.main, "shore")
        plan = preview_window_status(rows, self.settings)
        self.assertEqual(plan.strategy, "legacy_half")
        self.assertFalse(_fragment(rows[:-1], self.settings, "window"))
        self.assertEqual(_fragment(rows, self.settings, "window"), rows[:81])
        self.assertEqual(self.inspect("继续", context_draft={})["workbench"]["window_plan"]["seal_group_count"], 40)

    def test_watermark_preserves_every_wire_prefix_and_commits_only_submitted_turns(self):
        def content(i):
            return f"{i:04d}" + "山风" * 2700

        pair_cost = 2 * token_cost.estimate_row_cost({"raw_content": content(0)})
        self.settings.update(max_window_turns=100, max_window_tokens=100 * pair_cost)
        self.seed(0, 130, content)
        self.rt.memory_v2.save("rolling_context_state", "coast", dict(
            primary_session_id=self.main, primary_branch_id="shore", recent_summary="此前一起看过海。"))
        service = self.rt.sleep_scheduler
        self.cfg["providers"][0].update(base_url="http://localhost", vendor="siliconflow",
                                        extra_body={"thinking_budget": 4096})
        self.cfg["providers"][0]["models"][0]["thinking_mode"] = "native_on"
        self.enterContext(patch("backend.services.sleep_scheduler.load_user_config", return_value=self.cfg))
        self.enterContext(patch("backend.services.sleep_scheduler.get_profile_api_key", return_value=""))
        calls, params_seen = [], []

        async def complete(profile, credential, messages, params):
            calls.append(messages)
            params_seen.append(params)
            answer = dict(recent_summary="整理了前面的交谈。", memories=[], promises_upsert=[],
                          promises_resolve_ids=[], emotional_afterglow=dict(text="", sentiment="neutral", ttl_days=2))
            return {"content": json.dumps(answer) if len(calls) != 2 else "invalid"}

        self.enterContext(patch("backend.services.sleep_scheduler.get_llm_adapter",
                                return_value=SimpleNamespace(complete_once=complete)))

        async def grow():
            previous = b""
            for count in range(65, 86):
                if count > 65:
                    self.seed(count * 2 - 2, 2, content)
                bundle, compiled = self.compile(f"草稿{count}", context_draft={})
                wb = bundle["workbench"]
                plan = wb["window_plan"]
                self.assertEqual(wb["window_strategy"], "watermark")
                self.assertEqual(plan["window_tokens"], count * pair_cost)
                self.assertEqual(plan["window_turns"], count)
                self.assertEqual(plan["should_seal"], count == 85)
                self.assertEqual(wb["window_due"], count == 85)
                self.assertEqual(plan["seal_group_count"], 20 if count == 85 else 0)
                self.assertEqual(plan["seal_row_count"], 40 if count == 85 else 0)
                self.assertEqual(wb["retained_history_turns"], count)
                self.assertEqual(compiled.stable_history_end_index, compiled.static_prefix_message_count + 2 * count - 1)
                raw = await wire_bytes(OPENAI, bundle, compiled)
                # Check actual serialized bytes, excluding the moving L4 notes and draft.
                prefix = json.dumps(compiled.messages[:compiled.stable_history_end_index + 1],
                                    ensure_ascii=False, separators=(",", ":")).encode()[:-1]
                self.assertIn(b'"messages":' + prefix, raw)
                self.assertTrue(prefix.startswith(previous), f"history moved at turn {count}")
                previous = prefix
            self.assertFalse(calls)

        def state():
            return self.rt.memory_v2.get("rolling_context_state", "coast", "coast")

        def submitted(index, start):
            self.assertLessEqual(estimate_input(calls[index]), 32_000)
            params = params_seen[index]
            self.assertEqual(params.resolved.purpose, "sleep")
            self.assertEqual(params.resolved.reserved_output_tokens, params.resolved.max_output_tokens + 4096)
            payload = json.loads(calls[index][1]["content"])
            evidence = payload["messages"]
            self.assertGreater(len(evidence), 0)
            self.assertLess(len(evidence), 40)
            self.assertEqual([r["role"] for r in evidence], ["user", "assistant"] * (len(evidence) // 2))
            ids = [f"m{i}" for i in range(start, start + len(evidence))]
            self.assertEqual([r["id"] for r in evidence], ids)
            self.assertEqual(payload["extract_ids"], ids)
            return start + len(evidence)

        async def seal():
            service.enqueue_window(self.main, "shore")
            await service.drain()
            self.assertEqual(len(calls), 1)
            next_seq = submitted(0, 0)
            self.assertEqual(state()["last_settled_seq"], next_seq - 1)
            self.assertEqual(state()["last_extracted_seq"], next_seq - 1)
            self.assertFalse(await service.run_due(self.main, "shore", "window", now=NOW))
            self.assertEqual(len(calls), 1)
            # Refill to high water. A failed JSON response must not consume this batch.
            self.seed(170, next_seq, content)
            self.assertFalse(await service.run_due(self.main, "shore", "window", now=NOW))
            self.assertEqual(len(calls), 2)
            self.assertEqual(state()["last_settled_seq"], next_seq - 1)
            end = submitted(1, next_seq)
            self.assertTrue(await service.run_due(self.main, "shore", "window", now=NOW + timedelta(minutes=6)))
            self.assertEqual(len(calls), 3)
            self.assertEqual(submitted(2, next_seq), end)
            self.assertEqual(state()["last_settled_seq"], end - 1)
            self.assertEqual(state()["last_extracted_seq"], end - 1)

        asyncio.run(grow())
        asyncio.run(seal())

    def test_2560_turn_backlog_only_materializes_one_extraction_prefix(self):
        self.settings.update(summarizer_max_context_tokens=4096)
        self.seed(0, 5120, lambda i: str(i) + "秋" * 100)
        with patch("backend.services.sleep_scheduler.load_user_config", return_value=self.cfg):
            source, _, _, _, seal, _, target = self.rt.sleep_scheduler._prepare(
                self.main, "shore", "window", NOW, None)
        self.assertEqual(target, 4096)
        self.assertTrue(seal)
        self.assertLess(len(source), 50)
        self.assertEqual([row["seq"] for row in source], list(range(len(source))))
        self.assertEqual(source[-1]["role"], "assistant")

    def test_sleep_resolves_nested_thinking_before_reducing_json_headroom(self):
        profile = ConnectionProfile("test", "test", provider_type="anthropic", vendor="anthropic",
                                    capabilities=ModelCapabilities(thinking_control="thinking_budget"),
                                    extra_body={"thinking": {"type": "enabled", "budget_tokens": 4096}})
        params = _consolidation_params(profile)
        self.assertEqual(params.purpose, "sleep")
        self.assertEqual(params.resolved.vendor_body["thinking"], profile.extra_body["thinking"])
        self.assertEqual(params.resolved.reserved_output_tokens, 8192)
        self.assertEqual(params.soft_content_char_limit, 0)

    def test_anthropic_two_ephemeral_breakpoints_and_total_tool_cap(self):
        self.rt.memory_v2.save("rolling_context_state", "coast", dict(
            primary_session_id=self.main, primary_branch_id="shore", recent_summary="之前聊过山路。"))
        self.send("去山顶吗", "好呀")
        self.send("看到了什么", "山脚的云")
        bundle = load_session_bundle(self.rt, self.main)
        bundle["preset"]["squash_system_messages"] = False
        bundle["session"]["author_note"] = "只在当前请求出现"
        bundle["profile"] = ConnectionProfile("test", "test", provider_type="anthropic", vendor="anthropic",
                                              model_id="fixture", base_url="https://example.invalid",
                                              context_window=MILLION)
        marker = {"type": "ephemeral"}
        for n in (0, 6):
            tools = [dict(name=f"tool{i}", input_schema={"type": "object"}, cache_control=marker) for i in range(n)]
            bundle["profile"].extra_body = {"tools": tools, "cache_control": marker}
            _, compiled = self.compile("下一站", bundle=bundle)
            self.assertEqual(compiled.static_prefix_message_count, 2)
            lint = compiled.cache_lint
            for index, key in enumerate(("l1_sha256", "l2_sha256")):
                text = compiled.messages[index]["content"]
                self.assertEqual(lint[key], hashlib.sha256(text.encode()).hexdigest())
            self.assertEqual(lint["stable_history_end_index"], 5)
            raw = asyncio.run(wire_bytes(ANTHROPIC, bundle, compiled))
            data = json.loads(raw)
            self.assertEqual(raw.count(b'"cache_control"'), 2 + min(2, n))
            self.assertEqual(data["system"][-1]["cache_control"], marker)
            self.assertIn("之前聊过山路", data["system"][-1]["text"])
            assistant = data["messages"][-2]
            self.assertEqual(assistant["role"], "assistant")
            self.assertEqual(assistant["content"][-1]["cache_control"], marker)
            self.assertEqual(assistant["content"][-1]["text"], compiled.messages[lint["stable_history_end_index"]]["content"])
            self.assertNotIn("cache_control", str(data["messages"][-1]))
            self.assertIn("只在当前请求出现", str(data["messages"][-1]))


if __name__ == "__main__":
    unittest.main()
