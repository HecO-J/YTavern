"""Delivery and reply transitions for the active companion's reminders."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from backend.storage.repositories.library_schema import bump_library, delete_owned, library_revision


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
    AND (open_promises.source_msg_id='' OR EXISTS (
        SELECT 1 FROM messages src WHERE src.id=open_promises.source_msg_id AND src.is_hidden=0
    ))
    AND NOT EXISTS (SELECT 1 FROM memory_control mc WHERE mc.character_id=open_promises.character_id
                    AND mc.kind='promise' AND mc.record_id=open_promises.id AND mc.disabled=1)
"""
_DUE = """status='pending' AND trim(content)<>'' AND julianday(trigger_at)<=julianday(:stamp)
          AND (expires_at='' OR julianday(expires_at)>julianday(:stamp))"""


def _has_daily_usage(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proactive_daily_usage'").fetchone() is not None


def _reply_columns(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}


def has_delivery_state(conn: sqlite3.Connection) -> bool:
    return (_has_daily_usage(conn) and {"awaiting_proactive_reply", "awaiting_promise_id"} <= _reply_columns(conn)
            and _has_capture_table(conn))


def _has_capture_table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_reminder_capture'").fetchone() is not None


def _upgrade_capture(conn):
    # A command belongs to a user/assistant pair, never to a replaceable swipe.
    # Only migrate unequivocal blank failures. Never infer eligibility from
    # the absence of an old reminder, which may have been explicitly deleted.
    if not _has_capture_table(conn):
        conn.execute("""CREATE TABLE pending_reminder_capture (
            assistant_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            source_id TEXT UNIQUE NOT NULL REFERENCES messages(id) ON DELETE CASCADE
        ) WITHOUT ROWID""")
        conn.execute("""INSERT OR IGNORE INTO pending_reminder_capture
            SELECT a.id,u.id FROM swipes w JOIN messages a ON a.id=w.message_id
            JOIN messages u ON u.branch_id=a.branch_id AND u.session_id=a.session_id AND u.seq=a.seq-1
            WHERE w.reply_status LIKE 'failed:%' AND w.swipe_index=0 AND w.raw_content='' AND w.display_text=''
              AND a.role='assistant' AND a.source='chat' AND u.role='user'
              AND NOT EXISTS (SELECT 1 FROM swipes x WHERE x.message_id=a.id AND x.swipe_index<>0
                              AND x.reply_status!='regenerating')
              AND NOT EXISTS (SELECT 1 FROM open_promises p WHERE p.source_msg_id=u.id)""")
    # Sleep can create and the user can dismiss a reminder while a retry is
    # streaming. Once any path records this source, its one chance is spent.
    conn.execute("""CREATE TRIGGER IF NOT EXISTS consume_reminder_capture AFTER INSERT ON open_promises
        WHEN NEW.source_msg_id<>'' BEGIN
            DELETE FROM pending_reminder_capture WHERE source_id=NEW.source_msg_id;
        END""")


def upgrade_delivery_state(conn: sqlite3.Connection) -> None:
    from .library_edits import normalize_promise_times
    normalize_promise_times(conn)
    _upgrade_capture(conn)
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
    columns = _reply_columns(conn)
    if "awaiting_promise_id" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN awaiting_promise_id TEXT NOT NULL DEFAULT ''")
    if "awaiting_proactive_reply" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN awaiting_proactive_reply INTEGER NOT NULL DEFAULT 0")
    elif "awaiting_promise_id" in columns:
        return
    # Older snapshots may only have the gate. Never point a lost receipt at a pending reminder.
    gate = "s.awaiting_proactive_reply=1 AND" if "awaiting_proactive_reply" in columns else ""
    conn.execute(f"""
        UPDATE sessions AS s SET awaiting_promise_id=COALESCE((
            SELECT id FROM open_promises WHERE character_id=s.character_id AND {_SESSION_OWNS_PROMISE}
            AND status IN ('notified','expired') AND julianday(last_notified_at) IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM messages u WHERE u.session_id=s.id AND u.branch_id=s.active_branch_id
                            AND u.role='user' AND julianday(u.created_at)>julianday(open_promises.last_notified_at))
            ORDER BY julianday(last_notified_at) DESC,id LIMIT 1
        ),'') WHERE {gate} s.is_primary_companion=1 AND s.is_test_session=0
    """)
    conn.execute("UPDATE sessions SET awaiting_proactive_reply=1 WHERE awaiting_promise_id<>''")


def remaining_today(conn: sqlite3.Connection, now: datetime, limit: int) -> bool:
    row = conn.execute("SELECT delivered FROM proactive_daily_usage WHERE local_day=?",
                       (now.date().isoformat(),)).fetchone()
    return row is None or row[0] < limit


def _scope(character_id, session_id, branch_id, now):
    return {"character": character_id, "session": session_id, "branch": branch_id,
            "stamp": now.astimezone(timezone.utc).isoformat()}


def expire_promises(conn, character_id: str, session_id: str, branch_id: str, now: datetime) -> None:
    expired = conn.execute(f"""
        UPDATE open_promises SET status='expired',updated_at=:stamp
        WHERE character_id=:character AND {PRIMARY_PROMISE_SCOPE} AND status IN ('pending','notified')
          AND julianday(expires_at)<=julianday(:stamp)
    """, _scope(character_id, session_id, branch_id, now))
    if expired.rowcount > 0:
        bump_library(conn, character_id)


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
    conn.execute("UPDATE sessions SET awaiting_proactive_reply=1,awaiting_promise_id=? WHERE id=?",
                 (promise["id"], session_id))
    conn.execute("""
        INSERT INTO proactive_daily_usage(local_day,delivered) VALUES(?,1)
        ON CONFLICT(local_day) DO UPDATE SET delivered=delivered+1
    """, (now.date().isoformat(),))
    return True


def resolve_on_reply(conn, session_id, branch_id, stamp, text):
    from backend.memory.promise_delivery import classify_reply, possible_reply

    # Acknowledged = notified with the session reply gate open. Only pending rows are delivered.
    session = conn.execute("""SELECT character_id,awaiting_proactive_reply,awaiting_promise_id FROM sessions
        WHERE id=? AND active_branch_id=? AND is_primary_companion=1 AND is_test_session=0""",
        (session_id, branch_id)).fetchone()
    if not session:
        return
    waiting = session["awaiting_promise_id"]
    if session["awaiting_proactive_reply"] or waiting:
        conn.execute("UPDATE sessions SET awaiting_proactive_reply=0,awaiting_promise_id='' WHERE id=?", (session_id,))
    else:
        waiting = None
    params = dict(session=session_id, branch=branch_id, stamp=stamp, character=session["character_id"])
    expired = conn.execute(f"""UPDATE open_promises SET status='expired',updated_at=:stamp
        WHERE character_id=:character AND status='notified' AND {PRIMARY_PROMISE_SCOPE}
        AND julianday(expires_at)<=julianday(:stamp)""", params)
    if expired.rowcount > 0:
        bump_library(conn, session["character_id"])
    if not possible_reply(text):
        return "acknowledged"
    rows = conn.execute(f"""SELECT id,status,content,notified_count FROM open_promises
        WHERE character_id=:character AND status IN ('notified','pending') AND {PRIMARY_PROMISE_SCOPE}
        AND (expires_at='' OR julianday(expires_at)>julianday(:stamp))
        ORDER BY julianday(last_notified_at) DESC,id""", params).fetchall()
    if not rows:
        return
    result = classify_reply(text, rows, datetime.fromisoformat(stamp).astimezone(), waiting)
    if result is None:
        return "acknowledged"
    row, action, trigger = result
    if action == "rescheduled":
        conn.execute("""UPDATE open_promises SET status='pending',trigger_at=?,expires_at=?,updated_at=?,
                        promise_type='scheduled_event' WHERE id=?""",
                     (trigger.isoformat(), (trigger + timedelta(hours=1)).isoformat(), stamp, row["id"]))
        if row["notified_count"] > 0:
            # Keep the identity for one follow-up ("取消提醒") without reopening
            # the proactive gate or granting permission to touch a different task.
            conn.execute("UPDATE sessions SET awaiting_promise_id=? WHERE id=?", (row["id"], session_id))
    else:
        conn.execute("UPDATE open_promises SET status=?,updated_at=? WHERE id=?",
                     ("expired" if action == "cancelled" else "resolved", stamp, row["id"]))
    bump_library(conn, session["character_id"])
    return action


def invalidate_fast_reminder(conn, source_id):
    """Remove the fast-path receipt as well, so a corrected source can be consolidated."""
    row = conn.execute("""SELECT id,character_id FROM open_promises
                          WHERE id=? AND source_msg_id=? AND status='pending'""",
                       ("prom_fast_" + source_id, source_id)).fetchone()
    if row:
        delete_owned(conn, row["character_id"], "open_promises", row["id"])


def _overlap(first, second):
    # Extractors may round to the minute or omit expiry. Use the same bounded
    # delivery window as fast capture when no explicit end was supplied.
    def window(row):
        start = datetime.fromisoformat(row["trigger_at"]).astimezone(timezone.utc)
        end = (datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc)
               if row["expires_at"] else start + timedelta(hours=1))
        return start, end

    try:
        a, b = window(first)
        c, d = window(second)
    except (TypeError, ValueError, OverflowError):
        return False
    return a == c or max(a, c) < min(b, d)


def consolidate_promises(conn, snap, plan, now):
    """Apply only grounded changes, within the sleep snapshot's writer transaction."""
    from backend.memory.promise_grounding import reminder_task

    char, session = snap.character, snap.session
    retired = set(plan["resolved"])
    active = [row for row in snap.promises if row["id"] not in retired]
    for promise in plan["promises"]:
        # A fast source is a single command, including after cancellation or delivery.
        if conn.execute("""SELECT 1 FROM open_promises WHERE character_id=? AND
                           (id=? OR (session_id=? AND content=? AND julianday(trigger_at)=julianday(?)))""",
                        (char, "prom_fast_" + promise["source_msg_id"], session,
                         promise["content"], promise["trigger_at"])).fetchone():
            continue
        task = reminder_task(promise["content"])
        if (task and promise["promise_type"] == "scheduled_event"
                and any(row["promise_type"] == "scheduled_event" and reminder_task(row["content"]) == task
                        and _overlap(row, promise) for row in active)):
            continue
        conn.execute("""INSERT INTO open_promises
            (id,character_id,session_id,source_msg_id,content,promise_type,trigger_at,expires_at,created_at,updated_at)
            VALUES (:id,:character,:session,:source_msg_id,:content,:promise_type,:trigger_at,:expires_at,:stamp,:stamp)
        """, dict(promise, character=char, session=session, stamp=now))
        active.append(promise)
    conn.executemany("""UPDATE open_promises SET status='resolved',updated_at=? WHERE id=? AND character_id=?
                        AND session_id IN ('',?) AND status IN ('pending','notified')""",
                     [(now, rid, char, session) for rid in retired])
