# -*- coding: utf-8 -*-
"""消息楼层、Swipe 版本与语音分句仓储（含删楼级联清理失效记忆胶囊）。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from backend.storage.repositories.playback import has_pending_playback, settle_disconnected, update_playback
from backend.storage.db import TavernDB, utc_now_iso
from backend.storage.history import VISIBLE_SWIPE_ID, visible_swipe
from backend.storage.repositories.primary_timeline import require_latest_round
from backend.storage.repositories.promise_delivery import invalidate_fast_reminder, resolve_on_reply
from backend.storage.repositories.session_repo import LibraryConflict, require_writable_branch


def _select_swipe(conn: sqlite3.Connection, msg: sqlite3.Row, target: int, now: str) -> None:
    conn.execute("UPDATE messages SET active_swipe_index = ?, updated_at = ? WHERE id = ?", (target, now, msg["id"]))
    if int(msg["seq"]) == 0:
        conn.execute("UPDATE sessions SET greeting_index = ?, updated_at = ? WHERE id = ?", (target, now, msg["session_id"]))


def _invalidate_archives(conn: sqlite3.Connection, msg: sqlite3.Row, *, truncate: bool = False) -> None:
    where = "session_id = ? AND branch_id = ? AND origin = 'archive' AND end_seq >= ?"
    params = (msg["session_id"], msg["branch_id"], msg["seq"])
    if not truncate:
        where += " AND start_seq <= ?"
        params += (msg["seq"],)
    conn.execute(f"DELETE FROM memory_capsules_fts WHERE capsule_id IN (SELECT id FROM memory_capsules WHERE {where})",
                 params)
    conn.execute(f"DELETE FROM memory_capsules WHERE {where}", params)


class MessageRepository:
    def __init__(self, db: TavernDB, *, on_change: Optional[Callable[[str, str], Any]] = None) -> None:
        self.db = db
        # Revoke the old producer under the same writer lock as the user's edit.
        self._on_change = on_change

    @contextmanager
    def write_transaction(self, connection: Optional[sqlite3.Connection] = None) -> Iterator[sqlite3.Connection]:
        if connection is not None:
            yield connection
            return
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute(
                f"""SELECT m.*, s.display_text AS active_text FROM messages m
                   LEFT JOIN swipes s ON s.id={VISIBLE_SWIPE_ID}
                   WHERE m.id = ?""", (message_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_max_seq(self, session_id: str, branch_id: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) AS mx FROM messages WHERE session_id = ? AND branch_id = ?",
                (session_id, branch_id),
            ).fetchone()
            return int(row["mx"]) if row else -1

    def create_turn_messages(
        self,
        session_id: str,
        branch_id: str,
        user_text: str,
        attachments: List[Dict[str, Any]],
        model_id: str,
        *,
        connection: Optional[sqlite3.Connection] = None,
    ) -> Tuple[str, str, str]:
        """原子写入用户楼层与助手占位楼层，返回 (user_msg_id, assist_msg_id, assist_swipe_id)。"""
        now = utc_now_iso()
        user_msg_id = f"msg_{uuid.uuid4().hex[:10]}"
        user_sw_id = f"swp_{uuid.uuid4().hex[:10]}"
        assist_msg_id = f"msg_{uuid.uuid4().hex[:10]}"
        assist_sw_id = f"swp_{uuid.uuid4().hex[:10]}"
        att_json = json.dumps(attachments, ensure_ascii=False)

        with self.write_transaction(connection) as conn:
            require_writable_branch(conn, session_id, branch_id)
            if user_text.strip() or attachments:
                resolve_on_reply(conn, session_id, branch_id, now, user_text)
            conn.execute("UPDATE sessions SET last_user_interaction_at = ? WHERE id = ?", (now, session_id))
            mx_row = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) AS mx FROM messages WHERE session_id = ? AND branch_id = ?",
                (session_id, branch_id),
            ).fetchone()
            next_seq = (int(mx_row["mx"]) if mx_row else -1) + 1

            conn.execute(
                """
                INSERT INTO messages (id, session_id, branch_id, seq, role, active_swipe_index, is_hidden, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'user', 0, 0, ?, ?)
                """,
                (user_msg_id, session_id, branch_id, next_seq, now, now),
            )
            conn.execute(
                """
                INSERT INTO swipes (id, message_id, swipe_index, thought_text, raw_content, display_text, attachments_json, created_at)
                VALUES (?, ?, 0, '', ?, ?, ?, ?)
                """,
                (user_sw_id, user_msg_id, user_text, user_text, att_json, now),
            )
            conn.execute(
                """
                INSERT INTO messages (id, session_id, branch_id, seq, role, active_swipe_index, is_hidden, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'assistant', 0, 0, ?, ?)
                """,
                (assist_msg_id, session_id, branch_id, next_seq + 1, now, now),
            )
            conn.execute(
                """
                INSERT INTO swipes (id, message_id, swipe_index, thought_text, raw_content, display_text, model_id, created_at)
                VALUES (?, ?, 0, '', '', '', ?, ?)
                """,
                (assist_sw_id, assist_msg_id, model_id, now),
            )
            if user_text.strip():
                conn.execute("INSERT INTO pending_reminder_capture(assistant_id,source_id) VALUES(?,?)",
                             (assist_msg_id, user_msg_id))
        return user_msg_id, assist_msg_id, assist_sw_id

    def unanswered_count(self, session_id: str, branch_id: str, *, connection: Optional[sqlite3.Connection] = None) -> int:
        with (self.db.connect() if connection is None else nullcontext(connection)) as conn:
            return conn.execute(
                """SELECT COUNT(*) FROM messages WHERE session_id = ? AND branch_id = ?
                   AND source IN ('proactive', 'screen_watch') AND seq > (
                       SELECT COALESCE(MAX(seq), -1) FROM messages
                       WHERE session_id = ? AND branch_id = ? AND role = 'user'
                   )""", (session_id, branch_id, session_id, branch_id),
            ).fetchone()[0]

    def awaiting_proactive_reply(self, conn: sqlite3.Connection, session_id: str, branch_id: str) -> bool:
        # The delivery remains unanswered even after its bubble and reminder have both been removed.
        waiting = conn.execute("SELECT 1 FROM sessions WHERE id=? AND active_branch_id=? AND awaiting_proactive_reply=1",
                               (session_id, branch_id)).fetchone()
        return bool(waiting or self.unanswered_count(session_id, branch_id, connection=conn))

    def create_proactive_assistant_message(self, session_id: str, branch_id: str, source: str,
                                          message_id: str = "", swipe_id: str = "", *,
                                          connection: Optional[sqlite3.Connection] = None) -> tuple[str, str]:
        message_id = message_id or f"msg_{uuid.uuid4().hex[:10]}"
        swipe_id = swipe_id or f"swp_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        with self.write_transaction(connection) as conn:
            require_writable_branch(conn, session_id, branch_id)
            conn.execute(
                """INSERT INTO messages (id, session_id, branch_id, seq, role, source, created_at, updated_at)
                   SELECT ?, ?, ?, COALESCE(MAX(seq), -1) + 1, 'assistant', ?, ?, ? FROM messages
                   WHERE session_id = ? AND branch_id = ?""",
                (message_id, session_id, branch_id, source, now, now, session_id, branch_id),
            )
            conn.execute("INSERT INTO swipes (id, message_id, swipe_index, created_at) VALUES (?, ?, 0, ?)",
                         (swipe_id, message_id, now))
        return message_id, swipe_id

    def add_swipe_placeholder(self, message_id: str, model_id: str, *, stage: bool = False,
                              connection: Optional[sqlite3.Connection] = None) -> Tuple[str, int]:
        """重抽先写入不可选的候选版本，成功提交后才替换原回复。"""
        now = utc_now_iso()
        swipe_id = f"swp_{uuid.uuid4().hex[:10]}"
        with self.write_transaction(connection) as conn:
            msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not msg:
                raise KeyError("消息不存在")
            require_writable_branch(conn, msg["session_id"], msg["branch_id"])
            require_latest_round(conn, msg)
            if stage:
                # An earlier producer may have been cancelled or the app may
                # have exited mid-stream. Never remove a saved or audible reply.
                conn.execute("""DELETE FROM swipes WHERE message_id=? AND reply_status='regenerating'
                    AND display_text='' AND raw_content='' AND playback_pending_json=''""", (message_id,))
                # A retry after an empty failure fills that same position. Give
                # it a fresh identity so late packets cannot modify this turn.
                replaced = conn.execute("""DELETE FROM swipes
                    WHERE message_id=? AND swipe_index=? AND raw_content='' AND display_text=''
                      AND thought_text='' AND playback_pending_json='' AND attachments_json IN ('[]','')
                      AND NOT EXISTS (SELECT 1 FROM speech_segments WHERE swipe_id=swipes.id)""",
                    (message_id, msg["active_swipe_index"]))
                if replaced.rowcount:
                    # Receipts cascade on DELETE only. A retry starts with clean usage and status.
                    conn.execute("""INSERT INTO swipes(id,message_id,swipe_index,model_id,created_at)
                                    VALUES(?,?,?,?,?)""",
                                 (swipe_id, message_id, msg["active_swipe_index"], model_id, now))
                    return swipe_id, msg["active_swipe_index"]
            else:
                _invalidate_archives(conn, msg)
            cnt_row = conn.execute(
                "SELECT COALESCE(MAX(swipe_index), -1) + 1 AS next_idx FROM swipes WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            next_idx = int(cnt_row["next_idx"]) if cnt_row else 0
            conn.execute(
                """
                INSERT INTO swipes (id, message_id, swipe_index, thought_text, raw_content, display_text, model_id, created_at, reply_status)
                VALUES (?, ?, ?, '', '', '', ?, ?, ?)
                """,
                (swipe_id, message_id, next_idx, model_id, now, "regenerating" if stage else ""),
            )
            if not stage:
                conn.execute(
                    "UPDATE messages SET active_swipe_index = ?, updated_at = ? WHERE id = ?",
                    (next_idx, now, message_id),
                )
        return swipe_id, next_idx

    @staticmethod
    def record_reply_failure(conn: sqlite3.Connection, swipe_id: str, code: str) -> str | None:
        """Keep only a local failure category and return the retry target, never provider text."""
        row = conn.execute("""
            SELECT active.id,attempt.display_text FROM swipes attempt JOIN messages m ON m.id=attempt.message_id
            JOIN swipes active ON active.message_id=m.id AND active.swipe_index=m.active_swipe_index
            WHERE attempt.id=?
        """, (swipe_id,)).fetchone()
        if not row:
            return None
        if row["display_text"]:
            conn.execute("UPDATE swipes SET reply_status=? WHERE id=?", ("interrupted:" + code, swipe_id))
        if row["id"] != swipe_id:
            conn.execute("DELETE FROM swipes WHERE id=? AND reply_status='regenerating'", (swipe_id,))
            conn.execute("""UPDATE swipes SET reply_status=? WHERE id=?
                            AND (reply_status='' OR reply_status LIKE 'retry_failed:%')""",
                         ("retry_failed:" + code, row["id"]))
        elif not row["display_text"]:
            conn.execute("UPDATE swipes SET reply_status=? WHERE id=?", ("failed:" + code, swipe_id))
        return row["id"]

    def update_swipe_result(
        self,
        swipe_id: str,
        *,
        thought_text: str,
        raw_content: str,
        display_text: str,
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        completion_tokens: int = 0,
        reply_status: str = "",
        should_save: Optional[Callable[[bool], bool]] = None,
        last_voice_segment: Optional[int] = None,
        connection: Optional[sqlite3.Connection] = None,
    ) -> bool:
        with self.write_transaction(connection) as conn:
            msg = conn.execute("""
                SELECT m.*, s.swipe_index, s.raw_content, s.display_text, s.playback_pending_json, s.reply_status FROM swipes s
                JOIN messages m ON m.id = s.message_id WHERE s.id = ?
            """, (swipe_id,)).fetchone()
            if not msg or (should_save and not should_save(bool(msg["playback_pending_json"]))):
                return False
            require_writable_branch(conn, msg["session_id"], msg["branch_id"])
            if msg["reply_status"] == "regenerating" and not display_text.strip():
                conn.execute("DELETE FROM swipes WHERE id=?", (swipe_id,))
                return False
            if msg["reply_status"] == "regenerating" and not reply_status:
                require_latest_round(conn, msg)
                _invalidate_archives(conn, msg)
                conn.execute("""UPDATE swipes SET reply_status='' WHERE message_id=? AND swipe_index=?
                                AND reply_status LIKE 'retry_failed:%'""", (msg["id"], msg["active_swipe_index"]))
                conn.execute("UPDATE messages SET active_swipe_index=?,updated_at=? WHERE id=?",
                             (msg["swipe_index"], utc_now_iso(), msg["id"]))
            elif msg["swipe_index"] == msg["active_swipe_index"] and (raw_content, display_text) != (msg["raw_content"], msg["display_text"]):
                _invalidate_archives(conn, msg)
            conn.execute(
                """
                UPDATE swipes
                SET thought_text = ?, raw_content = ?, display_text = ?,
                    prompt_tokens = ?, cached_tokens = ?, completion_tokens = ?, reply_status = ?
                WHERE id = ?
                """,
                (thought_text, raw_content, display_text, prompt_tokens, cached_tokens, completion_tokens,
                 reply_status, swipe_id),
            )

            if last_voice_segment is not None and msg["playback_pending_json"]:
                pending = json.loads(msg["playback_pending_json"])
                pending["final"] = last_voice_segment
                update_playback(conn, swipe_id, pending)
            if display_text.strip() or raw_content.strip():
                conn.execute("DELETE FROM pending_reminder_capture WHERE assistant_id=?", (msg["id"],))
            return True

    @contextmanager
    def _playback_transaction(self, session_id: str) -> Iterator[sqlite3.Connection]:
        # Recycling may have completed since the route checked the session.
        with self.write_transaction() as conn:
            if not conn.execute("SELECT 1 FROM sessions WHERE id=? AND library_state!='trash'", (session_id,)).fetchone():
                raise ValueError("会话已移除，请刷新后重试。")
            yield conn

    def confirm_playback(self, session_id, message_id, swipe_id, turn, client, completed):
        with self._playback_transaction(session_id) as conn:
            row = conn.execute("""SELECT w.playback_pending_json FROM swipes w JOIN messages m ON m.id=w.message_id
                WHERE w.id=? AND m.id=? AND m.session_id=?""", (swipe_id, message_id, session_id)).fetchone()
            if not row or not row[0]:
                return
            pending = json.loads(row[0])
            if pending["client"] != client or pending["turn"] != turn:
                raise ValueError("播放回执已过期")
            if not conn.execute("SELECT 1 FROM speech_segments WHERE swipe_id=? AND seg_idx=?",
                                (swipe_id, completed)).fetchone():
                raise ValueError("音频段不存在")
            pending["completed"] = max(pending["completed"], completed)
            update_playback(conn, swipe_id, pending)

    def stop_without_cut(self, session_id, abort, current_reply=None):
        with self._playback_transaction(session_id) as conn:
            conn.execute("""UPDATE swipes SET playback_pending_json='' WHERE playback_pending_json<>''
                AND message_id IN (SELECT id FROM messages WHERE session_id=?)""", (session_id,))
            turn, epoch = abort(session_id)
            # The provider can take time to close. Make the visible text durable
            # before the next send takes the writer lock and compiles its prompt.
            # Only fill a blank placeholder. The producer can still finalize the
            # original tags and usage if no later edit or admission supersedes it.
            reply = current_reply(session_id) if turn is not None and current_reply else None
            if (reply and reply.get("turn_id") == turn and not reply.get("track_playback")
                    and reply.get("source") == "chat" and reply.get("display_text", "").strip()):
                pending = conn.execute("""
                    SELECT 1 FROM swipes w JOIN messages m ON m.id=w.message_id
                    WHERE w.id=? AND m.id=? AND m.session_id=? AND m.branch_id=?
                      AND (w.swipe_index=m.active_swipe_index OR w.reply_status='regenerating')
                      AND w.raw_content='' AND w.display_text=''
                      AND w.thought_text='' AND m.role='assistant'
                """, (reply["swipe_id"], reply["message_id"], session_id, reply["branch_id"])).fetchone()
                if pending:
                    text = reply["display_text"].strip()
                    self.update_swipe_result(reply["swipe_id"], connection=conn, raw_content=text,
                                             display_text=text, thought_text=reply.get("thought_text", "").strip(),
                                             reply_status="stopped")
            return turn, epoch

    def close_listener(self, session_id, client, cancel, *, still_disconnected=None, swipe_id=None):
        with self.write_transaction() as conn:
            if still_disconnected is not None and not still_disconnected():
                return []
            return settle_disconnected(conn, session=session_id, client=client, cancel=cancel, swipe_id=swipe_id)

    def truncate_playback(self, session_id: str, message_id: str, swipe_id: str, completed: int,
                          active: Optional[int], ratio: float, cancel: Callable[[str, bool, bool], Tuple[int, int]]) -> Tuple[int, int, str]:
        """Commit the cut while both the runner and the speech writer are excluded."""
        with self._playback_transaction(session_id) as conn:
            msg = conn.execute("""
                SELECT m.*,w.playback_pending_json,w.reply_status FROM messages m JOIN sessions s ON s.id=m.session_id AND s.active_branch_id=m.branch_id
                JOIN swipes w ON w.message_id=m.id AND (w.swipe_index=m.active_swipe_index OR w.reply_status='regenerating')
                WHERE m.session_id=? AND m.id=? AND w.id=? AND m.role='assistant'
                  AND NOT EXISTS (SELECT 1 FROM messages n WHERE n.branch_id=m.branch_id AND n.seq>m.seq)
            """, (session_id, message_id, swipe_id)).fetchone()
            if msg is None:
                session = conn.execute("SELECT active_branch_id FROM sessions WHERE id=?", (session_id,)).fetchone()
                exists = conn.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone()
                if session and not exists and not completed and active is None and ratio == 0:
                    turn, epoch = cancel(session[0], False, True)
                    return turn, epoch, ""
                raise ValueError("播放楼层已切换")
            require_writable_branch(conn, session_id, msg["branch_id"])
            require_latest_round(conn, msg)
            rows = conn.execute("""SELECT seg_idx,display_text FROM speech_segments
                WHERE swipe_id=? ORDER BY seg_idx,revision DESC""", (swipe_id,))
            latest = {}
            for row in rows:
                latest.setdefault(row["seg_idx"], row["display_text"])
            if completed and completed not in latest:
                raise ValueError("播放进度无效")
            if active is not None and (active <= completed or (active not in latest and ratio > 0)):
                raise ValueError("当前播放段无效")
            text = "".join(line for idx, line in latest.items() if idx <= completed)
            if active in latest and ratio >= .35:
                line = latest[active]
                text += line[:int(len(line) * ratio)] + "…"
            turn, epoch = cancel(msg["branch_id"], bool(msg["playback_pending_json"]), False)
            conn.execute("UPDATE swipes SET raw_content=?,display_text=?,thought_text='',playback_pending_json='' WHERE id=?", (text, text, swipe_id))
            conn.execute("DELETE FROM speech_segments WHERE swipe_id=? AND seg_idx>?", (swipe_id, completed))
            if msg["reply_status"] == "regenerating":
                if text:
                    conn.execute("UPDATE swipes SET reply_status='stopped' WHERE id=?", (swipe_id,))
                else:
                    conn.execute("DELETE FROM swipes WHERE id=?", (swipe_id,))
            else:
                _invalidate_archives(conn, msg)
            return turn, epoch, text

    def switch_swipe(self, message_id: str, *, swipe_index: Optional[int] = None, delta: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not msg:
                return None
            require_writable_branch(conn, msg["session_id"], msg["branch_id"])
            require_latest_round(conn, msg)
            indices = [row[0] for row in conn.execute(
                "SELECT swipe_index FROM swipes WHERE message_id = ? AND reply_status!='regenerating' "
                "ORDER BY swipe_index", (message_id,))]
            if not indices:
                raise ValueError("无可用版本")
            total = len(indices)
            cur_idx = int(msg["active_swipe_index"])
            # Stored keys can have gaps. Step by visible position, but persist the real key.
            if swipe_index is not None:
                target = swipe_index if swipe_index in indices else indices[swipe_index % total]
            else:
                position = indices.index(cur_idx) if cur_idx in indices else 0
                target = indices[(position + (delta or 0)) % total]
            if target != cur_idx:
                if msg["role"] == "user":
                    invalidate_fast_reminder(conn, message_id)
                _invalidate_archives(conn, msg)
            _select_swipe(conn, msg, target, utc_now_iso())
            if self._on_change:
                self._on_change(msg["session_id"], msg["branch_id"])
            return {"session_id": str(msg["session_id"]), "branch_id": str(msg["branch_id"]),
                    "active_swipe_index": target, "total_swipes": total}

    def patch_message(
        self,
        message_id: str,
        *,
        raw_content: Optional[str] = None,
        thought_text: Optional[str] = None,
        is_hidden: Optional[bool] = None,
        expected_swipe_id: Optional[str] = None,
        expected_text: Optional[str] = None,
        expected_thought: Optional[str] = None,
        strip_fn: Optional[Callable[[str], str]] = None,
    ) -> Optional[str]:
        """更新消息可见性或文本，返回 session_id（不存在返回 None）。"""
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not msg:
                return None
            require_writable_branch(conn, msg["session_id"], msg["branch_id"])
            require_latest_round(conn, msg)
            changed = is_hidden is not None and bool(msg["is_hidden"]) != is_hidden
            if is_hidden is not None:
                conn.execute("UPDATE messages SET is_hidden = ?, updated_at = ? WHERE id = ?", (1 if is_hidden else 0, now, message_id))
            if raw_content is not None or thought_text is not None:
                # Older clients could store a missing key. Edit the first visible version
                # in that case, matching the one displayed in the conversation.
                sw = visible_swipe(conn, message_id)
                if not sw:
                    raise LibraryConflict("没有可编辑的版本，请刷新后重试")
                # Match exactly what the editor opened, including legacy display-only replies.
                if ((expected_swipe_id is not None and expected_swipe_id != sw["id"]) or
                        (expected_text is not None and expected_text != (sw["raw_content"] or sw["display_text"] or "")) or
                        (expected_thought is not None and expected_thought != (sw["thought_text"] or ""))):
                    raise LibraryConflict("消息版本或内容已变化，请先复制草稿，再重新打开编辑。")
                if sw["swipe_index"] != msg["active_swipe_index"]:
                    _select_swipe(conn, msg, sw["swipe_index"], now)
                    changed = True
                new_raw = raw_content if raw_content is not None else str(sw["raw_content"])
                raw_changed = raw_content is not None and new_raw != str(sw["raw_content"])
                disp = (strip_fn(new_raw) if strip_fn else new_raw) if raw_changed else str(sw["display_text"])
                new_thought = thought_text if thought_text is not None else str(sw["thought_text"])
                conn.execute(
                    "UPDATE swipes SET raw_content = ?, display_text = ?, thought_text = ? WHERE id = ?",
                    (new_raw, disp, new_thought, sw["id"]),
                )
                if raw_changed:
                    changed = True
                    if msg["role"] == "assistant":
                        conn.execute("DELETE FROM pending_reminder_capture WHERE assistant_id=?", (message_id,))
                    conn.execute("UPDATE swipes SET playback_pending_json='',reply_status='' WHERE id=?", (sw["id"],))
                    conn.execute("DELETE FROM speech_segments WHERE swipe_id = ?", (sw["id"],))
            if changed:
                if msg["role"] == "user":
                    invalidate_fast_reminder(conn, message_id)
                _invalidate_archives(conn, msg)
            if self._on_change and any(value is not None for value in (raw_content, thought_text, is_hidden)):
                self._on_change(msg["session_id"], msg["branch_id"])
            return str(msg["session_id"])

    def delete_message(self, message_id: str, truncate_after: bool = False) -> Optional[Tuple[str, str]]:
        """删除单条或截断后续楼层，并同步清理越界或失效的事件胶囊与 FTS 索引。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not msg:
                return None
            sid = str(msg["session_id"])
            bid = str(msg["branch_id"])
            require_writable_branch(conn, sid, bid)
            require_latest_round(conn, msg, withdrawing=True)

            if truncate_after:
                where, params = "session_id = ? AND branch_id = ? AND seq >= ?", (sid, bid, msg["seq"])
            else:
                where, params = "id = ?", (message_id,)
            removed = f"SELECT id FROM messages WHERE {where}"
            conn.execute(f"UPDATE branches SET fork_message_id = NULL WHERE session_id = ? AND fork_message_id IN ({removed})",
                         (sid, *params))
            conn.execute(f"UPDATE memory_capsules SET leaf_msg_id = 'manual' WHERE origin = 'manual' "
                         f"AND branch_id = ? AND leaf_msg_id IN ({removed})", (bid, *params))
            _invalidate_archives(conn, msg, truncate=truncate_after)
            for source in conn.execute(f"{removed} AND role='user'", params):
                invalidate_fast_reminder(conn, source["id"])
            conn.execute(f"DELETE FROM messages WHERE {where}", params)
            if self._on_change:
                self._on_change(sid, bid)
            return sid, bid

    def list_greeting_swipes(self, session_id: str, branch_id: str) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, active_swipe_index FROM messages WHERE session_id = ? AND branch_id = ? AND seq = 0",
                (session_id, branch_id),
            ).fetchone()
            if not row:
                return []
            swipes = conn.execute(
                "SELECT id, swipe_index, display_text FROM swipes WHERE message_id = ? ORDER BY swipe_index ASC",
                (row["id"],),
            ).fetchall()
            return [dict(s) for s in swipes]
