# -*- coding: utf-8 -*-
"""块级前缀缓存记忆调度器：委托 Repository 存储并调度可插拔 FTS5 / ONNX 混合检索。"""
from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Any, Dict, List, Optional, Tuple

from backend.memory.retriever import (
    DenseVectorRetriever,
    FTS5BM25Retriever,
    HybridRRFusionRetriever,
    capsule_batches,
    embed_texts,
    pack_vector_blob,
)
from backend.memory.types import CapsuleMatch, EmbeddingProvider
from backend.memory.retriever_v2 import LivingMemoryRetriever
from backend.prompt.token_cost import estimate_row_cost, read_with_attachment_costs
from backend.storage.db import TavernDB
from backend.storage.history import VISIBLE_SWIPE_ID
from backend.storage.repositories.memory_repo import MemoryRepository
from backend.storage.repositories.memory_v2_repo import MemoryV2Repository


def _uncompressed(all_msgs: List[Dict[str, Any]], latest_caps_end_seq: int) -> List[Dict[str, Any]]:
    return [m for m in all_msgs if not m.get("is_hidden") and
            not m.get("is_archived", int(m["seq"]) <= latest_caps_end_seq)]


def _next_archive_block(all_msgs: List[Dict[str, Any]], uncompressed: List[Dict[str, Any]],
                        keep: int) -> List[Dict[str, Any]]:
    block = uncompressed[:max(0, len(uncompressed) - keep)]
    if not block:
        return []
    # An edit can reopen an earlier block without invalidating later, independent archives.
    # A new archive must end before the next covered range.
    first_covered = next((m["seq"] for m in all_msgs if m.get("is_archived") and m["seq"] > block[0]["seq"]), None)
    return block if first_covered is None else [m for m in block if m["seq"] < first_covered]


def _history_rows(read_page, page_size: int, remaining: int):
    """Stream newest first so the caller can stop in the middle of a page."""
    cursor = None
    while remaining > 0:
        limit = min(remaining, max(1, page_size))
        fetched = 0
        for row in read_page(limit, cursor):
            fetched += 1
            yield dict(row)
        if fetched < limit:
            break
        cursor = (row["seq"], row["id"])
        remaining -= fetched


def _current_question(tail):
    """Check positions before visibility. A hidden or unavailable swipe must block older questions."""
    if not tail:
        return []
    last = tail[0]
    placeholder = last["role"] == "assistant" and not (last["raw_content"] or last["display_text"])
    selected = tail if placeholder else tail[:1]
    if selected[-1]["role"] != "user" or any(row["is_hidden"] or row["swipe_id"] is None for row in selected):
        return []
    return [dict(row) for row in reversed(selected)]


class MemoryManager:
    """
    核心策略（Epoch-Aligned Chunk Window）：
    - 近期完整对话窗口允许从 min_window (8轮) 生长到 max_window (24轮)，保持头部提示词前缀缓存命中；
    - 达到 max_window 时触发异步总结；
    - 写入胶囊绑定 (session_id, branch_id, leaf_msg_id) 与 singleflight 锁；
    - 检索引擎支持 FTS5 BM25、本地 CPU ONNX 向量与 Hybrid RRF，并通过 read_only 模式防止透视旁路污染 sticky 计数。
    """

    def __init__(self, db: TavernDB, embedder: Optional[EmbeddingProvider] = None) -> None:
        self.db = db
        self.repo = MemoryRepository(db)
        self.embedder: EmbeddingProvider = embedder or EmbeddingProvider()
        self.retriever_v2 = LivingMemoryRetriever(MemoryV2Repository(db), self.embedder)
        self._fts_retriever = FTS5BM25Retriever()
        self._dense_retriever = DenseVectorRetriever(self.embedder)
        self._hybrid_retriever = HybridRRFusionRetriever(self.embedder)
        self._singleflight_lock = threading.Lock()
        self._inflight_branches: set[str] = set()
        self._sticky_lock = threading.Lock()
        self._sticky_cache: dict[tuple[str, str], tuple[int, list[CapsuleMatch], dict[str, str]]] = {}

    def set_embedder(self, embedder: EmbeddingProvider) -> None:
        self.retriever_v2.close()
        self.retriever_v2 = LivingMemoryRetriever(MemoryV2Repository(self.db), embedder)
        self.embedder = embedder
        self._dense_retriever = DenseVectorRetriever(embedder)
        self._hybrid_retriever = HybridRRFusionRetriever(embedder)

    def invalidate_sticky_cache(self, session_id: Optional[str] = None, branch_id: Optional[str] = None) -> None:
        with self._sticky_lock:
            if session_id is None:
                self._sticky_cache.clear()
                return
            if branch_id:
                self._sticky_cache.pop((session_id, branch_id), None)
                return
            for k in [key for key in self._sticky_cache if key[0] == session_id]:
                self._sticky_cache.pop(k, None)

    def get_active_branch_messages(self, session_id: str, branch_id: str, *,
                                   cutoff_before_seq: Optional[int] = None, after_seq: int = -1) -> List[Dict[str, Any]]:
        """拉取当前分支可见消息列表（含活跃 swipe 正文与附件）。"""
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT m.id, m.seq, m.role, m.source, s.swipe_index AS active_swipe_index, m.is_hidden, m.created_at,
                       s.id AS swipe_id, s.reply_status, s.thought_text, s.raw_content, s.display_text, s.attachments_json,
                       EXISTS (SELECT 1 FROM memory_capsules c WHERE c.branch_id = m.branch_id AND c.origin = 'archive'
                               AND m.seq BETWEEN c.start_seq AND c.end_seq AND (? IS NULL OR c.end_seq < ?)) AS is_archived
                FROM messages m
                JOIN swipes s ON s.id={VISIBLE_SWIPE_ID}
                WHERE m.session_id = ? AND m.branch_id = ? AND m.seq > ? AND (? IS NULL OR m.seq < ?)
                ORDER BY m.seq ASC, m.id ASC
                """,
                (cutoff_before_seq, cutoff_before_seq, session_id, branch_id, after_seq, cutoff_before_seq, cutoff_before_seq),
            ).fetchall()
            return [dict(r) for r in rows]

    @contextmanager
    def _prompt_history_snapshot(self, session_id, branch_id, cutoff_before_seq, history_enabled, *, paged=False):
        # Keep metadata and bodies in one snapshot. Hidden rows cannot consume
        # the suffix, except when checking the literal last question on opt-out.
        condition = "m.branch_id = ? AND m.session_id = ?"
        args = (branch_id, session_id)
        cutoff = " AND m.seq < ?" if cutoff_before_seq is not None else ""
        initial_args = (*args, cutoff_before_seq) if cutoff else args
        # The public message count includes hidden rows. They must not make an
        # exact fit at the row cap look like a truncated opening group.
        visible_count = ", COUNT(CASE WHEN is_hidden=0 THEN 1 END) AS visible" if paged and history_enabled else ""
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            counts = conn.execute(f"""
                SELECT COUNT(*) AS messages,
                       COUNT(CASE WHEN is_hidden=0 AND (role='user' OR
                           (role='assistant' AND source='proactive')) THEN 1 END) AS turns,
                       COUNT(CASE WHEN is_hidden=0 AND (role='user' OR
                           source IN ('proactive','screen_watch','sing_outro')) THEN 1 END) AS world_turns
                       {visible_count}
                FROM messages m WHERE {condition}{cutoff}
            """, initial_args).fetchone()
            if history_enabled:
                condition += " AND m.is_hidden = 0"
            join = "LEFT JOIN" if paged and not history_enabled else "JOIN"
            query = f"""
                SELECT m.id, m.seq, m.role, m.source, m.is_hidden, m.created_at,
                       s.id AS swipe_id, s.reply_status, s.thought_text, s.raw_content, s.display_text, s.attachments_json
                FROM messages m {join} swipes s ON s.id={VISIBLE_SWIPE_ID}
                WHERE {condition}"""
            order = " ORDER BY m.seq DESC, m.id DESC LIMIT ?"

            def read_page(limit, cursor=None):
                if cursor is None:
                    return conn.execute(query + cutoff + order, (*initial_args, limit))
                # Every cursor is already below the cutoff. Keeping both bounds can
                # make SQLite seek from the fixed cutoff on every subsequent page.
                return conn.execute(query + " AND (m.seq, m.id) < (?, ?)" + order, (*args, *cursor, limit))

            totals = dict(counts)
            available = totals.pop("visible", totals["messages"])
            yield read_page, totals, available

    def prompt_history(self, session_id: str, branch_id: str, *, limit: int,
                       cutoff_before_seq: Optional[int] = None, history_enabled: bool = True):
        """Read only the hot suffix of v2 swipe bodies, with branch-wide counters."""
        with self._prompt_history_snapshot(session_id, branch_id, cutoff_before_seq, history_enabled) as (read, counts, _):
            rows = read(limit if history_enabled else 2).fetchall()
        return [dict(row) for row in reversed(rows)], counts

    def prompt_history_for_budget(
        self, session_id: str, branch_id: str, *, token_budget: int,
        cutoff_before_seq: Optional[int] = None, history_enabled: bool = True, include_last_user: bool = True,
        max_turns: Optional[int] = None, min_rows: int = 16, page_size: int = 256,
        hard_row_cap: int = 6000, extra_tail_groups: int = 2,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """Read a candidate suffix. Only a user row closes a group while walking backwards.

        Budget crossing includes that group and a buffer of older groups. The row
        floor applies to the cost stop only. Turn and physical row limits take priority.
        With history disabled, include_last_user allows only the current question
        and its optional empty assistant placeholder, as needed for sends and retries.
        """
        def read_snapshot(lookup):
            rows = []
            cost = groups = complete = 0
            remaining_tail = extra_tail_groups
            with self._prompt_history_snapshot(session_id, branch_id, cutoff_before_seq, history_enabled,
                                               paged=True) as (read, counts, available):
                if not history_enabled:
                    if not include_last_user:
                        return [], counts
                    return _current_question(read(2).fetchall()), counts
                if max_turns is not None and max_turns <= 0:
                    return [], counts
                for row in _history_rows(read, page_size, min(hard_row_cap, available)):
                    # Only the four most recent rows can receive full images during hydration.
                    cost += estimate_row_cost(row, preview_images=len(rows) >= 4, legacy_lookup=lookup)
                    rows.append(row)
                    if row["role"] != "user":
                        continue
                    complete = len(rows)
                    groups += 1
                    if max_turns is not None and groups >= max_turns:
                        break
                    if cost >= token_budget:
                        if remaining_tail > 0:
                            remaining_tail -= 1
                        elif len(rows) >= min_rows:
                            break
            # A hard stop can land in the middle of the next older group.
            if len(rows) == hard_row_cap < available:
                del rows[complete:]
            rows.reverse()
            return rows, counts

        return read_with_attachment_costs(read_snapshot)

    def earlier_world_history(self, session_id: str, branch_id: str, before_seq: int, before_id: str = ""):
        """Release each SQLite page before replay expands its documents."""
        cursor = None
        while True:
            seek = " AND (m.seq, m.id) > (?, ?)" if cursor else ""
            with self.db.connect() as conn:
                page = conn.execute(f"""
                    SELECT m.seq, m.id, m.role, m.source, s.raw_content, s.display_text, s.attachments_json
                    FROM messages m JOIN swipes s ON s.id={VISIBLE_SWIPE_ID}
                    WHERE m.branch_id=? AND m.session_id=? AND (m.seq, m.id) < (?, ?) AND m.is_hidden=0{seek}
                    ORDER BY m.seq ASC, m.id ASC LIMIT 128
                """, (branch_id, session_id, before_seq, before_id, *(cursor or ()))).fetchall()
            yield from map(dict, page)
            if len(page) < 128:
                return
            cursor = page[-1]["seq"], page[-1]["id"]

    def get_memory_status(
        self,
        session_id: str,
        branch_id: str,
        min_keep_turns: int = 8,
        max_keep_turns: int = 24,
    ) -> Dict[str, Any]:
        all_msgs = self.get_active_branch_messages(session_id, branch_id)
        visible = [m for m in all_msgs if not m.get("is_hidden")]
        cap_rows = self.repo.get_capsule_status_rows(session_id, branch_id)
        latest_caps_end = max((int(r["end_seq"]) for r in cap_rows if r["origin"] == "archive"), default=-1)
        uncompressed = _uncompressed(visible, latest_caps_end)
        pinned_cnt = sum(1 for r in cap_rows if int(r["is_pinned"]) == 1)
        embedded_cnt = sum(1 for r in cap_rows if int(r.get("embedding_dim") or 0) > 0)
        with self._singleflight_lock:
            inflight = branch_id in self._inflight_branches
        return {
            "visible_messages": len(visible),
            "visible_turns": len(visible) // 2,
            "uncompressed_messages": len(uncompressed),
            "uncompressed_turns": len(uncompressed) // 2,
            "min_keep_turns": int(min_keep_turns),
            "max_keep_turns": int(max_keep_turns),
            "latest_capsule_end_seq": latest_caps_end,
            "total_capsules": len(cap_rows),
            "pinned_capsules": pinned_cnt,
            "rag_capsules": len(cap_rows) - pinned_cnt,
            "embedded_capsules": embedded_cnt,
            "embedder_model": self.embedder.model_name,
            "embedder_ready": self.embedder.is_ready(),
            "can_manual_compress": len(uncompressed) > max(2, int(min_keep_turns) * 2),
            "inflight_summarizing": inflight,
        }

    def get_manual_compress_block(
        self,
        all_msgs: List[Dict[str, Any]],
        min_keep_turns: int = 8,
        latest_caps_end_seq: int = -1,
    ) -> List[Dict[str, Any]]:
        uncompressed = _uncompressed(all_msgs, latest_caps_end_seq)
        return _next_archive_block(all_msgs, uncompressed, max(2, int(min_keep_turns) * 2))

    def split_epoch_window(
        self,
        all_msgs: List[Dict[str, Any]],
        min_keep_turns: int = 8,
        max_keep_turns: int = 24,
        latest_caps_end_seq: int = -1,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        uncompressed = _uncompressed(all_msgs, latest_caps_end_seq)
        min_msgs = min_keep_turns * 2
        max_msgs = max_keep_turns * 2
        if len(uncompressed) <= max_msgs:
            return uncompressed, []
        block = _next_archive_block(all_msgs, uncompressed, min_msgs)
        return uncompressed[len(block):], block

    def get_pinned_and_recent_capsules(self, session_id: str, branch_id: str, recent_limit: int = 4,
                                       *, cutoff_before_seq: Optional[int] = None) -> List[Dict[str, Any]]:
        return self.repo.get_pinned_and_recent(session_id, branch_id, recent_limit, cutoff_before_seq=cutoff_before_seq)

    def retrieve_relevant_capsules(
        self,
        session_id: str,
        branch_id: str,
        query_text: str,
        exclude_ids: set[str],
        top_k: int = 3,
        min_score: float = 0.28,
        sticky_turns: int = 2,
        *,
        recall_mode: str = "hybrid",
        rag_token_budget: int = 900,
        read_only: bool = False,
        cutoff_before_seq: Optional[int] = None,
    ) -> List[CapsuleMatch]:
        """根据配置检索模式召回历史记忆胶囊（支持 read_only 透视模式零副作用）。"""
        if recall_mode in ("off", "pinned_only"):
            return []

        cache_key = (session_id, branch_id)
        pool = self.repo.get_rag_pool(session_id, branch_id, exclude_ids, with_blobs=(recall_mode in ("hybrid", "semantic")),
                                      cutoff_before_seq=cutoff_before_seq)

        if recall_mode == "keyword_fts":
            retriever = self._fts_retriever
        elif recall_mode == "semantic" and self.embedder.is_ready():
            retriever = self._dense_retriever
        else:
            retriever = self._hybrid_retriever if self.embedder.is_ready() else self._fts_retriever

        hits = retriever.retrieve(
            self.repo,
            session_id,
            pool,
            query_text,
            top_k=top_k,
            min_score=min_score,
            max_tokens=rag_token_budget,
            read_only=read_only,
        ) if pool and query_text.strip() else []
        if cutoff_before_seq is not None:
            # Sticky matches belong to the uninterrupted sequence of forward turns.
            return hits
        if hits:
            if not read_only:
                ids = {hit.id for hit in hits}
                keywords = {r["id"]: r["keywords_json"] for r in pool if r["id"] in ids}
                with self._sticky_lock:
                    if sticky_turns > 0:
                        self._sticky_cache[cache_key] = (sticky_turns, hits, keywords)
                    else:
                        self._sticky_cache.pop(cache_key, None)
            return hits

        with self._sticky_lock:
            prev = self._sticky_cache.get(cache_key)
            if prev:
                remaining, cached, keywords = prev
                if not read_only:
                    if remaining == 1:
                        self._sticky_cache.pop(cache_key)
                    else:
                        self._sticky_cache[cache_key] = (remaining - 1, cached, keywords)
                available = {r["id"]: r["summary_text"] for r in pool
                             if keywords.get(r["id"]) == r["keywords_json"]}
                return [c for c in cached if available.get(c.id) == c.summary_text]
        return []

    @property
    def summarizing(self) -> bool:
        with self._singleflight_lock:
            return bool(self._inflight_branches)

    def try_acquire_summarize(self, branch_id: str) -> bool:
        with self._singleflight_lock:
            if branch_id in self._inflight_branches:
                return False
            self._inflight_branches.add(branch_id)
            return True

    def release_summarize(self, branch_id: str) -> None:
        with self._singleflight_lock:
            self._inflight_branches.discard(branch_id)

    def _compute_embedding(self, summary_text: str, keywords: List[str]) -> Tuple[Optional[bytes], int, str]:
        if not self.embedder.is_ready():
            return None, 0, self.embedder.model_name
        joined = f"{summary_text.strip()} {' '.join(keywords)}".strip()
        vecs = embed_texts(self.embedder, [joined])
        if not vecs or not vecs[0]:
            return None, 0, self.embedder.model_name
        vec = vecs[0]
        return pack_vector_blob(vec), len(vec), self.embedder.model_name

    def backfill_missing_embeddings(self, limit: int = 32, *, cancel: threading.Event | None = None) -> int:
        if not self.embedder.is_ready():
            return 0
        revision = self.db.maintenance.restore_revision
        rows = self.repo.get_missing_embeddings(limit=limit)
        return self.prepare_embeddings(rows, revision, cancel=cancel)

    def prepare_embeddings(self, rows: list[dict], revision: int, *, cancel: threading.Event | None = None) -> int:
        provider = self.embedder
        updated = 0
        for batch in capsule_batches(provider, rows, cancel):
            if provider is not self.embedder or revision != self.db.maintenance.restore_revision:
                break
            prepared = [(row, pack_vector_blob(vec)) for row, vec in batch]
            updated += self.repo.save_prepared_embeddings(prepared, provider.model_name, revision)
        return updated

    def commit_capsule_if_snapshot_valid(
        self,
        session_id: str,
        branch_id: str,
        expected_leaf_msg_id: str,
        start_seq: int,
        end_seq: int,
        summary_text: str,
        keywords: List[str],
        *,
        source_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """事务提交胶囊：若总结期间目标区块已被删改/切分叉则安全丢弃，同时自动写入语义向量。"""
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM messages
                WHERE session_id = ? AND branch_id = ? AND seq <= ?
                ORDER BY seq DESC LIMIT 1
                """,
                (session_id, branch_id, end_seq),
            ).fetchone()
            if not row or str(row["id"]) != expected_leaf_msg_id:
                return None

        blob, dim, emb_model = self._compute_embedding(summary_text, keywords)
        created = self.repo.create_capsule_if_leaf_matches(
            session_id=session_id,
            branch_id=branch_id,
            expected_leaf_msg_id=expected_leaf_msg_id,
            start_seq=start_seq,
            end_seq=end_seq,
            summary_text=summary_text,
            keywords=keywords,
            embedding_blob=blob,
            embedding_dim=dim,
            embedding_model=emb_model,
            source_messages=source_messages,
        )
        if created is None:
            return None
        self.invalidate_sticky_cache(session_id, branch_id)
        return str(created["id"])
