"""Additive, character-scoped management metadata. Original statements stay in their source tables."""
from __future__ import annotations

from hashlib import sha256
import json

from .memory_trace import clear_trace, has_trace, upgrade_trace


# Do not add these tables to ROW_IDS: public packs must not inherit private history.
_TABLES = {
    "memory_control": """
        character_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0, historical INTEGER NOT NULL DEFAULT 0,
        favorite INTEGER NOT NULL DEFAULT 0, manual INTEGER NOT NULL DEFAULT 0,
        override_text TEXT NOT NULL DEFAULT '', original_hash TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL, PRIMARY KEY(character_id,kind,record_id)""",
    "memory_guards": """
        character_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
        fact_key TEXT NOT NULL, source_key TEXT NOT NULL DEFAULT '', topic_key TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL, PRIMARY KEY(character_id,kind,record_id,fact_key,source_key)""",
    "memory_suggestions": """
        character_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
        content TEXT NOT NULL, payload_json TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(character_id,kind,record_id)""",
    "memory_edits": """
        character_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
        id TEXT NOT NULL, action TEXT NOT NULL, created_at TEXT NOT NULL, before_json TEXT NOT NULL,
        PRIMARY KEY(character_id,kind,record_id,id)""",
    "library_receipts": """
        character_id TEXT NOT NULL, request_id TEXT NOT NULL, input_stamp TEXT NOT NULL,
        kind TEXT NOT NULL, record_id TEXT NOT NULL, result_stamp TEXT NOT NULL,
        undo_id TEXT NOT NULL, created_at INTEGER NOT NULL DEFAULT (unixepoch()),
        PRIMARY KEY(character_id,request_id)""",
    "library_clock": """
        character_id TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0,
        generation INTEGER NOT NULL DEFAULT 0""",
    "memory_activity": """
        character_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
        action TEXT NOT NULL, stamp TEXT NOT NULL, PRIMARY KEY(character_id,kind,record_id)""",
}

_WATCH = {
    "memory_items": "text_full,subject_scope,category,embed_text,topic_cluster,cue_tags_json,confidence,"
                    "user_locked,is_archived_dormant,superseded_by,event_date,event_year",
    "core_profile_slots": "content,slot_type,status,user_locked",
    "open_promises": "content,status,trigger_at,expires_at",
    "rolling_context_state": "recent_summary,emotional_afterglow,settled_summary,extracted_summary",
    "memory_suggestions": "content,payload_json",
}


def seed_hash(row):
    return digest([row.get(k) for k in ("id", "text_full", "subject_scope", "category", "embed_text",
                                         "cue_tags_json", "topic_cluster", "event_date", "event_year")])


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def library_revision(conn, character_id):
    row = conn.execute("SELECT version FROM library_clock WHERE character_id=?", (character_id,)).fetchone()
    return row[0] if row else 0


def bump_library(conn, character_id):
    conn.execute("""INSERT INTO library_clock(character_id,version,generation) VALUES(?,1,1)
                    ON CONFLICT(character_id) DO UPDATE SET version=version+1,generation=generation+1""",
                 (character_id,))


def has_library(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    complete = _TABLES.keys() <= names and "library_settings" in names and has_trace(conn)
    if not complete:
        return False
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_catalog_cover' AND type='index'").fetchone():
        return False
    for table,ddl in _TABLES.items():
        required={col.strip().split()[0] for col in ddl.split("PRIMARY KEY(")[0].split(",") if col.strip()}
        if required - {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            raise ValueError("记忆管理表结构不完整，请使用有效备份")
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='catalog_memory_items_insert'").fetchone())


def upgrade_library(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS library_settings(name TEXT PRIMARY KEY,value TEXT NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO library_settings VALUES('installed',strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))")
    # Single statements participate in the caller's migration/restore transaction.
    for table, ddl in _TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({ddl}) WITHOUT ROWID")
        required = {col.strip().split()[0] for col in ddl.split("PRIMARY KEY(")[0].split(",") if col.strip()}
        if required - {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            raise ValueError("记忆管理表结构不完整，请使用有效备份")
    conn.execute("CREATE INDEX IF NOT EXISTS memory_edits_age ON memory_edits(character_id,created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS memory_guards_source ON memory_guards(character_id,source_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS memory_guards_fact ON memory_guards(character_id,fact_key)")
    conn.execute("""CREATE INDEX IF NOT EXISTS memory_catalog_cover ON memory_items(
                    character_id,source_type,updated_at DESC,id,superseded_by,is_archived_dormant,confidence)""")
    for table, cols in _WATCH.items():
        for op in ("insert", "delete", "update"):
            ref = "OLD" if op == "delete" else "NEW"
            event = "UPDATE OF " + cols if op == "update" else op
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS catalog_{table}_{op} AFTER {event} ON {table}
                            BEGIN
                              INSERT INTO library_clock(character_id,generation) VALUES({ref}.character_id,1)
                              ON CONFLICT(character_id) DO UPDATE SET generation=generation+1;
                            END""")
    _activity_triggers(conn)
    upgrade_trace(conn)


def _activity_triggers(conn):
    # Rolling state also changes on passive use. Only a change to the actual text is
    # an activity, and installation must not present old text as a new discovery.
    for name in ("recent_summary", "settled_summary", "extracted_summary", "emotional_afterglow"):
        kind = "glow" if name=="emotional_afterglow" else "summary"
        for op in ("insert","update"):
            event = "INSERT" if op=="insert" else f"UPDATE OF {name}"
            different = "" if op=="insert" else f" AND new.{name} IS NOT old.{name}"
            action = "'auto_create'" if op=="insert" else (
                f"CASE WHEN coalesce(old.{name},'')='' THEN 'auto_create' ELSE 'auto_edit' END")
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS activity_{name}_{op} AFTER {event}
                            ON rolling_context_state WHEN coalesce(new.{name},'')<>''{different}
                            BEGIN
                              INSERT INTO memory_activity VALUES(new.character_id,'{kind}','{name}',{action},new.updated_at)
                              ON CONFLICT(character_id,kind,record_id)
                              DO UPDATE SET stamp=excluded.stamp,action=excluded.action;
                            END""")

    for table,kind in (("memory_items","live"), ("core_profile_slots","slot"), ("open_promises","promise")):
        for op in ("insert","update","delete"):
            ref="OLD" if op=="delete" else "NEW"
            when=f" WHEN {ref}.source_type='live'" if kind=="live" else ""
            event="UPDATE OF "+_WATCH[table] if op=="update" else op
            if op=="delete":
                sql=f"DELETE FROM memory_activity WHERE character_id=old.character_id AND kind='{kind}' AND record_id=old.id"
            else:
                action="auto_create" if op=="insert" else "auto_edit"
                sql=f"""INSERT INTO memory_activity VALUES(new.character_id,'{kind}',new.id,'{action}',new.updated_at)
                    ON CONFLICT(character_id,kind,record_id) DO UPDATE SET stamp=excluded.stamp,action=excluded.action"""
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS activity_{table}_{op} AFTER {event}
                          ON {table}{when} BEGIN {sql}; END""")


def note_action(conn,char,kind,rid,action):
    conn.execute("""INSERT INTO memory_activity VALUES(?,?,?,?,strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
                  ON CONFLICT(character_id,kind,record_id) DO UPDATE SET stamp=excluded.stamp,action=excluded.action""",
                 (char,kind,rid,action))


def clear_library(conn, character):
    for table in _TABLES:
        if table != "library_clock":
            conn.execute(f"DELETE FROM {table} WHERE character_id=?", (character,))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_create_receipts'").fetchone():
        conn.execute("DELETE FROM memory_create_receipts WHERE character_id=?", (character,))
    clear_trace(conn, character)
    bump_library(conn, character)


def forget_record(conn, char, kind, rid):
    for table in ("memory_edits","memory_control","memory_guards","memory_suggestions","library_receipts","memory_activity"):
        conn.execute(f"DELETE FROM {table} WHERE character_id=? AND kind=? AND record_id=?", (char,kind,rid))
    clear_trace(conn, char, kind, rid)


def delete_owned(conn, char, table, rid, *, live_only=True):
    """Preserve predecessor eligibility independently of a nullable successor FK."""
    kind = {"memory_items":"live","open_promises":"promise","core_profile_slots":"slot"}[table]
    row = conn.execute(f"SELECT * FROM {table} WHERE character_id=? AND id=?", (char,rid)).fetchone()
    if not row:
        return False
    if kind=="live":
        if live_only and row["source_type"]!="live":
            return False
        successor = row["superseded_by"]
        if not successor:
            conn.execute("""INSERT INTO memory_control(character_id,kind,record_id,historical,updated_at)
                        SELECT character_id,'live',id,1,strftime('%Y-%m-%dT%H:%M:%f+00:00','now')
                        FROM memory_items WHERE character_id=? AND superseded_by=?
                        ON CONFLICT(character_id,kind,record_id) DO UPDATE SET historical=MAX(historical,1)""",
                         (char,rid))
        conn.execute("UPDATE memory_items SET superseded_by=? WHERE character_id=? AND superseded_by=?",
                     (successor,char,rid))
        conn.execute("DELETE FROM memory_items_fts WHERE character_id=? AND memory_id=?", (char,rid))
    conn.execute(f"DELETE FROM {table} WHERE character_id=? AND id=?", (char,rid))
    forget_record(conn,char,kind,rid)
    return True


def set_control(conn, char, kind, rid, stamp, **fields):
    if fields.keys() - {"disabled","historical","favorite","manual","override_text","original_hash"}:
        raise ValueError("记忆管理字段有误")
    values = dict(updated_at=stamp, **fields)
    updates = ",".join(f"{k}=excluded.{k}" for k in values)
    conn.execute(f"""INSERT INTO memory_control(character_id,kind,record_id,{','.join(values)})
                     VALUES(?,?,?,{','.join('?' for _ in values)})
                     ON CONFLICT(character_id,kind,record_id) DO UPDATE SET {updates}""",
                 (char,kind,rid,*values.values()))
