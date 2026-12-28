"""Optional incremental refresh. Never reuse rows across a change to the older history."""
from __future__ import annotations

from hashlib import blake2s
import os
import sqlite3


# For queries with messages aliased to m. Old histories can refer to a missing
# key. Prefer the indexed active version and fall back to the first visible one,
# matching the transcript without modifying the stored history.
VISIBLE_SWIPE_ID = """COALESCE(
    (SELECT id FROM swipes WHERE message_id=m.id AND swipe_index=m.active_swipe_index
        AND reply_status!='regenerating'),
    (SELECT id FROM swipes WHERE message_id=m.id AND reply_status!='regenerating'
        ORDER BY swipe_index LIMIT 1))"""


def visible_swipe(conn: sqlite3.Connection, message_id: str) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT w.* FROM messages m JOIN swipes w ON w.id={VISIBLE_SWIPE_ID} WHERE m.id=?",
        (message_id,),
    ).fetchone()


# Re-read at least the current round and recent playback receipts on every refresh.
# A cursor only covers seq < (the previous maximum - 7). Any edit that can affect
# those rows rotates the branch stamp in the same transaction as the edit.
_TAIL = 8
_INSTANCE = os.urandom(16)


def missing_history_columns(conn: sqlite3.Connection) -> set[str]:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(swipes)")}
    return {"attachments_json", "reply_status"} - columns


def upgrade_history_columns(conn: sqlite3.Connection) -> None:
    missing = missing_history_columns(conn)
    if "attachments_json" in missing:
        conn.execute("ALTER TABLE swipes ADD COLUMN attachments_json TEXT NOT NULL DEFAULT '[]'")
    if "reply_status" in missing:
        # Old swipes never inferred a completion reason. Leave that history untouched.
        conn.execute("ALTER TABLE swipes ADD COLUMN reply_status TEXT NOT NULL DEFAULT ''")


def has_history_stamps(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_stamps'"
    ).fetchone() is not None


def install_history_stamps(conn: sqlite3.Connection) -> None:
    """One opaque stamp per branch. No cached chat text or per-message change log."""
    if has_history_stamps(conn):
        return
    conn.execute("""CREATE TABLE history_stamps (
        branch_id TEXT PRIMARY KEY REFERENCES branches(id) ON DELETE CASCADE,
        stamp BLOB NOT NULL
    )""")
    conn.execute("INSERT INTO history_stamps SELECT id, randomblob(16) FROM branches")
    conn.execute("""CREATE TRIGGER history_branch AFTER INSERT ON branches BEGIN
        INSERT INTO history_stamps VALUES(NEW.id, randomblob(16));
    END""")
    # Any deletion or move can lower the maximum, exposing a previously cached
    # record to tail updates. Invalidate unconditionally, even for the last row.
    conn.execute("""CREATE TRIGGER history_remove AFTER DELETE ON messages BEGIN
        UPDATE history_stamps SET stamp=randomblob(16) WHERE branch_id=OLD.branch_id;
    END""")
    conn.execute("""CREATE TRIGGER history_edit AFTER UPDATE ON messages BEGIN
        UPDATE history_stamps SET stamp=randomblob(16) WHERE branch_id IN (OLD.branch_id, NEW.branch_id);
    END""")
    conn.execute(f"""CREATE TRIGGER history_append AFTER INSERT ON messages
        WHEN EXISTS (SELECT 1 FROM messages WHERE branch_id=NEW.branch_id AND seq >= NEW.seq + {_TAIL})
        BEGIN
            UPDATE history_stamps SET stamp=randomblob(16) WHERE branch_id=NEW.branch_id;
        END""")

    # Cascade deletes are covered by the parent trigger. Look up both parents if
    # a version or segment is reassigned. Only fixed schema names occur in SQL.
    for table, parent, column in (
        ("swipes", "messages m", "message_id"),
        ("speech_segments", "swipes w JOIN messages m ON m.id=w.message_id", "swipe_id"),
    ):
        key = "m.id" if table == "swipes" else "w.id"
        for event, refs in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
            ids = ", ".join(f"{ref}.{column}" for ref in refs)
            conn.execute(f"""CREATE TRIGGER history_{table}_{event} AFTER {event} ON {table} BEGIN
                UPDATE history_stamps SET stamp=randomblob(16) WHERE branch_id IN (
                    SELECT m.branch_id FROM {parent}
                    WHERE {key} IN ({ids}) AND EXISTS (
                        SELECT 1 FROM messages newer
                        WHERE newer.branch_id=m.branch_id AND newer.seq >= m.seq + {_TAIL}
                    )
                );
            END""")


def history_range(conn: sqlite3.Connection, branch: str, cursor: str, restore_revision: int) -> dict:
    """Validate the old boundary and issue the next one in the same read snapshot."""
    row = conn.execute("""
        SELECT stamp, (SELECT MAX(seq) FROM messages WHERE branch_id=?) AS latest
        FROM history_stamps WHERE branch_id=?
    """, (branch, branch)).fetchone()
    if row is None or row["latest"] is None or row["latest"] < _TAIL:
        return {}
    boundary = row["latest"] - _TAIL + 1

    def token(start: int) -> str:
        value = row["stamp"] + f"{restore_revision}/{start}".encode("ascii")
        return f"{start}.{blake2s(value, key=_INSTANCE, digest_size=16).hexdigest()}"

    result = {"history_cursor": token(boundary)}
    number = cursor[:54].partition(".")[0]
    if number.isascii() and number.isdecimal():
        start = int(number)
        if 0 < start <= boundary and cursor == token(start):
            result["history_from_seq"] = start
    return result
