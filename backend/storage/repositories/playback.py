"""Durable playback acknowledgements for each listener's generated swipe."""
import json


def has_playback_column(conn):
    return any(r[1] == "playback_pending_json" for r in conn.execute("PRAGMA table_info(swipes)"))


def upgrade_playback(conn):
    if not has_playback_column(conn):
        conn.execute("ALTER TABLE swipes ADD COLUMN playback_pending_json TEXT NOT NULL DEFAULT ''")
    # Turn admission and disconnect scan only the handful of outstanding receipts.
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_swipes_pending_playback ON swipes(message_id)
                    WHERE playback_pending_json<>''""")


def has_pending_playback(conn, session_id, branch_id, *, through_seq=None):
    return bool(conn.execute("""SELECT 1 FROM messages m JOIN swipes s ON s.message_id=m.id
        AND (s.swipe_index=m.active_swipe_index OR s.reply_status='regenerating') WHERE m.session_id=? AND m.branch_id=?
        AND s.playback_pending_json<>'' AND (? IS NULL OR m.seq<=?) LIMIT 1""",
        (session_id, branch_id, through_seq, through_seq)).fetchone())


def begin_playback(conn, swipe, turn, client):
    pending = {"turn": turn, "client": client, "completed": 0, "final": None}
    conn.execute("UPDATE swipes SET playback_pending_json=? WHERE id=?", (json.dumps(pending), swipe))


def update_playback(conn, swipe, pending):
    complete = pending["final"] is not None and pending["completed"] >= pending["final"]
    conn.execute("UPDATE swipes SET playback_pending_json=? WHERE id=?", ("" if complete else json.dumps(pending), swipe))


def acknowledged_text(conn, swipe, completed):
    rows = conn.execute("""SELECT seg_idx,display_text FROM speech_segments WHERE swipe_id=? AND seg_idx<=?
                           ORDER BY seg_idx,revision DESC""", (swipe, completed))
    latest = {}
    for idx, text in rows:
        latest.setdefault(idx, text)
    return "".join(latest.values())


def settle_disconnected(conn, *, session=None, client=None, swipe_id=None, cancel=None):
    """After losing a listener, preserve only whole sentences whose receipt reached SQLite."""
    rows = conn.execute("""SELECT w.id,w.playback_pending_json,m.id,m.session_id,m.branch_id FROM swipes w
        JOIN messages m ON w.message_id=m.id WHERE w.playback_pending_json<>'' AND (? IS NULL OR m.session_id=?)""",
        (session, session)).fetchall()
    cuts = []
    for swipe, raw, message, sid, branch in rows:
        if swipe_id is not None and swipe_id != swipe:
            continue
        pending = json.loads(raw)
        if client is not None and pending["client"] != client:
            continue
        if cancel:
            cancel(sid, branch, message, swipe, pending)
        completed = pending["completed"]
        text = acknowledged_text(conn, swipe, completed)
        conn.execute("""UPDATE swipes SET playback_pending_json='',display_text=?,raw_content=?,thought_text='',
                        reply_status=CASE WHEN reply_status='regenerating' AND ?!='' THEN 'interrupted' ELSE reply_status END
                        WHERE id=?""", (text, text, text, swipe))
        conn.execute("DELETE FROM speech_segments WHERE swipe_id=? AND seg_idx>?", (swipe, completed))
        cuts.append({"type": "message_truncated", "turn_id": pending["turn"], "message_id": message, "swipe_id": swipe,
                     "last_completed_seg_idx": completed, "display_text": text, "raw_content": text})
    return cuts
