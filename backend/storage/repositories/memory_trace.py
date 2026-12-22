"""Private receipts for confirmed, completed replies. No prompts or quotes are stored here."""
from __future__ import annotations

import sqlite3
from hashlib import sha256


def has_trace(conn: sqlite3.Connection) -> bool:
    count = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('memory_trace','memory_trace_refs')"
    ).fetchone()[0]
    if not count:
        return False
    # A pre-feature backup has neither table. A partial receipt schema must
    # not silently turn lost references into "no memories were sent".
    layouts = (
        ("memory_trace", "swipe_id character_id session_id branch_id message_id reply_digest incomplete",
         ["swipe_id"], "swipes", "id"),
        ("memory_trace_refs", "swipe_id ordinal character_id kind record_id content_version",
         ["swipe_id", "ordinal"], "memory_trace", "swipe_id"),
    )
    for table, fields, primary, parent, key in layouts:
        columns = list(conn.execute(f"PRAGMA table_info({table})"))
        cascade = any((r[2], r[3], r[4], r[6]) == (parent, "swipe_id", key, "CASCADE")
                      for r in conn.execute(f"PRAGMA foreign_key_list({table})"))
        if (not cascade or set(fields.split()) - {r[1] for r in columns}
                or [c[1] for c in sorted(columns, key=lambda c: c[5]) if c[5]] != primary):
            raise ValueError("回复记忆凭据不完整，请使用有效备份")
    return True


def upgrade_trace(conn: sqlite3.Connection) -> None:
    # No executescript: the caller owns the transaction (including old backup upgrades).
    has_trace(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_trace (
        swipe_id TEXT PRIMARY KEY REFERENCES swipes(id) ON DELETE CASCADE,
        character_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        branch_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        reply_digest TEXT NOT NULL,
        incomplete INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS memory_trace_character ON memory_trace(character_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_trace_refs (
        swipe_id TEXT NOT NULL REFERENCES memory_trace(swipe_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL,
        character_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        record_id TEXT NOT NULL,
        content_version TEXT NOT NULL,
        PRIMARY KEY (swipe_id,ordinal)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS memory_trace_record
        ON memory_trace_refs(character_id,kind,record_id)""")


def clear_trace(conn: sqlite3.Connection, character_id: str, kind: str | None = None,
                record_id: str | None = None) -> None:
    if kind is None:
        conn.execute("DELETE FROM memory_trace_refs WHERE character_id=?", (character_id,))
        conn.execute("DELETE FROM memory_trace WHERE character_id=?", (character_id,))
    else:
        args = (character_id, kind, record_id)
        where = "character_id=? AND kind=? AND record_id=?"
        conn.execute(f"UPDATE memory_trace SET incomplete=1 WHERE swipe_id IN "
                     f"(SELECT swipe_id FROM memory_trace_refs WHERE {where})", args)
        conn.execute(f"DELETE FROM memory_trace_refs WHERE {where}", args)


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _content_version(row):
    """Cover attribution and dates too. Usage counters are not content changes."""
    from .library_schema import digest
    return digest([row.get(field) for field in (
        "text_full", "category", "subject_scope", "event_year", "event_date", "source_date", "topic_cluster")])


def prompt_stamp(db, character_id, conn=None):
    """Management writes, primary switches and snapshot restores invalidate an in-flight draft."""
    from .library_schema import library_revision
    if conn is None:
        with db.connect() as current:
            return prompt_stamp(db, character_id, current)
    return db.maintenance.memory_revision(character_id), library_revision(conn, character_id)


def ensure_prompt_current(db, character_id, stamp):
    if prompt_stamp(db, character_id) != stamp:
        raise ValueError("记忆已更新，请重新发送。")


def build_receipt(context, result):
    """Snapshot only selected stable IDs and their input content versions.

    The retriever may send a faded paraphrase, so use original version hashes
    and do not represent a source record as the literal model input.
    """
    staged = getattr(result, "_write", None)
    originals = {(r["source_type"], r["id"]): r for r in staged[1]} if staged else {}
    refs = []
    incomplete = context.recalls_clipped
    for current in context.complete_recalls:
        for row in (current.get("previous"), current):
            if not row:
                continue
            key = row["source_type"], row["id"]
            source = originals.get(key)
            if not source and not row.get("historical") and not row.get("impression"):
                source = row
            if source is None:
                incomplete = True
                continue
            refs.append((*key, _content_version(source)))
    return refs, incomplete


def save_receipt(conn, character_id, session_id, branch_id, message_id, swipe_id, reply, receipt):
    """Called in the same transaction that stores the successful model reply."""
    refs, incomplete = receipt
    conn.execute("""
        INSERT INTO memory_trace(swipe_id,character_id,session_id,branch_id,message_id,reply_digest,incomplete)
        VALUES(?,?,?,?,?,?,?)""", (swipe_id, character_id, session_id, branch_id, message_id,
                                   _digest(reply), int(incomplete)))
    conn.executemany("""
        INSERT INTO memory_trace_refs(swipe_id,ordinal,character_id,kind,record_id,content_version)
        VALUES(?,?,?,?,?,?)""", ((swipe_id, index, character_id, *ref) for index, ref in enumerate(refs)))


def _current_record(conn, character_id, kind, rid, seeds):
    if kind == "live":
        row = conn.execute("""SELECT text_full,category,subject_scope,event_year,event_date,source_date,topic_cluster
                              FROM memory_items
                              WHERE character_id=? AND id=? AND source_type='live'""",
                           (character_id, rid)).fetchone()
        return dict(row) if row else None
    if kind == "seed" and rid in seeds:
        from .library_schema import seed_hash
        row = seeds[rid]
        control = conn.execute("""SELECT original_hash,override_text FROM memory_control
                                  WHERE character_id=? AND kind='seed' AND record_id=?""",
                               (character_id, rid)).fetchone()
        if control and control["override_text"]:
            if seed_hash(row) != control["original_hash"]:
                return None
            return dict(row, text_full=control["override_text"], event_year=None, event_date=None,
                        source_date="", topic_cluster=rid)
        return row
    return None


def read_receipt(db, pack, session_id, branch_id, message_id, swipe_id):
    """Recheck membership and the visible revision before resolving a pointer."""
    from backend.memory.seed_memory import read_seed_items
    scope = (pack.id, session_id, branch_id, message_id, swipe_id)
    with db.connect() as conn:
        conn.execute("BEGIN")
        match = conn.execute("""
            SELECT w.display_text FROM sessions s
            JOIN branches b ON s.id=b.session_id AND s.active_branch_id=b.id
            JOIN messages m ON s.id=m.session_id AND m.branch_id=b.id
            JOIN swipes w ON w.message_id=m.id AND w.swipe_index=m.active_swipe_index
            WHERE s.character_id=? AND s.id=? AND b.id=? AND m.id=? AND w.id=?
              AND s.is_primary_companion=1 AND s.is_test_session=0 AND s.library_state='active'
              AND m.is_hidden=0 AND m.role='assistant'
        """, scope).fetchone()
        if not match:
            return None
        trace = conn.execute("""
            SELECT reply_digest,incomplete FROM memory_trace
            WHERE character_id=? AND session_id=? AND branch_id=? AND message_id=? AND swipe_id=?
        """, scope).fetchone()
        if not trace or _digest(match[0] or "") != trace["reply_digest"]:
            return dict(recorded=False, items=[])
        refs = conn.execute("""SELECT kind,record_id,content_version FROM memory_trace_refs
                               WHERE character_id=? AND swipe_id=? ORDER BY ordinal""",
                            (pack.id, swipe_id)).fetchall()
        seeds = {r["id"]: r for r in read_seed_items(pack)} if any(r["kind"] == "seed" for r in refs) else {}
        items = []
        incomplete = bool(trace["incomplete"])
        for kind, rid, version in refs:
            row = _current_record(conn, pack.id, kind, rid, seeds)
            if not row or not row["text_full"]:
                incomplete = True
                continue
            changed = _content_version(row) != version
            items.append(dict(kind=kind, id=rid, changed=changed, text="" if changed else row["text_full"]))
        return dict(recorded=True, incomplete=incomplete, items=items)
