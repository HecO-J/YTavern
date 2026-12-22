"""Offline workbench checks using only generated settings, messages and embeddings."""
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core.character_pack import CharacterPack
from backend.core.config_manager import load_user_config, migrate_and_save_config, update_user_config
from backend.memory.recall_flow import DEFAULT_RECALL_FLOW, apply_recall_flow, validate_recall_flow
from backend.memory.retriever_v2 import LivingMemoryRetriever
from backend.memory.types import EmbeddingProvider
from backend.routes.memory_v2 import router
from backend.storage.db import TavernDB
from backend.storage.repositories import MemoryV2Repository
from backend.storage.repositories.message_repo import MessageRepository
from backend.storage.repositories.sleep_repo import iter_sleep_messages, source_digest


def flow(*rules, edges=None):
    nodes = [{"id": "in", "type": "source"}]
    nodes.extend(dict(id=f"n{i}", type=k, value=v) for i, (k, v) in enumerate(rules, 1))
    nodes.append({"id": "out", "type": "sink"})
    if edges is None:
        edges = [[a["id"], b["id"]] for a, b in zip(nodes, nodes[1:])]
    return {"nodes": nodes, "edges": edges}


class FlowRulesTests(unittest.TestCase):
    def test_legacy_graph_default_does_not_rewrite_config_and_bad_updates_are_atomic(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        previous = migrate_and_save_config(path)
        del previous["memory_settings"]["recall_flow"]
        path.write_text(json.dumps(previous), encoding="utf-8")
        original = path.read_bytes()
        self.assertEqual(migrate_and_save_config(path)["memory_settings"]["recall_flow"], DEFAULT_RECALL_FLOW)
        self.assertEqual(original, path.read_bytes())
        graph = flow(("kind", "seed"), ("limit", 2))
        update_user_config({"memory_settings": {"recall_flow": graph}}, path)
        self.assertEqual(load_user_config(path)["memory_settings"]["recall_flow"], graph)
        prior = path.read_bytes()
        with self.assertRaises(ValueError):
            update_user_config({"memory_settings": {"recall_flow": flow(("score", 101))}}, path)
        self.assertEqual(prior, path.read_bytes())
        update_user_config({"memory_settings": {"recall_flow": DEFAULT_RECALL_FLOW}}, path)
        self.assertEqual(load_user_config(path)["memory_settings"]["recall_flow"], DEFAULT_RECALL_FLOW)

    def test_only_typed_connected_dags_with_fixed_endpoints_are_valid(self):
        cycle = [["in", "out"], ["n1", "n2"], ["n2", "n1"]]
        merge = [["in", "n1"], ["in", "n2"], ["n1", "n2"], ["n2", "out"]]
        rules = (("score", 45), ("limit", 2))
        for invalid in (None, [], {}, {"nodes": [None, None], "edges": [["in", "out"]]},
                        flow(*rules, edges=cycle), flow(*rules, edges=merge),
                        flow(*rules, edges=[["in", "out"]]), flow(edges=[["out", "in"]]),
                        flow(edges=[["in", []]]), flow(("score", 30), edges=[["in", "n1"], ["in", "n1"]]),
                        flow(*([("limit", 1)] * 7)), flow(("score", True)), flow(("score", 1.5)),
                        flow(("category", "unknown")),
                        flow(("limit", 4)), flow(("kind", "any")), flow(("script", "bad"))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_recall_flow(invalid)
        for patch in ({"id": "out"}, {"id": "../bad"}, {"disabled": 1}, {"unknown": {}}):
            invalid = flow(("limit", 1))
            invalid["nodes"][1].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_recall_flow(invalid)

    def test_branches_merge_in_original_order_without_duplicates_or_reintroducing_rejects(self):
        picks = [dict(source_type=k, topic_cluster=t, final_score=v,
                      category="milestone" if v != .45 else "core_fact") for k, t, v in
                 [("live", "a", .7), ("seed", "a", .45), ("seed", "b", .41)]]
        graph = flow(("limit", 2), ("score", 70), ("kind", "live"),
                     edges=[["in", "n1"], ["in", "n2"], ["n2", "n3"], ["n3", "out"], ["n1", "out"]])
        graph["nodes"].reverse()
        kept, trace = apply_recall_flow(graph, picks)
        self.assertEqual(kept, [0, 1])
        self.assertEqual(trace["steps"][-1], {"id": "out", "input": [0, 1], "output": [0, 1]})
        self.assertEqual(trace["items"], picks)
        self.assertEqual(apply_recall_flow(flow(("category", "milestone")), picks)[0], [0, 2])
        self.assertEqual(apply_recall_flow(flow(("kind", "seed"), ("limit", 1)), picks)[0], [1])
        graph["nodes"][-2]["disabled"] = True
        self.assertEqual(apply_recall_flow(graph, picks)[0], [0, 1, 2])
        self.assertEqual(apply_recall_flow(graph, [])[0], [])


class OfflineFixture(EmbeddingProvider):
    model_name = "synthetic"
    dimension = 512

    def is_ready(self):
        return True

    def embed(self, texts):
        return [[1.0] + [0.0] * 511 for _ in texts]


class RetrievalFlowTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pack = CharacterPack("a", root / "pack", "user", user_data_dir=root)
        self.db = TavernDB(root / "test.db")
        self.repo = MemoryV2Repository(self.db)
        self.engine = LivingMemoryRetriever(self.repo, OfflineFixture())
        self.addCleanup(self.engine.close)
        self.now = datetime(2030, 1, 2, tzinfo=timezone.utc)

    def save(self, rid, text, **values):
        fields = dict(id=rid, text_full=text, embed_text=text, category="milestone", topic_cluster=rid,
                      source_date=self.now.date().isoformat(), durability="milestone_event", importance=5)
        return self.repo.save("memory_items", "a", {**fields, **values})

    def ask(self, graph, text="望远镜", **kwargs):
        return self.engine.retrieve(self.pack, [{"role": "user", "raw_content": text}], now=self.now,
                                    current_turn=7, track_request=True, settings={"recall_flow": graph}, **kwargs)

    def start(self):
        self.engine.activate(self.pack)
        self.assertTrue(self.engine.wait_ready(15))

    def test_preview_does_not_build_missing_vectors_or_suppress_later_indexing(self):
        self.save("one", "望远镜看星图")
        self.ask(flow(), prepare_vectors=False)
        self.assertTrue(self.engine.wait_ready(15))
        self.assertIsNone(self.repo.get("memory_vectors", "a", "one"))
        self.start()
        self.assertIsNotNone(self.repo.get("memory_vectors", "a", "one"))

    def test_receipt_and_cooldowns_follow_only_final_picks(self):
        self.save("one", "望远镜看星图")
        self.save("two", "望远镜的支架")
        self.save("dormant", "望远镜的碎片", is_archived_dormant=1)
        self.start()
        direct = self.ask(flow())
        self.assertEqual(len(direct.memories), 2)
        self.assertEqual(len(self.ask(flow(("category", "milestone"))).memories), 2)
        self.assertFalse(self.ask(flow(("category", "inside_joke"))).memories)
        self.assertEqual(direct.retry_selection, self.ask(DEFAULT_RECALL_FLOW).retry_selection)
        filtered = self.ask(flow(("kind", "seed")))
        self.assertEqual(filtered.memories, [])
        self.assertEqual(filtered.retry_selection["items"], {})
        self.assertNotIn("dormant", [item["id"] for item in filtered.diagnostics["flow"]["items"]])
        graph = flow(("limit", 1))
        first = self.ask(graph, retry_selection=filtered.retry_selection)
        self.assertEqual(first.memories, direct.memories[:1])
        self.assertEqual(first.retry_selection["items"].keys(), {first.memories[0]["id"]})
        self.assertEqual(first.diagnostics["flow"]["steps"][1]["output"], [0])
        self.assertIn("flow_filtered", [entry["reason"] for entry in first.diagnostics["blocked"]])
        retry = self.ask(graph, retry_selection=first.retry_selection, read_only=False)
        self.assertEqual(retry.memories, first.memories)
        for i, pick in enumerate(direct.memories):
            self.assertEqual(self.repo.get("memory_items", "a", pick["id"])["recall_count"], int(i == 0))

    def test_historical_pair_is_kept_or_dropped_together(self):
        self.save("new", "夜读会已经改到每周二。", topic_cluster="夜读会")
        self.save("old", "夜读会固定在每周五。", topic_cluster="夜读会", superseded_by="new")
        self.start()
        q = "夜读会改期前后分别是周几？"
        allowed = self.ask(flow(("limit", 1)), q)
        self.assertEqual(allowed.memories[0]["previous"]["id"], "old")
        self.assertEqual(allowed.retry_selection["items"].keys(), {"new", "old"})
        blocked = self.ask(flow(("kind", "seed")), q, read_only=False)
        self.assertEqual(blocked.retry_selection["items"], {})
        for rid in ("new", "old"):
            self.assertEqual(self.repo.get("memory_items", "a", rid)["recall_count"], 0)

    def test_live_hint_does_not_bypass_a_seed_only_graph(self):
        self.db.create_session("s", "b", character_id="a")
        text = "我把保温桶借给了室友，隔天他给了我六个饭团。"
        mid, _, _ = MessageRepository(self.db).create_turn_messages("s", "b", text, [], "offline")
        with self.db.connect() as conn:
            user = next(iter_sleep_messages(conn, "s", "b", -1))
        refs = [dict(message_id=mid, origin_digest=source_digest("a", "s", "b", user))]
        self.save("fact", text, subject_scope="user", evidence_refs_json=json.dumps(refs))
        q = "保温桶能装多少升？"
        self.assertIn("known_subject", self.ask(flow(), q).diagnostics)
        result = self.ask(flow(("kind", "seed")), q)
        self.assertNotIn("known_subject", result.diagnostics)
        self.assertNotIn("known_context", result.diagnostics)
        self.assertFalse(result.retry_selection["basis"])


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pack = CharacterPack("a", root / "pack", "user", user_data_dir=root)
        self.db = TavernDB(root / "test.db")
        self.conversation = "s"
        self.db.create_session(self.conversation, "b", character_id="a")
        self.messages = MessageRepository(self.db)
        self.repo = MemoryV2Repository(self.db)
        app = FastAPI()
        app.include_router(router)
        app.state.rt = SimpleNamespace(db=self.db, active_pack=pack)
        self.device = None

        @app.middleware("http")
        async def remote(request, next_handler):
            if self.device:
                request.scope["tavern_remote_device"] = self.device
            return await next_handler(request)
        self.client = self.enterContext(TestClient(app))
        self.url = "/memory/v2/items/note/history"
        self.scope = {"session_id": self.conversation, "branch_id": "b"}

    def turn(self, text, session="s", branch="b", character="a"):
        uid, aid, swipe = self.messages.create_turn_messages(session, branch, text, [], "offline")
        self.messages.update_swipe_result(swipe, thought_text="hidden", raw_content="not displayed", display_text="好。")
        with self.db.connect() as conn:
            return [{"message_id": row["id"], "origin_digest": source_digest(character, session, branch, row)}
                    for row in iter_sleep_messages(conn, session, branch, -1) if row["id"] in (uid, aid)]

    def note(self, refs):
        self.repo.save("memory_items", "a", dict(id="note", text_full="拍照偏好", topic_cluster="拍照",
                                                category="background_fact", durability="durable_trait",
                                                evidence_refs_json=json.dumps(refs)))

    def evidence(self, scope=None):
        result = self.client.get(self.url, params=scope or self.scope)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn("no-store", result.headers["cache-control"])
        return result.json()["evidence"]

    def test_workbench_can_bound_library_results_without_truncating_the_existing_editor(self):
        self.note([])
        self.repo.save("memory_items", "a", dict(id="other", text_full="望远镜", topic_cluster="看星星",
                                                category="background_fact", durability="durable_trait"))
        endpoint = "/memory/v2/items"
        rows = self.client.get(endpoint).json()["items"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.client.get(endpoint, params={"limit": 1}).json()["items"], rows[:1])
        self.assertEqual(self.client.get(endpoint, params={"limit": 1, "q": "望远镜"}).json()["items"][0]["id"], "other")
        self.assertEqual(self.client.get(endpoint, params={"limit": -1}).status_code, 422)

    def test_only_last_three_verified_visible_excerpts_leave_storage(self):
        refs = self.turn("第一轮") + self.turn("长" * 220)
        self.note(refs + refs)
        self.assertNotIn("evidence", self.client.get(self.url).json())
        self.assertNotIn("evidence", self.client.get(self.url, params={"session_id": self.conversation}).json())
        quotes = self.evidence()
        self.assertEqual([q["text"] for q in quotes], ["好。", "长" * 179 + "…", "好。"])
        self.assertEqual([q["role"] for q in quotes], ["assistant", "user", "assistant"])
        self.assertTrue(all(set(q) == {"role", "text", "date"} for q in quotes))
        self.device = SimpleNamespace(permission="chat_only")
        self.assertEqual(self.evidence(), [])
        self.device = SimpleNamespace(permission="full_control")
        self.assertEqual(self.evidence(), quotes)

    def test_stale_hidden_deleted_inferred_and_legacy_sources_are_not_quoted(self):
        a, b = self.turn("原文")
        self.note([{"message_id": a["message_id"]}, dict(b, inferred=True)])
        self.assertFalse(self.evidence())
        self.note([a, b])
        self.messages.patch_message(b["message_id"], is_hidden=True)
        self.assertEqual([r["text"] for r in self.evidence()], ["原文"])
        self.messages.patch_message(a["message_id"], raw_content="已修改")
        self.assertFalse(self.evidence())
        self.messages.delete_message(b["message_id"])
        self.assertFalse(self.evidence())

    def test_no_other_session_branch_or_character_can_supply_evidence(self):
        refs = self.turn("本次原话")
        self.db.create_session("other", "other-branch", character_id="a")
        self.db.create_session("foreign", "private", character_id="someone")
        other = self.turn("其他会话", "other", "other-branch")
        foreign = self.turn("其他角色", "foreign", "private", "someone")
        self.note([refs[0], other[0], foreign[0]])
        self.assertEqual([r["text"] for r in self.evidence()], ["本次原话"])
        for sid, bid in [("s", "private"), ("other", "other-branch"), ("foreign", "private")]:
            self.assertEqual(self.evidence(dict(session_id=sid, branch_id=bid)), [])
        self.repo.switch_primary("a", "other")
        self.assertFalse(self.evidence())

    def test_inactive_branch_and_manual_fact_replacement_drop_the_old_quote(self):
        self.note(self.turn("本次原话"))
        with self.db.connect() as conn:
            conn.execute("INSERT INTO branches(id,session_id,name,created_at) VALUES('fork','s','fork','2030-01-01')")
            conn.execute("UPDATE sessions SET active_branch_id='fork' WHERE id='s'")
        self.assertFalse(self.evidence())
        self.assertFalse(self.evidence(dict(session_id=self.conversation, branch_id="fork")))
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET active_branch_id='b' WHERE id='s'")
        self.assertTrue(self.evidence())
        self.repo.save("memory_items", "a", {"id": "note", "text_full": "手动纠正"}, edit_existing=True)
        self.assertFalse(self.evidence())


if __name__ == "__main__":
    unittest.main()
