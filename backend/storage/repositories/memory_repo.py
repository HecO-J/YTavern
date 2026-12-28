# -*- coding: utf-8 -*-
"""事件胶囊与 FTS5 / 向量元数据仓储。"""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional

from backend.storage.db import TavernDB, utc_now_iso
from backend.storage.history import VISIBLE_SWIPE_ID
from backend.storage.repositories.session_repo import require_writable_branch

PUBLIC_CAPSULE_COLS = (
    "id, session_id, branch_id, leaf_msg_id, start_seq, end_seq, "
    "summary_text, keywords_json, origin, is_pinned, embedding_dim, embedding_model, created_at"
)


def _format_capsule_row(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["has_embedding"] = int(d.get("embedding_dim") or 0) > 0
    return d


class MemoryRepository:
    def __init__(self, db: TavernDB) -> None:
        self.db = db

    def list_capsules(self, session_id: str, branch_id: str) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {PUBLIC_CAPSULE_COLS}
                FROM memory_capsules
                WHERE session_id = ? AND branch_id = ?
                  AND EXISTS (SELECT 1 FROM sessions s WHERE s.id=memory_capsules.session_id AND s.library_state!='trash')
                ORDER BY is_pinned DESC, start_seq ASC
                """,
                (session_id, branch_id),
            ).fetchall()
            return [_format_capsule_row(r) for r in rows]

    def get_capsule_status_rows(self, session_id: str, branch_id: str) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, start_seq, end_seq, origin, is_pinned, embedding_dim FROM memory_capsules WHERE session_id = ? AND branch_id = ?",
                (session_id, branch_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_max_end_seq(self, session_id: str, branch_id: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT MAX(end_seq) AS max_end FROM memory_capsules WHERE session_id = ? AND branch_id = ? AND origin = 'archive'",
                (session_id, branch_id),
            ).fetchone()
            return int(row["max_end"]) if row and row["max_end"] is not None else -1

    def get_pinned_and_recent(self, session_id: str, branch_id: str, recent_limit: int = 4,
                              *, cutoff_before_seq: Optional[int] = None) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            pinned = conn.execute(
                f"""
                SELECT {PUBLIC_CAPSULE_COLS}
                FROM memory_capsules
                WHERE session_id = ? AND branch_id = ? AND is_pinned = 1 AND (? IS NULL OR end_seq < ?)
                ORDER BY start_seq ASC
                """,
                (session_id, branch_id, cutoff_before_seq, cutoff_before_seq),
            ).fetchall()
            recent = conn.execute(
                f"""
                SELECT {PUBLIC_CAPSULE_COLS}
                FROM memory_capsules
                WHERE session_id = ? AND branch_id = ? AND is_pinned = 0 AND (? IS NULL OR end_seq < ?)
                ORDER BY end_seq DESC
                LIMIT ?
                """,
                (session_id, branch_id, cutoff_before_seq, cutoff_before_seq, recent_limit),
            ).fetchall()
            return [_format_capsule_row(r) for r in pinned] + [_format_capsule_row(r) for r in reversed(recent)]

    def get_rag_pool(self, session_id: str, branch_id: str, exclude_ids: set[str], with_blobs: bool = True,
                     *, cutoff_before_seq: Optional[int] = None) -> List[Dict[str, Any]]:
        cols = PUBLIC_CAPSULE_COLS + (", embedding_blob" if with_blobs else "")
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {cols}
                FROM memory_capsules
                WHERE session_id = ? AND branch_id = ? AND is_pinned = 0 AND (? IS NULL OR end_seq < ?)
                ORDER BY end_seq ASC
                """,
                (session_id, branch_id, cutoff_before_seq, cutoff_before_seq),
            ).fetchall()
            return [dict(r) for r in rows if str(r["id"]) not in exclude_ids]

    def search_fts_scores(self, session_id: str, query_tokens: List[str], limit: int = 32) -> Dict[str, float]:
        """利用 SQLite FTS5 bm25 执行高效候选检索，返回 {capsule_id: normalized_bm25_score}。"""
        clean_terms = [t.replace('"', "").strip() for t in query_tokens if len(t.strip()) >= 1]
        if not clean_terms:
            return {}
        fts_expr = " OR ".join(f'"{t}"' for t in clean_terms[:12])
        with self.db.connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT capsule_id, bm25(memory_capsules_fts) AS rank_score
                    FROM memory_capsules_fts
                    WHERE session_id = ? AND memory_capsules_fts MATCH ?
                    ORDER BY rank_score ASC
                    LIMIT ?
                    """,
                    (session_id, fts_expr, limit),
                ).fetchall()
            except Exception:
                return {}
        scores: Dict[str, float] = {}
        for r in rows:
            # SQLite bm25() 越负越相关；转正到 (0, 1) 区间便于融合
            raw = float(r["rank_score"] or 0.0)
            pos = max(0.0, -raw)
            scores[str(r["capsule_id"])] = round(pos / (pos + 2.0), 4) if pos > 0 else 0.15
        return scores

    def _insert_capsule_in_conn(
        self,
        conn: Any,
        session_id: str,
        branch_id: str,
        summary_text: str,
        keywords: List[str],
        *,
        is_pinned: bool = False,
        leaf_msg_id: Optional[str] = None,
        start_seq: Optional[int] = None,
        end_seq: Optional[int] = None,
        embedding_blob: Optional[bytes] = None,
        embedding_dim: int = 0,
        embedding_model: str = "fts5_bm25",
        origin: str = "archive",
    ) -> Dict[str, Any]:
        cap_id = f"cap_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        if leaf_msg_id is None or start_seq is None or end_seq is None:
            last_m = conn.execute(
                "SELECT id, COALESCE(seq, 0) AS seq FROM messages WHERE session_id = ? AND branch_id = ? ORDER BY seq DESC LIMIT 1",
                (session_id, branch_id),
            ).fetchone()
            leaf_msg_id = str(last_m["id"]) if last_m else "manual"
            seq_val = int(last_m["seq"]) if last_m else -1
            start_seq = seq_val if start_seq is None else start_seq
            end_seq = seq_val if end_seq is None else end_seq

        conn.execute(
            """
            INSERT INTO memory_capsules
            (id, session_id, branch_id, leaf_msg_id, start_seq, end_seq, summary_text, keywords_json,
             is_pinned, embedding_blob, embedding_dim, embedding_model, origin, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cap_id,
                session_id,
                branch_id,
                leaf_msg_id,
                start_seq,
                end_seq,
                summary_text.strip(),
                json.dumps(keywords, ensure_ascii=False),
                1 if is_pinned else 0,
                embedding_blob,
                embedding_dim,
                embedding_model,
                origin,
                now,
            ),
        )
        self.db.upsert_capsule_fts(conn, cap_id, session_id, summary_text.strip(), keywords)
        row = conn.execute(f"SELECT {PUBLIC_CAPSULE_COLS} FROM memory_capsules WHERE id = ?", (cap_id,)).fetchone()
        return _format_capsule_row(row)

    def create_capsule(
        self,
        session_id: str,
        branch_id: str,
        summary_text: str,
        keywords: List[str],
        *,
        is_pinned: bool = False,
        leaf_msg_id: Optional[str] = None,
        start_seq: Optional[int] = None,
        end_seq: Optional[int] = None,
        embedding_blob: Optional[bytes] = None,
        embedding_dim: int = 0,
        embedding_model: str = "fts5_bm25",
        origin: str = "archive",
    ) -> Dict[str, Any]:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            require_writable_branch(conn, session_id, branch_id)
            return self._insert_capsule_in_conn(
                conn,
                session_id=session_id,
                branch_id=branch_id,
                summary_text=summary_text,
                keywords=keywords,
                is_pinned=is_pinned,
                leaf_msg_id=leaf_msg_id,
                start_seq=start_seq,
                end_seq=end_seq,
                embedding_blob=embedding_blob,
                embedding_dim=embedding_dim,
                embedding_model=embedding_model,
                origin=origin,
            )

    def create_capsule_if_leaf_matches(
        self,
        session_id: str,
        branch_id: str,
        expected_leaf_msg_id: str,
        start_seq: int,
        end_seq: int,
        summary_text: str,
        keywords: List[str],
        *,
        embedding_blob: Optional[bytes] = None,
        embedding_dim: int = 0,
        embedding_model: str = "fts5_bm25",
        source_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """在单次 IMMEDIATE 写事务内校验末尾消息快照并写入胶囊，防止并发删除产生脏胶囊。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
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
            require_writable_branch(conn, session_id, branch_id)
            if source_messages is not None:
                snapshot = conn.execute(f"""
                    SELECT m.id, m.seq, m.role, s.id AS swipe_id, s.raw_content, s.display_text, s.attachments_json
                    FROM messages m JOIN swipes s ON s.id={VISIBLE_SWIPE_ID}
                    WHERE m.session_id = ? AND m.branch_id = ? AND m.seq BETWEEN ? AND ? AND m.is_hidden = 0
                    ORDER BY m.seq
                """, (session_id, branch_id, start_seq, end_seq)).fetchall()
                if len(snapshot) != len(source_messages) or any(
                    any(row[key] != source[key] for key in row.keys())
                    for row, source in zip(snapshot, source_messages)
                ):
                    return None
                if conn.execute("SELECT 1 FROM memory_capsules WHERE branch_id = ? AND origin = 'archive' "
                                "AND end_seq >= ? AND start_seq <= ? LIMIT 1", (branch_id, start_seq, end_seq)).fetchone():
                    return None
            return self._insert_capsule_in_conn(
                conn,
                session_id=session_id,
                branch_id=branch_id,
                summary_text=summary_text,
                keywords=keywords,
                is_pinned=False,
                leaf_msg_id=expected_leaf_msg_id,
                start_seq=start_seq,
                end_seq=end_seq,
                embedding_blob=embedding_blob,
                embedding_dim=embedding_dim,
                embedding_model=embedding_model,
            )

    def patch_capsule(
        self,
        capsule_id: str,
        *,
        summary_text: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        is_pinned: Optional[bool] = None,
        embedding_blob: Optional[bytes] = None,
        embedding_dim: Optional[int] = None,
        embedding_model: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT {PUBLIC_CAPSULE_COLS} FROM memory_capsules WHERE id = ?", (capsule_id,)).fetchone()
            if not row:
                return None
            require_writable_branch(conn, row["session_id"], row["branch_id"])
            summary = summary_text.strip() if summary_text is not None else str(row["summary_text"])
            encoded = json.dumps(keywords, ensure_ascii=False) if keywords is not None else row["keywords_json"]
            pinned = (1 if is_pinned else 0) if is_pinned is not None else int(row["is_pinned"])

            if embedding_blob is not None and embedding_dim is not None:
                conn.execute(
                    """
                    UPDATE memory_capsules
                    SET summary_text = ?, keywords_json = ?, is_pinned = ?,
                        embedding_blob = ?, embedding_dim = ?, embedding_model = ?
                    WHERE id = ?
                    """,
                    (summary, encoded, pinned, embedding_blob, embedding_dim, embedding_model or str(row["embedding_model"]), capsule_id),
                )
            elif summary != row["summary_text"] or encoded != row["keywords_json"]:
                # Text and its index are one snapshot even if the embedder is offline.
                conn.execute(
                    "UPDATE memory_capsules SET summary_text=?, keywords_json=?, is_pinned=?, "
                    "embedding_blob=NULL, embedding_dim=0, embedding_model='' WHERE id=?",
                    (summary, encoded, pinned, capsule_id),
                )
            else:
                conn.execute("UPDATE memory_capsules SET is_pinned=? WHERE id=?", (pinned, capsule_id))
            if summary != row["summary_text"] or encoded != row["keywords_json"]:
                self.db.upsert_capsule_fts(conn, capsule_id, str(row["session_id"]), summary, json.loads(encoded))
            updated = conn.execute(f"SELECT {PUBLIC_CAPSULE_COLS} FROM memory_capsules WHERE id = ?", (capsule_id,)).fetchone()
            return _format_capsule_row(updated)

    def delete_capsule(self, capsule_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT session_id, branch_id FROM memory_capsules WHERE id = ?", (capsule_id,)).fetchone()
            if not row:
                return
            require_writable_branch(conn, row["session_id"], row["branch_id"])
            conn.execute("DELETE FROM memory_capsules_fts WHERE capsule_id = ?", (capsule_id,))
            conn.execute("DELETE FROM memory_capsules WHERE id = ?", (capsule_id,))

    def get_missing_embeddings(self, limit: int = 64) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT c.id, c.summary_text, c.keywords_json, c.embedding_blob, c.embedding_dim FROM memory_capsules c "
                "JOIN branches b ON b.id = c.branch_id JOIN sessions s ON s.id=c.session_id "
                "WHERE b.is_checkpoint = 0 AND s.library_state!='trash' "
                "AND (c.embedding_blob IS NULL OR c.embedding_dim <= 0 OR length(c.embedding_blob) != c.embedding_dim * 4) LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_prepared_embeddings(self, prepared: list[tuple[dict, bytes]], model_name: str,
                                 restore_revision: int) -> int:
        """Persist one batch only where the exact source and previous vector still match."""
        with self.db.connect() as conn:
            if self.db.maintenance.restore_revision != restore_revision:
                return 0
            return conn.executemany("""
                UPDATE memory_capsules SET embedding_blob=?, embedding_dim=?, embedding_model=?
                WHERE id=? AND summary_text=? AND keywords_json=? AND embedding_dim=? AND embedding_blob IS ?
                  AND EXISTS (SELECT 1 FROM branches WHERE id=memory_capsules.branch_id AND is_checkpoint=0)
                  AND EXISTS (SELECT 1 FROM sessions s WHERE s.id=memory_capsules.session_id AND s.library_state!='trash')
            """, ((blob, len(blob) // 4, model_name, row["id"], row["summary_text"], row["keywords_json"],
                   row["embedding_dim"], row.get("embedding_blob")) for row, blob in prepared)).rowcount

    def save_capsule_embedding(self, capsule_id: str, blob: bytes, dim: int, model_name: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE memory_capsules SET embedding_blob = ?, embedding_dim = ?, embedding_model = ? WHERE id = ? "
                "AND branch_id IN (SELECT id FROM branches WHERE is_checkpoint = 0) "
                "AND EXISTS (SELECT 1 FROM sessions s WHERE s.id=memory_capsules.session_id AND s.library_state!='trash')",
                (blob, dim, model_name, capsule_id),
            )

    def record_token_calibration(self, provider_key: str, est_tokens: int, actual_tokens: int) -> None:
        if est_tokens <= 0 or actual_tokens <= 0:
            return
        ratio = max(0.5, min(2.0, actual_tokens / float(est_tokens)))
        with self.db.connect() as conn:
            row = conn.execute("SELECT ema_ratio, samples FROM token_calibration WHERE provider_key = ?", (provider_key,)).fetchone()
            if row:
                new_ema = float(row["ema_ratio"]) * 0.75 + ratio * 0.25
                samples = int(row["samples"]) + 1
            else:
                new_ema = ratio
                samples = 1
            conn.execute(
                """
                INSERT INTO token_calibration (provider_key, ema_ratio, samples, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider_key) DO UPDATE SET ema_ratio = ?, samples = ?, updated_at = ?
                """,
                (provider_key, new_ema, samples, utc_now_iso(), new_ema, samples, utc_now_iso()),
            )

    def get_ema_ratio(self, provider_key: str) -> float:
        with self.db.connect() as conn:
            row = conn.execute("SELECT ema_ratio FROM token_calibration WHERE provider_key = ?", (provider_key,)).fetchone()
            return float(row["ema_ratio"]) if row else 1.0

    def get_capsule_by_id(self, capsule_id: str) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute(f"SELECT {PUBLIC_CAPSULE_COLS} FROM memory_capsules WHERE id = ? "
                               "AND EXISTS (SELECT 1 FROM sessions s WHERE s.id=memory_capsules.session_id "
                               "AND s.library_state!='trash')", (capsule_id,)).fetchone()
            return _format_capsule_row(row) if row else None

    def promote_capsule_to_global(self, capsule_id: str, fallback_character_id: str) -> Optional[Dict[str, Any]]:
        """Check trial status and copy the current capsule in the same transaction."""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            source = conn.execute("""
                SELECT c.session_id,c.summary_text,c.keywords_json,s.title,s.character_id,s.is_test_session
                FROM memory_capsules c JOIN sessions s ON s.id=c.session_id
                WHERE c.id=? AND s.library_state!='trash'
            """, (capsule_id,)).fetchone()
            if not source:
                return None
            if source["is_test_session"]:
                raise ValueError("测试对话已启用完全隔离，无法写入全局核心印象")
            keywords = json.loads(source["keywords_json"] or "[]")
            return self._insert_global_impression(
                conn, source["summary_text"], keywords if isinstance(keywords, list) else [],
                character_id=source["character_id"] or fallback_character_id, source_session_id=source["session_id"],
                source_session_title=source["title"], source_capsule_id=capsule_id,
            )

    def list_global_impressions(self, character_id: str = "", *, branch_id: Optional[str] = None,
                                cutoff_before_seq: Optional[int] = None) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM global_impressions WHERE character_id = ? AND (? IS NULL OR updated_at <= (
                       SELECT created_at FROM messages WHERE branch_id = ? AND seq = ?
                   )) ORDER BY updated_at DESC""",
                (character_id, cutoff_before_seq, branch_id, cutoff_before_seq),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_global_impression(
        self,
        summary_text: str,
        keywords: List[str],
        *,
        character_id: str = "",
        source_session_id: str = "",
        source_session_title: str = "",
        source_capsule_id: str = "",
    ) -> Dict[str, Any]:
        with self.db.connect() as conn:
            return self._insert_global_impression(
                conn, summary_text, keywords, character_id=character_id, source_session_id=source_session_id,
                source_session_title=source_session_title, source_capsule_id=source_capsule_id,
            )

    @staticmethod
    def _insert_global_impression(conn, summary_text, keywords, *, character_id, source_session_id,
                                  source_session_title, source_capsule_id):
        imp_id = f"gimp_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        return dict(conn.execute(
            """
            INSERT INTO global_impressions
            (id, character_id, source_session_id, source_session_title, source_capsule_id, summary_text, keywords_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
            """,
            (imp_id, character_id, source_session_id, source_session_title, source_capsule_id,
             summary_text.strip(), json.dumps(keywords, ensure_ascii=False), now, now),
        ).fetchone())

    def patch_global_impression(self, imp_id: str, summary_text: Optional[str] = None, keywords: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM global_impressions WHERE id = ?", (imp_id,)).fetchone()
            if not row:
                return None
            summary = summary_text.strip() if summary_text is not None else str(row["summary_text"])
            kws = keywords if keywords is not None else json.loads(row["keywords_json"] or "[]")
            conn.execute(
                "UPDATE global_impressions SET summary_text = ?, keywords_json = ?, updated_at = ? WHERE id = ?",
                (summary, json.dumps(kws, ensure_ascii=False), utc_now_iso(), imp_id),
            )
            return dict(conn.execute("SELECT * FROM global_impressions WHERE id = ?", (imp_id,)).fetchone())

    def delete_global_impression(self, imp_id: str) -> bool:
        with self.db.connect() as conn:
            return conn.execute("DELETE FROM global_impressions WHERE id = ?", (imp_id,)).rowcount > 0
