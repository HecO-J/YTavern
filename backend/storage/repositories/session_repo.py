# -*- coding: utf-8 -*-
"""会话、分支与检查点仓储。按分支读取一致快照，分叉保留全部版本、附件与向量。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from backend.storage.db import TavernDB, utc_now_iso
from backend.storage.history import VISIBLE_SWIPE_ID, history_range
from backend.storage.repositories.memory_v2_repo import resolve_primary_in
from backend.storage.repositories.primary_timeline import (
    PrimaryTimelineConflict, require_branch_change_allowed, require_latest_round,
)
from backend.storage.repositories.recall_turns import detach_primary_recall


class BranchNotFound(KeyError):
    pass


class CheckpointReadOnly(ValueError):
    pass


class ActiveBranchChanged(ValueError):
    pass


class LibraryConflict(ValueError):
    pass


def _rows(cursor: sqlite3.Cursor) -> Iterator[dict]:
    """Share column names across a long history and materialize each record just once."""
    names = [column[0] for column in cursor.description]
    for row in cursor:
        yield dict(zip(names, row))


def require_writable_branch(conn: sqlite3.Connection, session_id: str, branch_id: str) -> None:
    # A stale window may still hold a message or capsule ID after the trial was recycled.
    # Check visibility under the same writer lock as the actual edit.
    branch = conn.execute("SELECT b.is_checkpoint FROM branches b JOIN sessions s ON s.id=b.session_id "
                          "WHERE b.session_id=? AND b.id=? AND s.library_state!='trash'",
                          (session_id, branch_id)).fetchone()
    if not branch:
        raise BranchNotFound("分支不存在")
    if branch["is_checkpoint"]:
        raise CheckpointReadOnly("检查点为只读，请从检查点创建分支后继续")


def _character_matches(session, active_character: str | None) -> bool:
    return not active_character or not session["character_id"] or session["character_id"] == active_character


def require_active_writable_branch(conn: sqlite3.Connection, session_id: str,
                                   expected_branch_id: Optional[str] = None, *,
                                   expected_character_id: str | None = None) -> str:
    session = conn.execute("SELECT active_branch_id, character_id FROM sessions WHERE id = ? AND library_state!='trash'",
                           (session_id,)).fetchone()
    if session is None:
        raise BranchNotFound("会话不存在")
    if not _character_matches(session, expected_character_id):
        raise ActiveBranchChanged("当前对话所属角色已切换，请刷新后重试")
    branch_id = str(session["active_branch_id"])
    if expected_branch_id is not None and expected_branch_id != branch_id:
        raise ActiveBranchChanged("当前对话分支已切换，请刷新后重试")
    require_writable_branch(conn, session_id, branch_id)
    return branch_id


def recover_active_branches(conn: sqlite3.Connection, session_id: Optional[str] = None) -> None:
    """Recover older active IDs, leaving checkpoint-only sessions available for forking."""
    conn.execute("""
        UPDATE sessions AS s SET active_branch_id = (
            SELECT id FROM branches WHERE session_id = s.id ORDER BY is_checkpoint, created_at, id LIMIT 1)
        WHERE (? IS NULL OR s.id = ?)
        AND NOT EXISTS (SELECT 1 FROM branches WHERE id = s.active_branch_id AND session_id = s.id AND is_checkpoint = 0)
        AND EXISTS (SELECT 1 FROM branches WHERE session_id = s.id)
    """, (session_id, session_id))


def _message_capabilities(conn, session, branch, messages, active_character):
    """Use the write guard on the tail only. Once locked, every older row is locked too."""
    primary = session["is_primary_companion"] and not session["is_test_session"]
    can_generate = branch["id"] == session["active_branch_id"] and _character_matches(session, active_character)
    reason = "检查点为只读，请从检查点创建分支后继续" if branch["is_checkpoint"] else ""
    for msg in reversed(messages):
        if primary and not reason:
            try:
                require_latest_round(conn, msg)
            except PrimaryTimelineConflict as exc:
                reason = str(exc)
        msg["capabilities"] = {
            "can_edit": not reason and bool(msg["swipes"]),
            "can_regen": not reason and msg["role"] == "assistant" and can_generate,
            "can_switch_swipe": not reason and len(msg["swipes"]) > 1,
            "can_delete": not reason,
            "reason": reason,
        }


class SessionRepository:
    def __init__(self, db: TavernDB, *, on_branch_switch: Optional[Callable[[str], Any]] = None,
                 on_delete: Optional[Callable[[str], Any]] = None,
                 active_character: Callable[[], str] | None = None) -> None:
        self.db = db
        self._active_character = active_character
        # Invalidate the old turn before another writer can reserve a turn on the new branch.
        self._on_branch_switch = on_branch_switch
        self._on_delete = on_delete
        with db.connect() as conn:
            recover_active_branches(conn)

    def list_sessions(self, character_id: Optional[str] = None, *, trash: bool = False) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.*,
                       COALESCE((SELECT substr(w.display_text,1,30) FROM messages m
                                 JOIN swipes w ON w.id={VISIBLE_SWIPE_ID}
                                 WHERE m.session_id=s.id AND m.branch_id=s.active_branch_id
                                   AND m.is_hidden=0 AND m.role IN ('user','assistant') AND w.display_text!=''
                                 ORDER BY m.seq DESC LIMIT 1), '') AS last_message_preview,
                       (SELECT COUNT(*) FROM messages m
                        WHERE m.session_id = s.id AND m.branch_id = s.active_branch_id AND m.is_hidden = 0) AS message_count,
                       (SELECT COUNT(*) FROM branches b WHERE b.session_id = s.id) AS branch_count
                FROM sessions s
                WHERE (? IS NULL OR s.character_id = ?) AND (s.library_state='trash') = ?
                ORDER BY s.updated_at DESC
                """, (character_id, character_id, trash),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_branches_enriched(self, session_id: str) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT b.*,
                       (SELECT COUNT(*) FROM messages m
                        WHERE m.session_id = b.session_id AND m.branch_id = b.id AND m.is_hidden = 0) AS message_count,
                       (SELECT m2.seq FROM messages m2 WHERE m2.id = b.fork_message_id LIMIT 1) AS fork_message_seq
                FROM branches b
                WHERE b.session_id = ?
                ORDER BY b.created_at ASC
                """,
                (session_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ? AND library_state!='trash'", (session_id,)).fetchone()
            return dict(row) if row else None

    def primary_sessions(self) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id,active_branch_id FROM sessions WHERE is_primary_companion=1 AND is_test_session=0")
            return [dict(row) for row in rows]

    def get_session_detail(self, session_id: str, branch_id: Optional[str] = None,
                           *, history_cursor: str | None = None) -> Optional[Dict[str, Any]]:
        """整段读取使用固定次数查询。增量请求再核对一次历史版本。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            sess = conn.execute("SELECT * FROM sessions WHERE id = ? AND library_state!='trash'", (session_id,)).fetchone()
            if not sess:
                return None

            branches = [
                dict(b)
                for b in conn.execute(
                    """
                    SELECT b.*,
                           (SELECT COUNT(*) FROM messages m
                            WHERE m.session_id = b.session_id AND m.branch_id = b.id AND m.is_hidden = 0) AS message_count,
                           (SELECT m2.seq FROM messages m2 WHERE m2.id = b.fork_message_id LIMIT 1) AS fork_message_seq
                    FROM branches b WHERE b.session_id = ? ORDER BY b.created_at ASC
                    """,
                    (session_id,),
                ).fetchall()
            ]
            target_br = str(sess["active_branch_id"]) if branch_id is None else branch_id
            branch = next((b for b in branches if b["id"] == target_br), None)
            if branch is None:
                return None
            # Bind a fixed number of parameters. Long histories can exceed SQLite's
            # variable limit when every message or swipe has its own placeholder.
            history = {} if history_cursor is None else history_range(
                conn, target_br, history_cursor, self.db.maintenance.restore_revision,
            )
            timeline = (session_id, target_br, history.get("history_from_seq", -(1 << 63)))
            messages = list(_rows(conn.execute(
                """
                SELECT id, session_id, branch_id, seq, role, source, active_swipe_index, is_hidden, created_at, updated_at
                FROM messages WHERE session_id = ? AND branch_id = ? AND seq >= ? ORDER BY seq
                """, timeline,
            )))
            swipes_by_message = {}
            for message in messages:
                swipes_by_message[message["id"]] = message["swipes"] = []

            segments_by_swipe = {}
            for swipe in _rows(conn.execute(
                """
                SELECT w.* FROM messages m JOIN swipes w ON w.message_id = m.id
                WHERE m.session_id = ? AND m.branch_id = ? AND m.seq >= ? AND w.reply_status!='regenerating'
                """, timeline,
            )):
                swipe.pop("playback_pending_json", None)
                status = swipe.get("reply_status") or ""
                if status and ":" in status:
                    kind, _, code = status.partition(":")
                    if kind in ("failed", "interrupted", "retry_failed"):
                        from backend.llm.failures import reply_failure_notice
                        swipe["reply_status"] = kind
                        swipe["reply_notice"] = reply_failure_notice(code)
                if swipe.get("reply_status") not in ("stopped", "interrupted", "failed", "retry_failed"):
                    swipe.pop("reply_status", None)
                raw = swipe.get("attachments_json")
                try:
                    swipe["attachments"] = json.loads(raw) if raw and raw != "[]" else []
                except (ValueError, TypeError, RecursionError):
                    swipe["attachments"] = []
                swipes_by_message[swipe["message_id"]].append(swipe)
                segments_by_swipe[swipe["id"]] = swipe["segments"] = []

            _message_capabilities(conn, sess, branch, messages,
                                  self._active_character() if self._active_character else None)
            for segment in _rows(conn.execute(
                """
                SELECT a.* FROM messages m JOIN swipes w ON w.message_id = m.id
                JOIN speech_segments a ON a.swipe_id = w.id
                WHERE m.session_id = ? AND m.branch_id = ? AND m.seq >= ? AND w.reply_status!='regenerating'
                  AND NOT EXISTS (
                      SELECT 1 FROM speech_segments newer
                      WHERE newer.swipe_id = a.swipe_id AND newer.seg_idx = a.seg_idx
                        AND newer.revision > a.revision
                  )
                """, timeline,
            )):
                rel_name = Path(str(segment["audio_rel_path"])).name
                segment["audio_url"] = f"/api/audio/{rel_name}" if rel_name else ""
                segments_by_swipe[segment["swipe_id"]].append(segment)

        for swipes in swipes_by_message.values():
            if len(swipes) > 1:
                swipes.sort(key=lambda s: s["swipe_index"])
        for segments in segments_by_swipe.values():
            if len(segments) > 1:
                segments.sort(key=lambda s: s["seg_idx"])
        return {
            "session": dict(sess),
            "active_branch_id": target_br,
            "branches": branches,
            "messages": messages,
            **history,
        }

    def preview_branch(self, session_id: str, branch_id: str) -> Optional[dict]:
        """预览末尾六条。历史接口计入隐藏消息，分支列表的可见消息数另算。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            timeline = (session_id, branch_id)
            if not conn.execute(
                "SELECT 1 FROM branches b JOIN sessions s ON s.id = b.session_id "
                "WHERE b.session_id=? AND b.id=? AND s.library_state!='trash'",
                timeline,
            ).fetchone():
                return None
            count = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id=? AND branch_id=?", timeline,
            ).fetchone()[0]
            recent = []
            # Match the stored key, falling back to the first visible version as in the UI.
            for row in conn.execute(
                """
                WITH tail AS (
                    SELECT id, seq, rowid AS position, role, active_swipe_index FROM messages
                    WHERE session_id=? AND branch_id=? ORDER BY seq DESC, rowid DESC LIMIT 6
                )
                SELECT t.id, t.seq, t.role, t.active_swipe_index, w.swipe_index, w.display_text
                FROM tail t LEFT JOIN swipes w ON w.message_id=t.id AND w.reply_status!='regenerating'
                ORDER BY t.seq, t.position, w.swipe_index
                """, timeline,
            ):
                mid = row["id"]
                first = not recent or recent[-1]["id"] != mid
                if first:
                    recent.append({"id": mid, "seq": row["seq"], "role": row["role"], "display_text": ""})
                if first or row["swipe_index"] == row["active_swipe_index"]:
                    recent[-1]["display_text"] = str(row["display_text"] or "")[:160]
        return {"branch_id": branch_id, "message_count": count, "recent": recent}

    def update_session(self, session_id: str, updates: Dict[str, Any]) -> bool:
        if not updates:
            return self.get_session(session_id) is not None
        allowed = {
            "title", "persona_id", "preset_id", "profile_id", "author_note",
            "author_note_depth", "author_note_role", "active_branch_id", "is_test_session",
        }
        clean_updates = {k: v for k, v in updates.items() if k in allowed}
        if not clean_updates:
            return self.get_session(session_id) is not None
        if clean_updates.get("is_test_session"):
            clean_updates["is_primary_companion"] = 0
        clean_updates["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in clean_updates.keys())
        vals = list(clean_updates.values()) + [session_id]
        with self.db.connect() as conn:
            if "active_branch_id" in clean_updates or "is_test_session" in clean_updates:
                conn.execute("BEGIN IMMEDIATE")
            if clean_updates.get("is_test_session"):
                detach_primary_recall(conn, session_id, clean_updates["updated_at"])
            if "active_branch_id" in clean_updates:
                require_writable_branch(conn, session_id, clean_updates["active_branch_id"])
                active = conn.execute("SELECT active_branch_id FROM sessions WHERE id=?", (session_id,)).fetchone()
                if active and active[0] != clean_updates["active_branch_id"]:
                    require_branch_change_allowed(conn, session_id)
            if "is_test_session" in clean_updates and conn.execute(
                "SELECT 1 FROM sessions WHERE id=? AND library_state='archived'", (session_id,)
            ).fetchone():
                raise LibraryConflict("请先解除归档，再更改对话类型。")
            row = conn.execute(f"UPDATE sessions SET {cols} WHERE id = ? AND library_state!='trash' RETURNING character_id", vals).fetchone()
            if row and "is_test_session" in clean_updates:
                resolve_primary_in(conn, row["character_id"])
            if row and "active_branch_id" in clean_updates and self._on_branch_switch:
                self._on_branch_switch(session_id)
        if row and "is_test_session" in clean_updates:
            self.db.maintenance.invalidate_memory(row["character_id"])
        return row is not None

    def touch_interaction(self, session_id: str, *, connection: sqlite3.Connection | None = None) -> None:
        if connection is None:
            with self.db.connect() as conn:
                self.touch_interaction(session_id, connection=conn)
            return
        now = utc_now_iso()
        connection.execute(
            "UPDATE sessions SET last_interaction_at = ?, updated_at = ? WHERE id = ?",
            (now, now, session_id),
        )

    def delete_session(self, session_id: str) -> bool:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM sessions WHERE id=? AND library_state='archived'", (session_id,)).fetchone():
                raise LibraryConflict("这条对话已归档，请先解除归档再清理。")
            detach_primary_recall(conn, session_id, utc_now_iso())
            row = conn.execute("DELETE FROM sessions WHERE id = ? AND library_state!='trash' RETURNING character_id,is_primary_companion",
                               (session_id,)).fetchone()
            if row:
                conn.execute("DELETE FROM memory_capsules_fts WHERE session_id = ?", (session_id,))
                resolve_primary_in(conn, row["character_id"])
                if self._on_delete:
                    self._on_delete(session_id)
        if row and row["is_primary_companion"]:
            self.db.maintenance.invalidate_memory(row["character_id"])
        return row is not None

    def change_library(self, character_id: str, ids: list[str], action: str, *, current: Callable[[], bool]) -> int:
        """Only move the selected trials. A stale selection rolls back the entire change."""
        source, target = {
            "recycle": ("active", "trash"), "restore": ("trash", "active"),
            "unarchive": ("archived", "active"), "purge": ("trash", None),
        }[action]
        if not ids or len(ids) != len(set(ids)):
            raise LibraryConflict("请重新选择对话。")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for sid in ids:
                row = conn.execute("SELECT 1 FROM sessions WHERE character_id=? AND id=? AND library_state=? "
                                   "AND is_test_session=1 AND is_primary_companion=0", (character_id, sid, source)).fetchone()
                if not row:
                    raise LibraryConflict("对话归属或状态已变更，请刷新后重新选择。")
            if not current():
                raise LibraryConflict("角色已切换，请重新打开对话管理。")
            if action == "recycle":
                count = conn.execute("SELECT COUNT(*) FROM sessions WHERE character_id=? AND library_state!='trash'",
                                     (character_id,)).fetchone()[0]
                if len(ids) >= count:
                    raise LibraryConflict("请为当前角色保留至少一个对话。")
            for sid in ids:
                if target is None:
                    conn.execute("DELETE FROM memory_capsules_fts WHERE session_id=?", (sid,))
                    conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
                else:
                    conn.execute("UPDATE sessions SET library_state=? WHERE id=?", (target, sid))
            if action in ("recycle", "purge") and self._on_delete:
                for sid in ids:
                    self._on_delete(sid)
        return len(ids)

    def rename_branch(self, session_id: str, branch_id: str, name: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE branches SET name = ? WHERE id = ? AND session_id = ? "
                "AND EXISTS (SELECT 1 FROM sessions s WHERE s.id=branches.session_id AND s.library_state!='trash')",
                (name.strip(), branch_id, session_id),
            )
            return cur.rowcount > 0

    def delete_branch(self, session_id: str, branch_id: str) -> Optional[str]:
        """删除分支并返回实际活跃分支，保留可续聊的时间线。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute("SELECT active_branch_id FROM sessions WHERE id=? AND library_state!='trash'",
                                   (session_id,)).fetchone()
            if not session:
                raise BranchNotFound("会话不存在")
            rows = conn.execute(
                "SELECT id, is_checkpoint FROM branches WHERE session_id = ? ORDER BY is_checkpoint, created_at, id", (session_id,)
            ).fetchall()
            target = next((b for b in rows if b["id"] == branch_id), None)
            remaining = [b for b in rows if b["id"] != branch_id]
            if not target or not remaining or (not target["is_checkpoint"] and remaining[0]["is_checkpoint"]):
                return None
            active = session["active_branch_id"]
            deleting_active = active == branch_id
            if deleting_active:
                require_branch_change_allowed(conn, session_id)
                active = remaining[0]["id"]
                conn.execute("UPDATE sessions SET active_branch_id = ?, updated_at = ? WHERE id = ?", (active, utc_now_iso(), session_id))
            conn.execute("UPDATE branches SET parent_branch_id = NULL, fork_message_id = NULL "
                         "WHERE session_id = ? AND parent_branch_id = ?", (session_id, branch_id))
            conn.execute(
                "DELETE FROM memory_capsules_fts WHERE capsule_id IN (SELECT id FROM memory_capsules WHERE session_id = ? AND branch_id = ?)",
                (session_id, branch_id),
            )
            conn.execute("DELETE FROM branches WHERE id = ? AND session_id = ?", (branch_id, session_id))
            if deleting_active and self._on_branch_switch:
                self._on_branch_switch(session_id)
            return active

    def fork_branch(
        self,
        session_id: str,
        name: str,
        fork_from_message_id: Optional[str] = None,
        is_checkpoint: bool = False,
        switch_to: bool = True,
        source_branch_id: Optional[str] = None,
    ) -> Optional[str]:
        """从指定楼层分叉或保存检查点，完整克隆 Swipe 附件与事件胶囊向量。"""
        now = utc_now_iso()
        new_branch_id = f"br_{uuid.uuid4().hex[:8]}"

        with self.db.connect() as conn:
            # Limit the extra page cache to this private copy operation.
            conn.execute("PRAGMA cache_size = -8192")
            conn.execute("BEGIN IMMEDIATE")
            sess = conn.execute("SELECT * FROM sessions WHERE id = ? AND library_state!='trash'", (session_id,)).fetchone()
            if not sess:
                return None
            src_branch_id = str(sess["active_branch_id"]) if source_branch_id is None else source_branch_id
            require_branch_change_allowed(conn, session_id)
            if not conn.execute("SELECT 1 FROM branches WHERE id = ? AND session_id = ?",
                                (src_branch_id, session_id)).fetchone():
                raise BranchNotFound("来源分支不存在")

            max_seq = None
            if fork_from_message_id:
                fm = conn.execute(
                    "SELECT seq FROM messages WHERE id = ? AND session_id = ? AND branch_id = ?",
                    (fork_from_message_id, session_id, src_branch_id),
                ).fetchone()
                if not fm:
                    raise KeyError("fork_message_not_found")
                max_seq = int(fm["seq"])

            conn.execute(
                """
                INSERT INTO branches (id, session_id, parent_branch_id, fork_message_id, name, is_checkpoint, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (new_branch_id, session_id, src_branch_id, fork_from_message_id, name, 1 if is_checkpoint else 0, now),
            )

            # Temporary ID maps live only on this transaction's private connection. Keep
            # payloads and old audio revisions in SQLite, and leave playback queues empty.
            # Give each clone a fresh namespace so inserts touch adjacent index pages.
            copy_id = uuid.uuid4().hex[:16]
            conn.execute("CREATE TEMP TABLE fork_messages(source TEXT PRIMARY KEY, target TEXT NOT NULL)")
            conn.execute("CREATE TEMP TABLE fork_swipes(source TEXT PRIMARY KEY, target TEXT NOT NULL)")
            conn.execute(
                """
                INSERT INTO fork_messages
                SELECT id, 'msg_' || ? || printf('%06x', row_number() OVER (ORDER BY seq, rowid)) FROM messages
                WHERE session_id=? AND branch_id=? AND (? IS NULL OR seq <= ?) ORDER BY seq
                """,
                (copy_id, session_id, src_branch_id, max_seq, max_seq),
            )
            conn.execute(
                """
                INSERT INTO messages
                    (id, session_id, branch_id, seq, role, source, active_swipe_index, is_hidden, created_at, updated_at)
                SELECT fm.target, m.session_id, ?, m.seq, m.role, m.source, m.active_swipe_index, m.is_hidden, m.created_at, ?
                FROM fork_messages fm JOIN messages m ON m.id = fm.source ORDER BY fm.rowid
                """,
                (new_branch_id, now),
            )
            conn.execute(
                """
                INSERT INTO fork_swipes
                SELECT w.id, 'swp_' || ? || printf('%06x', row_number() OVER ())
                FROM fork_messages fm JOIN swipes w ON w.message_id = fm.source
                WHERE w.reply_status!='regenerating'
                """, (copy_id,),
            )
            conn.execute(
                """
                INSERT INTO swipes
                    (id, message_id, swipe_index, thought_text, raw_content, display_text, attachments_json,
                     prompt_tokens, cached_tokens, completion_tokens, model_id, created_at, reply_status)
                SELECT fw.target, fm.target, w.swipe_index, w.thought_text, w.raw_content, w.display_text,
                       COALESCE(NULLIF(w.attachments_json, ''), '[]'), w.prompt_tokens, w.cached_tokens,
                       w.completion_tokens, w.model_id, w.created_at, w.reply_status
                FROM fork_swipes fw JOIN swipes w ON w.id = fw.source
                JOIN fork_messages fm ON fm.source = w.message_id
                """
            )
            conn.execute(
                """
                INSERT INTO speech_segments
                    (id, swipe_id, seg_idx, revision, display_text, tts_text, emotion_id, intent, speed,
                     pause_after_ms, target_dbfs, audio_rel_path, duration_ms, seed, created_at)
                SELECT 'seg_' || fw.target || '_' || a.seg_idx || '_' || a.revision,
                       fw.target, a.seg_idx, a.revision, a.display_text, a.tts_text, a.emotion_id,
                       a.intent, a.speed, a.pause_after_ms, a.target_dbfs, a.audio_rel_path, a.duration_ms,
                       a.seed, a.created_at
                FROM fork_swipes fw JOIN speech_segments a ON a.swipe_id = fw.source
                """
            )

            caps = conn.execute(
                """
                SELECT c.*, COALESCE(fm.target, 'manual') AS new_leaf
                FROM memory_capsules c LEFT JOIN fork_messages fm ON fm.source = c.leaf_msg_id
                WHERE c.session_id = ? AND c.branch_id = ? AND (? IS NULL OR c.end_seq <= ?)
                """,
                (session_id, src_branch_id, max_seq, max_seq),
            ).fetchall()
            for cap in caps:
                new_cid = f"cap_{uuid.uuid4().hex[:12]}"
                new_leaf = cap["new_leaf"]
                conn.execute(
                    """
                    INSERT INTO memory_capsules
                    (id, session_id, branch_id, leaf_msg_id, start_seq, end_seq, summary_text, keywords_json,
                     is_pinned, embedding_blob, embedding_dim, embedding_model, origin, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_cid,
                        session_id,
                        new_branch_id,
                        new_leaf,
                        cap["start_seq"],
                        cap["end_seq"],
                        cap["summary_text"],
                        cap["keywords_json"],
                        cap["is_pinned"],
                        cap["embedding_blob"],
                        cap["embedding_dim"],
                        cap["embedding_model"],
                        cap["origin"],
                        cap["created_at"],
                    ),
                )
                kws = json.loads(cap["keywords_json"] or "[]")
                self.db.upsert_capsule_fts(conn, new_cid, session_id, str(cap["summary_text"]), kws)

            if switch_to and not is_checkpoint:
                conn.execute("UPDATE sessions SET active_branch_id = ?, updated_at = ? WHERE id = ?", (new_branch_id, now, session_id))
                if self._on_branch_switch:
                    self._on_branch_switch(session_id)

        return new_branch_id
