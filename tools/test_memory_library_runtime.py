"""Exercise manual corrections against real cache, delivery and offline consolidation paths."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from backend.memory.retriever_v2 import LivingMemoryRetriever
from backend.memory.seed_memory import read_seed_items
from backend.memory.sleep_consolidator import SleepConsolidator
from backend.memory.types import EmbeddingProvider
from backend.prompt.living_memory import PromptSnapshots
from backend.storage.db import TavernDB
from backend.storage.repositories.memory_v2_repo import MemoryV2Repository
from backend.storage.repositories.library_schema import bump_library, seed_hash
from backend.storage.repositories.promise_delivery import due_promise, record_delivery
from tools.living_memory_chat_cases import LIVE_TEXT, NOW, LivingMemoryChatFixture


def control(db, char, kind, rid, **fields):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""INSERT OR IGNORE INTO memory_control(character_id,kind,record_id,updated_at)
                  VALUES(?,?,?,?)""", (char, kind, rid, NOW.isoformat()))
        c.execute("UPDATE memory_control SET " + ",".join(k+"=?" for k in fields) +
                  " WHERE character_id=? AND kind=? AND record_id=?", (*fields.values(), char, kind, rid))
        # Simulate a commit in another app instance, before any in-process invalidation.
        bump_library(c, char)


class LocalVectors(EmbeddingProvider):
    model_name = "local-library-fixture"

    def is_ready(self):
        return True

    def embed(self, texts):
        vectors = np.zeros((len(texts),512), dtype=np.float32)
        for i,text in enumerate(texts):
            vectors[i,:2] = (.4, np.sqrt(.84)) if "指南针" in text else (1., 0.)
        return vectors.tolist()


class ManagedRetrievalTests(LivingMemoryChatFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.rt.memory_v2
        self.pack = self.rt.active_pack

    def engine(self):
        engine = LivingMemoryRetriever(self.repo, EmbeddingProvider())
        self.addCleanup(engine.close)
        return engine

    def query(self, engine, text="望远镜", read_only=True):
        return engine.retrieve(self.pack, [dict(role="user", raw_content=text)], now=NOW, current_turn=10,
                               read_only=read_only)

    def test_stop_and_detach_do_not_promote_a_predecessor(self):
        self.add_live(id="recent", text_full="望远镜放在书桌上", embed_text="望远镜")
        engine = self.engine()
        self.assertTrue(self.query(engine).memories)
        control(self.repo.db, self.pack.id, "live", "recent", disabled=1)
        self.assertFalse(self.query(engine).memories)
        control(self.repo.db, self.pack.id, "live", "recent", historical=1, disabled=0)
        self.assertFalse(self.query(engine).memories)
        self.assertTrue(self.query(engine, "以前望远镜放在哪里").memories[0]["historical"])
        control(self.repo.db, self.pack.id, "live", "recent", historical=2)
        self.assertFalse(self.query(engine, "以前望远镜放在哪里").memories)

    def test_seed_override_never_enters_the_shared_seed_cache(self):
        seed, = json.loads(self.seed_file.read_text(encoding="utf-8"))
        rid = seed["id"]
        seed.update(text_full="望远镜", embed_text="望远镜")
        self.seed_file.write_text(json.dumps([seed]), encoding="utf-8")
        original = read_seed_items(self.pack)[0]
        control(self.repo.db, self.pack.id, "seed", rid, original_hash=seed_hash(original), override_text="指南针")
        for private_first in (True, False):
            engine = LivingMemoryRetriever(self.repo, LocalVectors())
            self.addCleanup(engine.close)
            for seed_only in (not private_first, private_first):
                with engine.corpora.open(self.pack, True, seed_only=seed_only) as (index, _):
                    self.assertEqual([r["text_full"] for r in index.rows], ["望远镜" if seed_only else "指南针"])
                self.assertTrue(engine.wait_ready(8))
                with engine.corpora.open(self.pack, True, seed_only=seed_only) as (index, _):
                    self.assertAlmostEqual(float(index.matrix[0][0]), 1.0 if seed_only else .4, places=5)
            self.assertEqual(read_seed_items(self.pack)[0]["text_full"], "望远镜")
            with np.load(self.pack.user_data_dir/"tmp"/"seed_vec_cache"/"coast.npz", allow_pickle=False) as cache:
                self.assertAlmostEqual(float(cache["vectors"][0][0]), 1.0)
            engine.close()
        engine = self.engine()
        self.assertEqual(self.query(engine, "指南针", read_only=False).memories[0]["text_full"], "指南针")
        stats, = self.repo.list_rows("memory_items", self.pack.id)
        self.assertNotIn("指南针", str(stats))
        control(self.repo.db, self.pack.id, "seed", rid, disabled=1)
        for seed_only in (True, False):
            with engine.corpora.open(self.pack, True, seed_only=seed_only) as (index, _):
                self.assertEqual(index.rows, [])
        control(self.repo.db, self.pack.id, "seed", rid, disabled=0, original_hash="earlier revision")
        with engine.corpora.open(self.pack, True) as (index, _):
            self.assertEqual([r["text_full"] for r in index.rows], ["望远镜"])


class ManagedInspectTests(LivingMemoryChatFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(self.rt.memory.retriever_v2.embedder, "is_ready", return_value=False))
        self.add_live()

    def test_chat_only_workbench_returns_only_aggregate_estimates(self):
        async def remote(scope, receive, send):
            await self.client.app(dict(scope, tavern_remote_listener=True, tavern_remote_device=device),
                                  receive, send)
        query = "还记得灯塔日出吗？"
        local = self.inspect(query, context_draft={})
        self.assertIn(LIVE_TEXT, str(local["messages"]))
        device = SimpleNamespace(permission="chat_only")
        with TestClient(remote) as client:
            body = dict(session_id=self.main, draft_text=query)
            self.assertEqual(client.post("/api/chat/inspect",json=body).status_code,403)
            response = client.post("/api/chat/inspect",json=dict(body, context_draft={}))
            self.assertEqual(response.status_code,200,response.text)
            self.assertIn("no-store",response.headers["Cache-Control"])
            result = response.json()
            self.assertEqual(set(result), {"workbench","context_budget","token_breakdown","static_prefix_tokens",
                                           "total_estimated_tokens"})
            self.assertTrue(result["workbench"]["redacted"])
            self.assertEqual(result["workbench"]["selected_count"],len(local["retrieval"]["selected"]))
            self.assertEqual(result["token_breakdown"],local["token_breakdown"])
            for value in (query, LIVE_TEXT, "lighthouse", "灯塔"):
                self.assertNotIn(value, response.text)
            device.permission = "full_control"
            self.assertIn(LIVE_TEXT, client.post("/api/chat/inspect",json=dict(body, context_draft={})).text)

    def test_revision_change_invalidates_pending_preview(self):
        from backend.services.prompt_service import compile_session_prompt
        def compile_then_edit(*args, **kwargs):
            result = compile_session_prompt(*args, **kwargs)
            control(self.db, "coast", "live", "lighthouse", disabled=1)
            return result
        with patch("backend.routes.chat.compile_session_prompt",side_effect=compile_then_edit):
            response = self.client.post("/api/chat/inspect",json=dict(session_id=self.main, context_draft={},
                                                                      draft_text="还记得灯塔日出吗？"))
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(LIVE_TEXT, response.text)


def fact(topic, detail="", **extra):
    text = (detail or "谈起"+topic)+"。这是对方亲口告诉我的细节，等我们下次谈起这件事，可以接着听后来发生了什么。"
    return dict(dict(subject_scope="user", category="background_fact", durability="durable_trait",
                     text_full=text, embed_text=topic, cue_tags=[topic], topic_cluster=topic, importance=3,
                     confidence="confirmed"), **extra)


class ManagedConsolidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TavernDB(Path(self.enterContext(tempfile.TemporaryDirectory())) / "sleep.db")
        self.repo = MemoryV2Repository(self.db)
        self.db.create_session("s", "b", character_id="actor")
        self.now = NOW
        self.engine = SleepConsolidator(self.repo, now=lambda: self.now)
        self.reply = dict(recent_summary="我记得这次谈话", emotional_afterglow=dict(
            text="", sentiment="neutral", ttl_days=2), memories=[], promises_upsert=[], promises_resolve_ids=[])
        self.calls = []

    def add(self, seq, text):
        rid = f"msg{seq}"
        stamp = self.now.isoformat()
        with self.db.connect() as c:
            c.execute("""INSERT INTO messages(id,session_id,branch_id,seq,role,created_at,updated_at)
                         VALUES(?,'s','b',?,'user',?,?)""", (rid, seq, stamp, stamp))
            c.execute("""INSERT INTO swipes(id,message_id,swipe_index,display_text,created_at)
                         VALUES(?,?,0,?,?)""", ("sw"+rid, rid, text, stamp))
        return dict(id=rid,seq=seq)

    async def complete(self, stage, instruction, payload):
        self.calls.append((stage, payload))
        return self.reply if stage=="extract" else {"slots":[]}

    async def run_sleep(self, messages, callback=None):
        return await self.engine.consolidate("s", "b", messages, seal=True, complete_json=callback or self.complete)

    def state(self):
        return self.repo.get("rolling_context_state", "actor", "actor") or {}

    def rows(self, table):
        return self.repo.list_rows(table, "actor")

    def test_hot_snapshot_rechecks_manual_version_and_delivery(self):
        self.repo.save("rolling_context_state", "actor", dict(recent_summary="旧小结", emotional_afterglow="余韵",
                       afterglow_expires_at=(self.now+timedelta(hours=1)).isoformat(),afterglow_sentiment="negative"))
        self.repo.save("core_profile_slots", "actor", dict(id="slot1", slot_type="taboo", content="旧禁忌"))
        self.repo.save("open_promises", "actor", dict(id="p1", promise_type="care_followup", content="旧提醒",
                       trigger_at=self.now.isoformat()))
        cache = PromptSnapshots()
        session = dict(id="s", character_id="actor", is_primary_companion=1, active_branch_id="b")
        def read():
            return cache.for_turn(self.repo, session, "b", self.now, None)[0]
        first = read()
        self.assertTrue(first.core_slots)
        for text in ("旧提醒", "旧小结", "余韵"):
            self.assertIn(text, first.bridge_text)
        with self.db.connect() as c:
            pending = due_promise(c, "actor", "s", "b", self.now)
        for kind, rid in (("slot", "slot1"), ("promise", "p1"), ("summary", "recent_summary"),
                          ("glow", "emotional_afterglow")):
            control(self.db, "actor", kind, rid, disabled=1)
        for _ in range(2):
            self.assertEqual(read().core_slots, [])
            self.assertEqual(read().bridge_text, "")
            cache.refresh_profile(self.repo, "actor")
        with self.db.connect() as c:
            self.assertIsNone(due_promise(c, "actor", "s", "b", self.now))
        control(self.db, "actor", "promise", "p1", disabled=0)
        with self.db.connect() as c:
            self.assertFalse(record_delivery(c, pending, "actor", "s", "b", self.now, 2))
            current = due_promise(c, "actor", "s", "b", self.now)
            self.assertTrue(record_delivery(c, current, "actor", "s", "b", self.now, 2))

    async def test_manual_change_during_extraction_rejects_stale_result(self):
        async def edit_in_flight(*args):
            with self.db.connect() as c:
                bump_library(c, "actor")
            return await self.complete(*args)
        msg = self.add(1, "一起散步")
        self.reply["memories"] = [fact("散步")]
        self.assertFalse(await self.run_sleep([msg], callback=edit_in_flight))
        self.assertEqual([stage for stage, _ in self.calls], ["extract"])
        self.assertEqual(self.state(), {})
        self.assertTrue(await self.run_sleep([msg]))

    async def test_coexist_ruling_and_dependent_duplicates_cannot_bypass_a_lock(self):
        saved = fact("挥杆", "我昨天第一次练习挥杆")
        saved.pop("cue_tags")
        self.repo.save("memory_items", "actor", dict(saved, id="protected", user_locked=1))
        self.reply["memories"] = [fact("挥杆", "对方上个月才开始练习挥杆"),
                                  fact("挥杆", "对方去年冬天才开始练习挥杆")]
        async def adjudicate(stage, instructions, payload):
            if stage=="adjudicate":
                first = payload["collisions"][0]["new"]["id"]
                return {"decisions":[dict(index=0,action="coexist"),
                                     dict(index=1,action="duplicate_merge",old_id=first)]}
            return await self.complete(stage,instructions,payload)
        self.assertTrue(await self.run_sleep([self.add(1, "我开始练习挥杆")], callback=adjudicate))
        self.assertEqual([row["id"] for row in self.rows("memory_items")], ["protected"])
        self.assertEqual([row["record_id"] for row in self.suggestions()], ["protected"])

    async def test_proposals_follow_a_real_change_but_never_a_disabled_or_detached_record(self):
        from backend.memory.memory_guard import GuardedClaims
        for rid in ["latest", "earlier"]:
            self.repo.save("memory_items", "actor", dict(id=rid, category="core_fact", durability="durable_trait",
                           text_full="最新地点" if rid=="latest" else "旧地址", embed_text="地址",
                           superseded_by="latest" if rid=="earlier" else None))
        control(self.db, "actor", "live", "earlier", historical=1)
        with self.db.connect() as c:
            guards = GuardedClaims(c,"actor")
            guards.suggest("live", "earlier", fact("地址","对方又搬家了"))
            guards.commit(c, "actor", self.now.isoformat(), "s", "b")
        self.assertEqual([row["record_id"] for row in self.suggestions()], ["latest"])
        control(self.db, "actor", "live", "latest", disabled=1)
        with self.db.connect() as c:
            c.execute("DELETE FROM memory_suggestions")
            guards.commit(c, "actor", self.now.isoformat(), "s", "b")
            c.execute("DELETE FROM memory_items WHERE id='latest'")
            guards.commit(c, "actor", self.now.isoformat(), "s", "b")
        self.assertEqual(self.suggestions(), [])

    async def test_protected_profile_proposal_needs_grounded_new_evidence(self):
        self.repo.save("core_profile_slots", "actor", dict(id="protected", slot_type="hard_fact",
                       content="我吃辣", user_locked=1))
        self.reply["memories"] = [fact("口味","对方最近说不吃辣")]
        async def reflect(stage, instruction, payload):
            if stage == "reflect":
                return {"slots":[dict(slot_type="hard_fact",content="我不吃辣",id="protected",
                                      memory_ids=[payload["memories"][0]["id"]],explicit_quote="我不吃辣")]}
            return await self.complete(stage,instruction,payload)
        self.assertTrue(await self.run_sleep([self.add(1, "我不吃辣")],callback=reflect))
        self.assertEqual([r["content"] for r in self.rows("core_profile_slots")],["我吃辣"])
        self.assertEqual([(r["kind"],r["record_id"],r["content"]) for r in self.suggestions()],
                         [("slot","protected","我不吃辣")])

    async def test_disabled_progress_holds_extraction_until_confirmed(self):
        msg = self.add(1, "今晚喝茶吧")
        control(self.db, "actor", "summary", "extracted_summary", disabled=1)
        self.assertFalse(await self.run_sleep([msg]))
        self.assertEqual(self.calls, [])
        control(self.db, "actor", "summary", "extracted_summary", disabled=0)
        self.repo.save("rolling_context_state", "actor", dict(recent_summary="旧小结", emotional_afterglow="之前"))
        control(self.db, "actor", "summary", "recent_summary", disabled=1)
        control(self.db, "actor", "glow", "emotional_afterglow", disabled=1)
        self.assertTrue(await self.run_sleep([msg]))
        self.assertEqual(self.state()["recent_summary"], "旧小结")
        self.assertEqual(self.state()["emotional_afterglow"], "之前")

    async def test_same_message_can_still_contribute_an_independent_fact(self):
        from backend.memory.memory_guard import remember_guard
        from backend.storage.repositories.sleep_repo import source_digest, iter_sleep_messages
        msg = self.add(1, "室友爱咖啡，我爱茶。")
        wrong = fact("咖啡", "用户经常喝咖啡", topic_cluster="饮食偏好")
        self.repo.save("memory_items", "actor", dict(id="corrected", category="core_fact", durability="durable_trait",
                       text_full="喝咖啡的是室友", embed_text="室友", user_locked=1))
        with self.db.connect() as c:
            source = next(iter_sleep_messages(c, "s", "b", -1))
            refs = [dict(message_id=source["id"], origin_digest=source_digest("actor","s","b",source))]
            remember_guard(c, "actor", "live", dict(wrong, id="corrected", evidence_refs_json=json.dumps(refs)))
            self.assertNotIn("喝咖啡", str([tuple(g) for g in c.execute("SELECT * FROM memory_guards")]))
        self.reply["memories"] = [wrong, fact("喝茶", "用户很喜欢茶", topic_cluster="饮食偏好")]
        self.assertTrue(await self.run_sleep([msg]))
        self.assertEqual({row["text_full"] for row in self.rows("memory_items")},
                         {"喝咖啡的是室友", self.reply["memories"][1]["text_full"]})
        self.assertEqual(self.suggestions(), [])
        self.reply["memories"] = [fact("咖啡", "今天用户又开始喝咖啡了")]
        self.assertTrue(await self.run_sleep([self.add(2, "我现在也喝咖啡了。")]))
        pending, = self.suggestions()
        self.assertEqual((pending["kind"],pending["record_id"]), ("live","corrected"))
        with self.db.connect() as c:
            remember_guard(c, "actor", "live", dict(json.loads(pending["payload_json"]), id="corrected"))
            c.execute("DELETE FROM memory_suggestions")
            c.execute("UPDATE rolling_context_state SET last_extracted_seq=1,last_settled_seq=1")
        self.assertTrue(await self.run_sleep([dict(id="msg2",seq=2)]))
        self.assertEqual(self.suggestions(), [])

    def suggestions(self):
        with self.db.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM memory_suggestions")]
