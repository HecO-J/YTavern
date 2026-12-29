"""Offline long-context acceptance with synthetic text and in-memory SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from backend.attachments import registry
from backend.memory.manager import MemoryManager
from backend.prompt import token_cost
from backend.prompt.context_budget import estimate_input
from backend.prompt.preset_manager import estimate_tokens_offline
from backend.storage.db import SCHEMA_SQL
from backend.storage.history import upgrade_history_columns


class TokenCostTests(unittest.TestCase):
    def test_mixed_text_and_word_descriptors_match_actual_clipped_prompt_blocks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(registry, "UPLOADS_DIR", root))
        xml = "<document><body><p><r><t>" + "汉a😺" * 6000 + "</t></r></p></body></document>"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as doc:
            doc.writestr("word/document.xml", xml.encode())
        items = []
        for name, data in (("notes.docx", archive.getvalue()), ("notes.txt", ("中" * 17_000).encode())):
            (root / name).write_bytes(data)
            parser, parsed = registry.get_attachment_registry().parse_upload(name, data)
            items.append(parser.to_descriptor("document", name, name, parsed, len(data)))
        for body in ("", "读一读😺"):
            row = dict(raw_content=body, attachments=items)
            expanded, = registry.hydrate_message_attachments([row])
            with patch.object(Path, "read_bytes", side_effect=AssertionError("descriptor is sufficient")):
                self.assertEqual(token_cost.estimate_row_cost(row),
                                 estimate_input([dict(content=expanded["raw_content"])]) - 3)
                self.assertLess(token_cost.estimate_row_cost(row, preview_only=True), 1000)

    def test_row_edits_and_swipe_replacements_cannot_reuse_stale_costs(self):
        cache = token_cost.TokenCostCache()
        row = dict(id="m", swipe_id="s", raw_content="甲" * 12, display_text="展示")
        for text in ("甲" * 12, "x" * 12, "😺" * 12):
            row["raw_content"] = text
            self.assertEqual(token_cost.estimate_row_cost(row, cache=cache),
                             estimate_input([dict(content=text)]) - 3)
        self.assertEqual(len(cache), 3)
        row.update(id="fork", swipe_id="another", raw_content="甲" * 12)
        token_cost.estimate_row_cost(row, cache=cache)
        self.assertEqual(len(cache), 3)
        row.update(raw_content="", attachments_json="not json")
        self.assertEqual(token_cost.estimate_row_cost(row), 5 + estimate_tokens_offline("展示"))

    def test_attachment_cost_tracks_edited_preview_and_recent_images(self):
        cache = token_cost.TokenCostCache()
        doc = dict(kind="text", name="note.txt", preview_text="原文")
        image = dict(kind="image", name="photo.png")
        row = dict(raw_content="看这个", attachments_json=json.dumps([doc, image]))
        initial = token_cost.estimate_row_cost(row, cache=cache)
        self.assertEqual(token_cost.estimate_row_cost(row, image_tokens=64, cache=cache), initial - 960)
        self.assertEqual(len(cache), 1)
        doc["preview_text"] = "改动" * 100
        row["attachments_json"] = json.dumps([doc, image])
        edited = token_cost.estimate_row_cost(row, cache=cache)
        self.assertGreater(edited, initial + 150)
        self.assertEqual(len(cache), 2)
        self.assertEqual(edited, token_cost.estimate_row_cost(dict(raw_content="看这个", attachments=[doc, image])))
        self.assertLess(token_cost.estimate_row_cost(row, preview_only=True), edited - 900)
        self.assertEqual(token_cost.estimate_row_cost(dict(raw_content="看这个", image_blocks=[{}])),
                         1024 + token_cost.estimate_row_cost(dict(raw_content="看这个")))

    def test_margins_preserve_old_windows_and_widen_for_drift(self):
        margin = token_cost.adaptive_safety_margin
        for window, expected in ((512, 64), (8192, 409), (32768, 1638), (131072, 2048)):
            self.assertEqual(margin(window), expected)
            self.assertEqual(margin(window, calibration_samples=20, ema_ratio=1.7), expected)
        self.assertEqual(margin(1_048_576, calibration_samples=4), 31457)
        stable = margin(1_048_576, calibration_samples=5)
        self.assertEqual(stable, 20971)
        for ratio in (0.7, 1.3):
            self.assertGreater(margin(1_048_576, calibration_samples=10, ema_ratio=ratio), stable)
        self.assertEqual(margin(10_000_000), 32768)

    def test_digest_hits_refresh_recency_and_calibration_reuses_raw_stats(self):
        cache = token_cost.TokenCostCache(max_entries=2)
        original = "这是同一段文本😺"
        stats = token_cost.text_token_stats(original, cache=cache)
        evicted = token_cost.text_token_stats("第二条", cache=cache)
        copy = original.encode().decode()
        self.assertIsNot(copy, original)
        self.assertEqual(token_cost.estimate_text_tokens(copy, ema_ratio=1.5, cache=cache),
                         estimate_tokens_offline(copy, 1.5))
        token_cost.text_token_stats("第三条", cache=cache)
        self.assertIs(token_cost.text_token_stats(copy, cache=cache), stats)
        self.assertIsNot(token_cost.text_token_stats("第二条", cache=cache), evicted)
        self.assertEqual(len(cache), 2)

    def test_global_cache_can_be_cleared(self):
        self.addCleanup(token_cost.clear_token_cost_cache)
        token_cost.clear_token_cost_cache()
        token_cost.estimate_text_tokens("还原数据库")
        self.assertEqual(len(token_cost.DEFAULT_TOKEN_COST_CACHE), 1)
        token_cost.clear_token_cost_cache()
        self.assertEqual(len(token_cost.DEFAULT_TOKEN_COST_CACHE), 0)

    def test_concurrent_estimates_stay_bounded(self):
        cache = token_cost.TokenCostCache(max_entries=8)
        texts = [f"{i % 16}段落😺" * (i % 16 + 1) for i in range(512)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            estimates = list(pool.map(lambda text: token_cost.estimate_text_tokens(text, cache=cache), texts))
        self.assertEqual(estimates, list(map(estimate_tokens_offline, texts)))
        self.assertEqual(len(cache), 8)

    def test_large_text_cold_and_repeated_estimates(self):
        cache = token_cost.TokenCostCache()
        for size in (100_000, 500_000, 1_000_000):
            with self.subTest(size=size):
                text = "汉字と한글 A_1😺" * (size // 10)
                self.assertEqual(len(text), size)
                start = perf_counter()
                cold = token_cost.text_token_stats(text, cache=cache)
                for _ in range(8):
                    self.assertIs(token_cost.text_token_stats(text, cache=cache), cold)
                self.assertLess(perf_counter() - start, 3.0)
                self.assertEqual(cold[:4], (size // 2, size * 3 // 10, size // 5, size // 10))

    def test_text_estimate_preserves_legacy_rounding_and_counts_astral_separately(self):
        mixed = "中あ한a_B9 ,😺"
        stats = token_cost.text_token_stats(mixed)
        self.assertEqual(stats[:4], (3, 4, 3, 1))
        self.assertAlmostEqual(stats[4], 5.53)
        for text in ("", "a", " ", "." * 10, mixed, "𠀀😺\n", "a" * 25, "\ud800"):
            for ratio in (0.0, 0.6, 1.0, 1.25, 2.0):
                with self.subTest(text=text, ratio=ratio):
                    self.assertEqual(token_cost.estimate_text_tokens(text, ema_ratio=ratio),
                                     estimate_tokens_offline(text, ratio))


class HistoryPaginationTests(unittest.TestCase):
    def setUp(self):
        self.conn = conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        upgrade_history_columns(conn)
        self.memory = MemoryManager(SimpleNamespace(connect=lambda: conn))
        self.addCleanup(self.memory.retriever_v2.close)
        with conn:
            conn.execute("""INSERT INTO sessions(id,title,active_branch_id,last_interaction_at,created_at,updated_at)
                          VALUES('chat','test','main','now','now','now')""")
            conn.execute("""INSERT INTO branches(id,session_id,parent_branch_id,name,created_at)
                          VALUES('main','chat',NULL,'main','now'),('fork','chat','main','fork','now')""")
            self.add_rows("main", 2400)
            self.add_rows("fork", 50)

    def add_rows(self, branch, size):
        # Hide some old rows but keep the newest 40 in predictable user/reply pairs.
        messages, swipes = [], []
        for seq in range(size):
            mid = f"{branch}-{seq:05d}"
            old = seq < size - 40
            role = "assistant" if seq % 2 else "user"
            source = "chat"
            if old and seq % 11 == 0:
                role = "assistant"
                source = ("proactive", "sing_outro", "screen_watch")[seq % 3]
            messages.append((mid, branch, seq, role, source, int(old and seq % 17 == 0)))
            attachments = "[]"
            if old and seq % 13 == 0:
                attachments = json.dumps([dict(kind="text", name="稿.txt", preview_text="摘录"),
                                          dict(kind="image", name="photo.png")])
            for version in (0, 1):
                text = f"{branch} 第{seq}条 😺 v{version}"
                status = "regenerating" if version and old and seq % 7 == 0 else ""
                swipes.append((f"{mid}-{version}", mid, version, text, text, attachments, status))
        self.conn.executemany("""INSERT INTO messages(id,session_id,branch_id,seq,role,source,
            active_swipe_index,is_hidden,created_at,updated_at) VALUES(?,'chat',?,?,?,?,1,?,'now','now')""", messages)
        self.conn.executemany("""INSERT INTO swipes(id,message_id,swipe_index,raw_content,display_text,
            attachments_json,reply_status,created_at) VALUES(?,?,?,?,?,?,?,'now')""", swipes)

    @contextmanager
    def trace(self):
        queries, bodies = [], []

        def read(cursor, values):
            row = sqlite3.Row(cursor, values)
            if "swipe_id" in row.keys():
                bodies.append(row["id"])
            return row

        self.conn.row_factory = read
        self.conn.set_trace_callback(queries.append)
        try:
            yield queries, bodies
        finally:
            self.conn.set_trace_callback(None)
            self.conn.row_factory = sqlite3.Row

    def test_full_history_and_cutoff_preserve_swipes_counts_and_branch_scope(self):
        for session, branch, cutoff in (("chat", "main", None), ("chat", "main", 1311),
                                        ("chat", "fork", None), ("wrong", "main", None), ("chat", "fork", 0)):
            with self.subTest(branch=branch, cutoff=cutoff, session=session):
                expected = self.memory.prompt_history(session, branch, limit=6000, cutoff_before_seq=cutoff)
                with self.trace() as (sql, bodies):
                    actual = self.memory.prompt_history_for_budget(
                        session, branch, token_budget=1_048_576, cutoff_before_seq=cutoff)
                self.assertEqual(actual, expected)
                self.assertEqual(len(bodies), len(expected[0]))
                self.assertEqual(sum(q.startswith("BEGIN") for q in sql), 1)
                self.assertEqual(sum(q.startswith("COMMIT") for q in sql), 1)
                pages = [q for q in sql if "JOIN swipes" in q]
                self.assertNotIn("OFFSET", "".join(pages).upper())
                if branch == "fork" and cutoff is None:
                    self.assertEqual(len(pages), 1)
                if len(bodies) > 256:
                    self.assertGreater(len(pages), 1)
                    self.assertTrue(all("(m.seq, m.id) <" in q for q in pages[1:]))

    def test_crossing_mid_pair_reads_only_through_two_extra_groups(self):
        expected, counts = self.memory.prompt_history("chat", "main", limit=10)
        # The fifth newest body is an answer. Its question starts the third group.
        budget = sum(token_cost.estimate_row_cost(row) for row in expected[-5:])
        with self.trace() as (sql, bodies):
            actual = self.memory.prompt_history_for_budget("chat", "main", token_budget=budget,
                                                          min_rows=0, page_size=3)
        self.assertEqual(actual, (expected, counts))
        self.assertEqual(bodies, [row["id"] for row in reversed(expected)])
        self.assertEqual(sum("JOIN swipes" in q for q in sql), 4)
        self.assertEqual(counts["messages"], 2400)
        self.assertGreater(counts["world_turns"], counts["turns"])

    def test_interjections_and_hidden_rows_do_not_split_a_user_group(self):
        with self.conn:
            self.conn.execute("UPDATE messages SET role='assistant',source='proactive' WHERE id='main-02398'")
            self.conn.execute("UPDATE messages SET is_hidden=1 WHERE id='main-02397'")
            self.conn.execute("UPDATE swipes SET reply_status='regenerating' WHERE id='main-02399-1'")
        rows, counts = self.memory.prompt_history_for_budget(
            "chat", "main", token_budget=1_048_576, max_turns=1, page_size=2)
        self.assertEqual([row["seq"] for row in rows], [2396, 2398, 2399])
        self.assertEqual(rows[-1]["swipe_id"], "main-02399-0")
        self.assertEqual((rows, counts), self.memory.prompt_history("chat", "main", limit=3))

    def test_hidden_rows_do_not_make_an_exact_fit_drop_the_visible_opening(self):
        expected = self.memory.prompt_history("chat", "fork", limit=100)
        self.assertEqual(expected[0][0]["role"], "assistant")
        actual = self.memory.prompt_history_for_budget(
            "chat", "fork", token_budget=1_048_576, hard_row_cap=len(expected[0]))
        self.assertEqual(actual, expected)

    def test_minimum_turn_limit_and_hard_cap_keep_complete_groups(self):
        for options, limit in ((dict(token_budget=0, extra_tail_groups=0, min_rows=5), 6),
                               (dict(token_budget=1_048_576, max_turns=3), 6),
                               (dict(token_budget=1_048_576, hard_row_cap=1), 0),
                               (dict(token_budget=1_048_576, hard_row_cap=7), 6)):
            with self.subTest(options=options):
                expected = self.memory.prompt_history("chat", "main", limit=limit)
                with self.trace() as (_, bodies):
                    actual = self.memory.prompt_history_for_budget("chat", "main", page_size=4, **options)
                self.assertEqual(actual, expected)
                self.assertLessEqual(len(bodies), options.get("hard_row_cap", limit))

    def test_large_history_hits_physical_cap_then_same_swipe_edit_stops_on_cost(self):
        with self.conn:
            self.conn.execute("INSERT INTO branches(id,session_id,name,created_at) VALUES('big','chat','big','now')")
            self.add_rows("big", 20_000)
        with self.trace() as (sql, bodies):
            rows, counts = self.memory.prompt_history_for_budget("chat", "big", token_budget=1_048_576)
        self.assertEqual(counts["messages"], 20_000)
        self.assertEqual(len(bodies), 6000)
        self.assertEqual(sum("JOIN swipes" in q for q in sql), 24)
        self.assertEqual(rows[0]["role"], "user")
        last_swipe = rows[-1]["swipe_id"]
        with self.conn:
            self.conn.execute("UPDATE swipes SET raw_content=? WHERE id=?", ("长" * 1_150_000, last_swipe))
        with self.trace() as (sql, bodies):
            edited, new_counts = self.memory.prompt_history_for_budget(
                "chat", "big", token_budget=1_048_576, min_rows=0, extra_tail_groups=0)
        self.assertEqual(counts, new_counts)
        self.assertEqual(edited[-1]["swipe_id"], last_swipe)
        self.assertEqual([row["role"] for row in edited], ["user", "assistant"])
        self.assertEqual(len(bodies), 2)
        self.assertEqual(sum("JOIN swipes" in q for q in sql), 1)

    def test_disabled_history_only_admits_a_literal_current_question(self):
        def read(**options):
            with self.trace() as (sql, bodies):
                rows, counts = self.memory.prompt_history_for_budget(
                    "chat", "main", token_budget=1_048_576, history_enabled=False, **options)
            self.assertLessEqual(len(bodies), 2)
            self.assertEqual(sum(q.startswith("BEGIN") for q in sql), 1)
            self.assertEqual(counts["messages"], options.get("cutoff_before_seq", 2400))
            return [row["seq"] for row in rows]

        self.assertEqual(read(), [])
        self.assertEqual(read(cutoff_before_seq=2399), [2398])
        with self.conn:
            self.conn.execute("UPDATE swipes SET raw_content='',display_text='' WHERE id='main-02399-1'")
            self.conn.execute("UPDATE messages SET role='user' WHERE id='main-02397'")
        self.assertEqual(read(), [2398, 2399])
        self.assertEqual(read(include_last_user=False), [])
        with self.conn:
            self.conn.execute("UPDATE messages SET is_hidden=1 WHERE id='main-02398'")
        self.assertEqual(read(), [])
        self.assertEqual(read(cutoff_before_seq=2399), [])
        with self.conn:
            self.conn.execute("UPDATE swipes SET reply_status='regenerating' WHERE message_id='main-02398'")
        self.assertEqual(read(), [])

    def test_equal_sequences_cross_pages_without_duplicates_or_gaps(self):
        with self.conn:
            self.conn.execute("UPDATE messages SET seq=47 WHERE branch_id='fork' AND seq>=47")
        rows, counts = self.memory.prompt_history_for_budget("chat", "fork", token_budget=1_048_576, page_size=1)
        expected, old_counts = self.memory.prompt_history("chat", "fork", limit=100)
        self.assertEqual(counts, old_counts)
        self.assertEqual(rows, sorted(expected, key=lambda row: (row["seq"], row["id"])))

    def test_cold_history_uses_composite_cursor_across_replay_pages_and_preserves_status(self):
        with self.conn:
            self.conn.execute("UPDATE messages SET seq=2397 WHERE branch_id='main' AND seq>=2396")
            self.conn.execute("UPDATE swipes SET reply_status='interrupted:timeout' WHERE id='main-02399-1'")
        tail, _ = self.memory.prompt_history_for_budget("chat", "main", token_budget=2048, max_turns=1, page_size=1)
        self.assertEqual(tail[-1]["reply_status"], "interrupted:timeout")
        first = tail[0]
        earlier = list(self.memory.earlier_world_history("chat", "main", first["seq"], first["id"]))
        expected, _ = self.memory.prompt_history("chat", "main", limit=2400)
        self.assertEqual([r["id"] for r in earlier + tail], [r["id"] for r in expected])
        self.assertEqual([r["id"] for r in earlier[-2:]], ["main-02396", "main-02397"])

    def test_legacy_document_beyond_image_tail_is_priced_after_the_snapshot_and_cached(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(registry, "UPLOADS_DIR", root))
        doc = dict(kind="text", name="notes.txt", stored_name="notes.txt", preview_text="字" * 200)
        path = root / doc["stored_name"]
        path.write_text("字" * 18_000, encoding="utf-8")
        with self.conn:
            self.conn.execute("UPDATE swipes SET attachments_json=? WHERE id='main-02394-1'", (json.dumps([doc]),))
        states = []
        read_bytes = Path.read_bytes

        def observed(file):
            states.append(self.conn.in_transaction)
            return read_bytes(file)

        def read():
            return self.memory.prompt_history_for_budget(
                "chat", "main", token_budget=3000, min_rows=0, extra_tail_groups=0)[0]

        with patch.object(Path, "read_bytes", observed):
            for _ in range(2):
                self.assertEqual([row["seq"] for row in read()], list(range(2394, 2400)))
            self.assertEqual(states, [False])
            path.write_text("短", encoding="utf-8")
            self.assertGreater(len(read()), 6)
            self.assertEqual(states, [False, False])

    def test_retry_pages_seek_from_cursor_instead_of_rescanning_from_cutoff(self):
        def work(cutoff):
            ticks = 0

            def tick():
                nonlocal ticks
                ticks += 1

            self.conn.set_progress_handler(tick, 1000)
            try:
                self.memory.prompt_history_for_budget("chat", "main", cutoff_before_seq=cutoff,
                                                      token_budget=1_048_576, page_size=8)
            finally:
                self.conn.set_progress_handler(None, 0)
            return ticks

        # The same visible rows should cost about the same number of SQLite VM
        # operations. Using the fixed upper bound for every seek is quadratic.
        baseline = work(None)
        self.assertLess(work(2400), 2 * baseline)
