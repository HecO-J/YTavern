"""Guard changes to the active companion timeline inside the caller's write transaction."""
import sqlite3

from backend.storage.db import utc_now_iso


class PrimaryTimelineConflict(ValueError):
    pass


def require_branch_change_allowed(conn: sqlite3.Connection, session_id: str) -> None:
    primary = conn.execute("SELECT 1 FROM sessions WHERE id=? AND is_primary_companion=1 AND is_test_session=0",
                           (session_id,)).fetchone()
    if primary:
        raise PrimaryTimelineConflict("主线只有一条时间线。试聊会话可以分支，每日快照可以回滚。")


def require_latest_round(conn: sqlite3.Connection, message, *, withdrawing=False) -> None:
    session, branch, seq = message["session_id"], message["branch_id"], message["seq"]
    scope = conn.execute("""
        SELECT s.character_id,s.active_branch_id,
               MAX(COALESCE(r.last_settled_seq,-1),COALESCE(r.last_extracted_seq,-1),
                   COALESCE(r.rewind_floor_seq,-1)) AS protected_seq
        FROM sessions s LEFT JOIN rolling_context_state r ON s.character_id=r.character_id
            AND r.primary_session_id IN ('',s.id) AND r.primary_branch_id IN ('',s.active_branch_id)
        WHERE s.id=? AND s.is_primary_companion=1 AND s.is_test_session=0
    """, (session,)).fetchone()
    if scope is None:
        return
    tail = conn.execute("SELECT seq,role,source FROM messages WHERE session_id=? AND branch_id=? "
                        "ORDER BY seq DESC LIMIT 2", (session, branch)).fetchall()
    start = tail[0]["seq"]
    if (len(tail) == 2 and tail[0]["role"] == "assistant" and tail[0]["source"] == "chat"
            and tail[1]["role"] == "user" and tail[1]["seq"] + 1 == start):
        start = tail[1]["seq"]
    if branch != scope["active_branch_id"] or seq < start or seq <= scope["protected_seq"]:
        raise PrimaryTimelineConflict("主线仅允许更改最新一轮尚未整理的对话。试聊可以自由编辑，"
                                      "回滚主线请使用每日快照。")
    if withdrawing:
        # Deleting both messages must not turn the preceding round into another undo.
        conn.execute("""
            INSERT INTO rolling_context_state(character_id,primary_session_id,primary_branch_id,rewind_floor_seq,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(character_id) DO UPDATE
            SET rewind_floor_seq=MAX(rewind_floor_seq,excluded.rewind_floor_seq)
        """, (scope["character_id"], session, branch, start-1, utc_now_iso()))
