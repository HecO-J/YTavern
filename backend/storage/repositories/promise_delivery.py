"""Delivery and reply transitions for the active companion's reminders."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from backend.storage.repositories.library_schema import library_revision


# Character-wide reminders may omit a source. An explicit source must still exist on its owner's timeline.
_SESSION_OWNS_PROMISE = """
    open_promises.session_id IN ('',s.id) AND (open_promises.source_msg_id='' OR EXISTS (
        SELECT 1 FROM messages m WHERE m.id=open_promises.source_msg_id
        AND m.session_id=s.id AND m.branch_id=s.active_branch_id
    ))
"""
PRIMARY_PROMISE_OWNER = f"""
    EXISTS (SELECT 1 FROM sessions s WHERE s.id=:session AND s.active_branch_id=:branch
            AND s.character_id=open_promises.character_id AND s.is_primary_companion=1 AND s.is_test_session=0
            AND {_SESSION_OWNS_PROMISE})
"""
PRIMARY_PROMISE_SCOPE = PRIMARY_PROMISE_OWNER + """
    AND NOT EXISTS (SELECT 1 FROM memory_control mc WHERE mc.character_id=open_promises.character_id
                    AND mc.kind='promise' AND mc.record_id=open_promises.id AND mc.disabled=1)
"""
_DUE = """status='pending' AND trim(content)<>'' AND julianday(trigger_at)<=julianday(:stamp)
          AND (expires_at='' OR julianday(expires_at)>julianday(:stamp))"""


def _has_daily_usage(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proactive_daily_usage'").fetchone() is not None


def _has_reply_state(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM pragma_table_info('sessions') WHERE name='awaiting_proactive_reply'").fetchone() is not None


def has_delivery_state(conn: sqlite3.Connection) -> bool:
    return _has_daily_usage(conn) and _has_reply_state(conn)


def upgrade_delivery_state(conn: sqlite3.Connection) -> None:
    if not _has_daily_usage(conn):
        # User-wide, even if a character or a delivered reminder is later deleted.
        conn.execute("CREATE TABLE proactive_daily_usage (local_day TEXT PRIMARY KEY, delivered INTEGER NOT NULL)")
        conn.execute(f"""
            INSERT INTO proactive_daily_usage SELECT date(last_notified_at,'localtime'), COUNT(*) FROM open_promises
            WHERE date(last_notified_at,'localtime') IS NOT NULL AND EXISTS (
                SELECT 1 FROM sessions s WHERE s.character_id=open_promises.character_id AND s.is_test_session=0
                AND {_SESSION_OWNS_PROMISE}
            ) GROUP BY date(last_notified_at,'localtime')
        """)
    if _has_reply_state(conn):
        return
    conn.execute("ALTER TABLE sessions ADD COLUMN awaiting_proactive_reply INTEGER NOT NULL DEFAULT 0")
    conn.execute(f"""
        UPDATE sessions AS s SET awaiting_proactive_reply=1
        WHERE s.is_primary_companion=1 AND s.is_test_session=0 AND EXISTS (
            SELECT 1 FROM open_promises WHERE character_id=s.character_id AND {_SESSION_OWNS_PROMISE}
            AND status IN ('notified','expired') AND julianday(last_notified_at) IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM messages u WHERE u.session_id=s.id AND u.branch_id=s.active_branch_id
                            AND u.role='user' AND julianday(u.created_at)>julianday(open_promises.last_notified_at))
        )
    """)


def remaining_today(conn: sqlite3.Connection, now: datetime, limit: int) -> bool:
    row = conn.execute("SELECT delivered FROM proactive_daily_usage WHERE local_day=?",
                       (now.date().isoformat(),)).fetchone()
    return row is None or row[0] < limit


def _scope(character_id, session_id, branch_id, now):
    return {"character": character_id, "session": session_id, "branch": branch_id,
            "stamp": now.astimezone(timezone.utc).isoformat()}


def expire_promises(conn, character_id: str, session_id: str, branch_id: str, now: datetime) -> None:
    conn.execute(f"""
        UPDATE open_promises SET status='expired',updated_at=:stamp
        WHERE character_id=:character AND {PRIMARY_PROMISE_SCOPE} AND status IN ('pending','notified')
          AND julianday(expires_at)<=julianday(:stamp)
    """, _scope(character_id, session_id, branch_id, now))


def due_promise(conn, character_id: str, session_id: str, branch_id: str, now: datetime, *, scheduled_only=False):
    return conn.execute(f"""
        SELECT id,content,trigger_at,promise_type,updated_at,
               COALESCE((SELECT version FROM library_clock WHERE character_id=:character),0) AS library_version,
               (SELECT COALESCE(MAX(seq),-1) FROM messages
                                     WHERE session_id=:session AND branch_id=:branch AND role='user') AS last_user_seq
        FROM open_promises
        WHERE character_id=:character AND {PRIMARY_PROMISE_SCOPE} AND {_DUE}
          AND (:scheduled_only=0 OR promise_type='scheduled_event')
        ORDER BY julianday(trigger_at),id LIMIT 1
    """, {**_scope(character_id, session_id, branch_id, now), "scheduled_only": scheduled_only}).fetchone()


def record_delivery(conn, promise, character_id: str, session_id: str, branch_id: str, now: datetime, limit: int) -> bool:
    """Called inside the transaction that inserts the visible assistant message."""
    if promise["library_version"] != library_revision(conn, character_id) or not remaining_today(conn, now, limit):
        return False
    params = {**_scope(character_id, session_id, branch_id, now), **dict(promise)}
    row = conn.execute(f"""
        UPDATE open_promises SET status='notified',session_id=:session,notified_count=notified_count+1,
                                 last_notified_at=:stamp,updated_at=:stamp
        WHERE id=:id AND content=:content AND trigger_at=:trigger_at AND character_id=:character
          AND promise_type=:promise_type AND updated_at=:updated_at
          AND {PRIMARY_PROMISE_SCOPE} AND {_DUE}
          AND NOT EXISTS (SELECT 1 FROM messages WHERE session_id=:session AND branch_id=:branch
                          AND role='user' AND seq>:last_user_seq)
    """, params)
    if not row.rowcount:
        return False
    conn.execute("UPDATE sessions SET awaiting_proactive_reply=1 WHERE id=?", (session_id,))
    conn.execute("""
        INSERT INTO proactive_daily_usage(local_day,delivered) VALUES(?,1)
        ON CONFLICT(local_day) DO UPDATE SET delivered=delivered+1
    """, (now.date().isoformat(),))
    return True


def resolve_on_reply(conn, session_id: str, branch_id: str, stamp: str) -> None:
    conn.execute(f"""
        UPDATE open_promises SET status=CASE WHEN julianday(expires_at)<=julianday(:stamp) THEN 'expired'
                                             ELSE 'resolved' END,updated_at=:stamp
        WHERE character_id=(SELECT character_id FROM sessions WHERE id=:session) AND status='notified' AND {PRIMARY_PROMISE_SCOPE}
    """, {"stamp": stamp, "session": session_id, "branch": branch_id})
    conn.execute("""
        UPDATE sessions SET awaiting_proactive_reply=0 WHERE id=? AND active_branch_id=?
        AND is_primary_companion=1 AND is_test_session=0 AND awaiting_proactive_reply=1
    """, (session_id, branch_id))
