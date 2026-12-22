"""Short read snapshots and a single optimistic transaction for background consolidation."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
import json
import sqlite3
import threading
from typing import TYPE_CHECKING

from backend.storage.repositories.playback import has_pending_playback
from backend.storage.repositories.library_schema import library_revision
from backend.storage.repositories.promise_delivery import PRIMARY_PROMISE_SCOPE
from backend.storage.repositories.memory_v2_repo import validate_protected_profile
from backend.storage.repositories.recall_turns import signature

if TYPE_CHECKING:
    from backend.memory.memory_guard import GuardedClaims


class RuntimeReader:
    """Share a query-only connection across retrievals, never an open snapshot or a result."""

    def __init__(self, db):
        self.db = db
        self._lock = threading.Lock()
        self._conn = None
        self._closed = False

    @contextmanager
    def connection(self):
        # Restore admission must precede this lock, including for short filler messages.
        with self.db.maintenance.connection(), self._lock:
            if self._closed:
                raise RuntimeError("记忆检索已关闭")
            if self._conn is None:
                # Keep normal WAL checkpoint-on-close behaviour when this is the last handle.
                conn = sqlite3.connect(self.db.db_path.resolve().as_uri() + "?mode=rw",
                                       uri=True, timeout=15, isolation_level=None, check_same_thread=False)
                try:
                    conn.execute("PRAGMA query_only=ON")
                except Exception:
                    conn.close()
                    raise
                self._conn = conn
            yield self._conn

    def library_version(self, character):
        with self.connection() as conn:
            return library_revision(conn, character)

    def negative_until(self, character, session, branch):
        with self.connection() as conn:
            row = conn.execute("""
                SELECT afterglow_expires_at FROM rolling_context_state
                WHERE character_id=? AND afterglow_sentiment='negative'
                AND NOT EXISTS (SELECT 1 FROM memory_control mc WHERE mc.character_id=rolling_context_state.character_id
                                AND mc.kind='glow' AND mc.record_id='emotional_afterglow' AND mc.disabled=1)
                AND (?='' OR primary_session_id IN ('',?)) AND (?='' OR primary_branch_id IN ('',?))
            """, (character, session or "", session, branch or "", branch)).fetchone()
            return row[0] if row else None

    def clear(self, *, close=False):
        with self._lock:
            self._closed |= close
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class StaleFragment(Exception):
    """The user or a restore changed the source while the model was working."""


_SLEEP_COLUMNS = {
    "last_extracted_seq": "INTEGER NOT NULL DEFAULT -1",
    "rewind_floor_seq": "INTEGER NOT NULL DEFAULT -1",
    "settled_summary": "TEXT NOT NULL DEFAULT ''",
    "extracted_summary": "TEXT NOT NULL DEFAULT ''",
    "fresh_started_at": "TEXT NOT NULL DEFAULT ''",
}


def missing_sleep_columns(conn):
    existing = {r[1] for r in conn.execute("PRAGMA table_info(rolling_context_state)")}
    return _SLEEP_COLUMNS.keys() - existing


def upgrade_sleep_columns(conn):
    for name in sorted(missing_sleep_columns(conn)):
        conn.execute(f"ALTER TABLE rolling_context_state ADD COLUMN {name} {_SLEEP_COLUMNS[name]}")
        if name.endswith("_summary"):
            conn.execute(f"UPDATE rolling_context_state SET {name}=recent_summary WHERE last_settled_seq>=0")


def _rows(conn, sql, args):
    return [dict(r) for r in conn.execute(sql, args)]


# Recall frequency and stability may advance while a model is working. Neither changes the fact it read.
_FACT_FIELDS = ("id", "source_type", "subject_scope", "category", "durability", "text_full", "embed_text",
                "topic_cluster", "cue_tags_json", "confidence", "evidence_refs_json", "evidence_count",
                "user_locked", "is_archived_dormant", "superseded_by", "source_date", "event_year", "event_date",
                "importance", "created_at")


def fact_snapshot(row):
    return tuple(row[k] for k in _FACT_FIELDS)


def source_digest(character, session, branch, row):
    """Bind a committed primary citation to the speaker, selected swipe and its actual source text."""
    values = [row[k] for k in ("id","seq","role","created_at","swipe_id","display_text","raw_content","attachments_json")]
    return signature([character, session, branch, *values])


def _sources(conn, snap, ids):
    return _source_messages(conn, snap.character, ids, snap.session, snap.branch, snap.end)


def _source_messages(conn, character, ids, session="", branch="", end=-1):
    return {row["id"]: row for row in _rows(conn, """
        SELECT m.id,m.session_id,m.branch_id,m.seq,m.role,m.created_at,w.id AS swipe_id,
               w.display_text,w.raw_content,w.attachments_json
        FROM messages m JOIN swipes w ON w.message_id=m.id AND w.swipe_index=m.active_swipe_index
        JOIN sessions s ON m.session_id=s.id
        WHERE s.character_id=? AND m.is_hidden=0 AND (m.session_id<>? OR m.branch_id<>? OR m.seq<=?)
          AND m.id IN (SELECT value FROM json_each(?))
    """, (character, session, branch, end, json.dumps(sorted(ids))))}


def recall_origin(db, item):
    """Verify only shortlisted citations. No message text or private IDs leave storage."""
    if item["source_type"] != "live" or item.get("evidence_refs_json") in (None, "", "[]"):
        return ""
    try:
        refs = json.loads(item["evidence_refs_json"])
    except (ValueError, TypeError):
        return ""
    if not isinstance(refs, list):
        return ""
    character = item["character_id"]
    receipts = [r for r in refs if isinstance(r, dict) and isinstance(r.get("message_id"), str)
                and r.get("origin_digest") and not r.get("inferred")]
    with db.connect() as conn:
        if item["id"].startswith("song_") and any(isinstance(r, dict) and r.get("performance_id") == item["id"][5:]
                                                   for r in refs):
            if conn.execute("SELECT 1 FROM song_performances WHERE character_id=? AND id=? AND outcome='completed'",
                            (character, item["id"][5:])).fetchone():
                return "performance"
        if not receipts:
            return ""
        messages = _source_messages(conn, character, {r["message_id"] for r in receipts})
    speakers = {}
    for ref in receipts:
        row = messages.get(ref["message_id"])
        if not row:
            continue
        scope = row["session_id"], row["branch_id"]
        if source_digest(character, *scope, row) != ref["origin_digest"]:
            continue
        if (item["subject_scope"] == "user" and row["role"] == "user"
                and item["text_full"].strip() == row["display_text"].strip()):
            return "user_quote"
        # Unmerged older records predate citation groups. Never pool separate reports.
        group = ref.get("citation_group")
        if not isinstance(group, str) or not group:
            group = row["id"] if item["evidence_count"] > 1 else ""
        speakers.setdefault((*scope, group), set()).add(row["role"])
    if item["subject_scope"] == "shared" and any({"user", "assistant"} <= roles for roles in speakers.values()):
        return "shared"
    return next((role for role in ("user", "assistant") if any(role in roles for roles in speakers.values())), "")


def _owner(conn, session, branch):
    row = conn.execute("SELECT character_id FROM sessions WHERE id=? AND active_branch_id=? "
                       "AND is_primary_companion=1 AND is_test_session=0", (session, branch)).fetchone()
    if not row:
        raise StaleFragment()
    return row[0]


def _state(conn, char, session, branch):
    row = conn.execute("SELECT * FROM rolling_context_state WHERE character_id=?", (char,)).fetchone()
    if row and (row["primary_session_id"] not in ("", session) or row["primary_branch_id"] not in ("", branch)):
        raise StaleFragment()
    return dict(row) if row else {}


def iter_sleep_messages(conn, session, branch, start, end=2**63 - 1):
    """Stream only eligible rows. The scheduler stops after its first complete window."""
    rows = conn.execute("""SELECT m.id,m.seq,m.role,m.source,m.created_at,m.active_swipe_index,
        s.id AS swipe_id,s.display_text,s.raw_content,s.attachments_json
        FROM messages m JOIN swipes s ON s.message_id=m.id AND s.swipe_index=m.active_swipe_index
        WHERE m.session_id=? AND m.branch_id=? AND m.is_hidden=0 AND m.role IN ('user','assistant')
        AND m.seq>? AND m.seq<=? ORDER BY m.seq""", (session, branch, start, end))
    return (dict(row) for row in rows)


def _fragment(conn, session, branch, start, end):
    return list(iter_sleep_messages(conn, session, branch, start, end))


@dataclass
class SleepSnapshot:
    character: str
    session: str
    branch: str
    revision: tuple
    state: dict
    messages: list
    start: int
    end: int
    promises: list
    slots: list
    library_version: int
    disabled: set
    guards: GuardedClaims


def _promises(conn, char, session, branch):
    return _rows(conn, f"SELECT * FROM open_promises WHERE character_id=:character AND {PRIMARY_PROMISE_SCOPE} "
                 "AND status IN ('pending','notified') ORDER BY id", dict(character=char, session=session, branch=branch))


def active_slots(conn, char, *, drafts=False):
    return _rows(conn, """
        SELECT * FROM core_profile_slots s WHERE s.character_id=?
        AND (s.status='active' OR (? AND s.status='draft'))
        AND NOT EXISTS (SELECT 1 FROM memory_control mc WHERE mc.character_id=s.character_id
                        AND mc.kind='slot' AND mc.record_id=s.id AND (mc.disabled OR mc.historical))
        ORDER BY id""", (char, drafts))


def disabled_context_fields(conn, char):
    return {r[0] for r in conn.execute("""
        SELECT record_id FROM memory_control WHERE character_id=? AND disabled=1
        AND ((kind='summary' AND record_id IN ('recent_summary','settled_summary','extracted_summary'))
             OR (kind='glow' AND record_id='emotional_afterglow'))""", (char,))}


def progress_held(db, char):
    with db.connect() as c:
        return bool(disabled_context_fields(c, char) & {"settled_summary","extracted_summary"})


class SleepRepository:
    def __init__(self, repo):
        self.db = repo.db

    def snapshot(self, session, branch, supplied, seal, revision):
        from backend.memory.memory_guard import GuardedClaims

        with self.db.connect() as conn:
            conn.execute("BEGIN")
            char = _owner(conn, session, branch)
            current = self.db.maintenance.memory_revision(char)
            if revision is not None and revision != current:
                raise StaleFragment()
            state = _state(conn, char, session, branch)
            disabled = disabled_context_fields(conn, char)
            if disabled & {"settled_summary", "extracted_summary"}:
                # A suspended input and its cursor must be handled together.
                raise StaleFragment()
            start = state.get("last_settled_seq", -1)
            if not seal:
                start = max(start, state.get("last_extracted_seq", -1))
            end = supplied[-1]["seq"]
            if has_pending_playback(conn, session, branch, through_seq=end):
                raise StaleFragment()
            rows = _fragment(conn, session, branch, start, end)
            inputs = [r for r in supplied if r["seq"] > start]
            if not rows or len(rows) != len(inputs) or any(
                any(a[k] != b[k] for k in a.keys() & b.keys()) for a,b in zip(rows, inputs)
            ):
                raise StaleFragment()
            return SleepSnapshot(char, session, branch, current, state, rows, start, end,
                                 _promises(conn, char, session, branch), active_slots(conn, char, drafts=True),
                                 library_revision(conn, char), disabled, GuardedClaims(conn, char))

    def _check(self, conn, snap):
        if (_owner(conn, snap.session, snap.branch) != snap.character
                or self.db.maintenance.memory_revision(snap.character) != snap.revision
                or library_revision(conn, snap.character) != snap.library_version
                or has_pending_playback(conn, snap.session, snap.branch, through_seq=snap.end)
                or _fragment(conn, snap.session, snap.branch, snap.start, snap.end) != snap.messages):
            raise StaleFragment()
        state = _state(conn, snap.character, snap.session, snap.branch)
        for field, default in (("last_settled_seq", -1), ("last_extracted_seq", -1), ("pending_retry_count", 0),
                               ("recent_summary", ""), ("last_reflection_date", ""),
                               ("settled_summary", ""), ("extracted_summary", ""), ("emotional_afterglow", ""),
                               ("afterglow_sentiment", "neutral"), ("afterglow_expires_at", "")):
            if state.get(field, default) != snap.state.get(field, default):
                raise StaleFragment()

    def before_request(self, snap):
        # The previous stage may have been waiting for a provider while the
        # owner changed a fact. Never submit a second stage with stale inputs.
        with self.db.connect() as c:
            c.execute("BEGIN")
            self._check(c, snap)

    def fail(self, snap, now, next_try, message):
        with self.db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            self._check(c, snap)
            self._write_state(c, snap, now, dict(pending_retry_count=min(3, snap.state.get("pending_retry_count", 0)+1),
                                                 next_retry_after=next_try, last_error=message))

    @staticmethod
    def _write_state(c, s, now, values):
        c.execute("INSERT OR IGNORE INTO rolling_context_state(character_id,updated_at) VALUES(?,?)", (s.character, now))
        fields = dict(values, primary_session_id=s.session, primary_branch_id=s.branch, updated_at=now)
        c.execute("UPDATE rolling_context_state SET " + ",".join(f"{k}=?" for k in fields) + " WHERE character_id=?",
                  (*fields.values(), s.character))

    def fts(self, character, terms):
        if not terms:
            return set()
        match = " OR ".join('"' + t.replace('"','""') + '"' for t in sorted(terms))
        with self.db.connect() as c:
            return {r[0] for r in c.execute("SELECT memory_id FROM memory_items_fts WHERE character_id=? "
                                            "AND memory_items_fts MATCH ?", (character, match))}

    def completed_songs(self, snap):
        with self.db.connect() as c:
            return _rows(c, """SELECT p.id,p.title,p.issued_at FROM song_performances p
                WHERE character_id=? AND session_id=? AND branch_id=? AND outcome='completed'
                AND p.issued_at>COALESCE((julianday(?) - 2440587.5) * 86400.0, -1)
                AND NOT EXISTS(SELECT 1 FROM memory_items m WHERE m.id='song_' || p.id)
                ORDER BY p.issued_at,p.id""", (snap.character, snap.session, snap.branch, snap.state.get("fresh_started_at", "")))

    def evidence_sources(self, snap, refs):
        with self.db.connect() as c:
            rows = _sources(c, snap, refs)
        result = {}
        for mid,row in rows.items():
            digests = refs[mid]
            session,branch = row["session_id"],row["branch_id"]
            # Historical data without a receipt can still be checked inside its current primary branch.
            current_legacy = None in digests and (session,branch)==(snap.session,snap.branch)
            if current_legacy or source_digest(snap.character,session,branch,row) in digests:
                result[mid] = row
        return result

    @staticmethod
    def _insert(c, table, values):
        c.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                  tuple(values.values()))

    def commit(self, snap, plan, now, archive_before):
        char = snap.character
        with self.db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            self._check(c, snap)
            if (active_slots(c, char, drafts=True) != snap.slots
                    or _promises(c, char, snap.session, snap.branch) != snap.promises):
                raise StaleFragment()
            dependencies = plan["facts_read"]
            if dependencies:
                current = c.execute("SELECT " + ",".join(_FACT_FIELDS) + " FROM memory_items WHERE character_id=? "
                                    "AND id IN (SELECT value FROM json_each(?))", (char,json.dumps(list(dependencies))))
                if {r["id"]:fact_snapshot(r) for r in current} != dependencies:
                    raise StaleFragment()
            if plan["sources_read"] != _sources(c,snap,plan["sources_read"]):
                raise StaleFragment()
            changed_ids = set()
            for row in plan["new"]:
                item, text, cues, vector = row
                if item["id"].startswith("song_") and not c.execute(
                    "SELECT 1 FROM song_performances WHERE id=? AND character_id=? AND session_id=? AND branch_id=? "
                    "AND outcome='completed'", (item["id"][5:], char, snap.session, snap.branch)).fetchone():
                    raise StaleFragment()
                self._insert(c, "memory_items", dict(item, character_id=char, created_at=now, updated_at=now))
                changed_ids.add(item["id"])
                c.execute("INSERT INTO memory_items_fts VALUES(?,?,?,?)", (item["id"], char, text, cues))
                if vector:
                    c.execute("INSERT INTO memory_vectors(memory_id,character_id,embedding_blob,embedding_dim,"
                              "embedding_model,updated_at) VALUES(?,?,?,512,?,?)", (item["id"], char, *vector, now))
            for old, changes in plan["updates"]:
                setters = [("stability_days=min(3650,stability_days+?)" if k=="stability_days" else f"{k}=?")
                           for k in changes]
                cursor = c.execute("UPDATE memory_items SET " + ",".join(setters)
                                   + ",updated_at=? WHERE id=? AND character_id=? AND user_locked=0 "
                                   "AND superseded_by IS NULL", (*changes.values(), now, old["id"], char))
                if not cursor.rowcount:
                    raise StaleFragment()
                if changes.keys() - {"evidence_count"}:
                    changed_ids.add(old["id"])
            for slot in plan["slots"]:
                current = next((r for r in snap.slots if r["id"] == slot["id"]), None)
                if current:
                    c.execute("UPDATE core_profile_slots SET status=?,evidence_count=?,evidence_dates_json=?,"
                              "evidence_refs_json=?,updated_at=? WHERE id=? AND user_locked=0",
                              (*[slot[k] for k in ("status","evidence_count","evidence_dates_json","evidence_refs_json")],
                               now, slot["id"]))
                else:
                    self._insert(c, "core_profile_slots", dict(slot, character_id=char, created_at=now, updated_at=now))
            validate_protected_profile(c, char)
            for promise in plan["promises"]:
                if not c.execute("SELECT 1 FROM open_promises WHERE character_id=? AND session_id=? "
                                 "AND content=? AND julianday(trigger_at)=julianday(?)",
                                 (char,snap.session,promise["content"],promise["trigger_at"])).fetchone():
                    self._insert(c, "open_promises", dict(promise, character_id=char, session_id=snap.session,
                                                         created_at=now, updated_at=now))
            for rid in plan["resolved"]:
                c.execute("UPDATE open_promises SET status='resolved',updated_at=? WHERE id=? AND character_id=? "
                          "AND session_id IN ('',?) AND status IN ('pending','notified')", (now,rid,char,snap.session))
            archived = c.execute("""UPDATE memory_items SET is_archived_dormant=1,updated_at=? WHERE character_id=?
                AND source_type='live' AND category='one_off_event' AND importance<=2 AND recall_count=0
                AND user_locked=0 AND is_archived_dormant=0 AND julianday(COALESCE(NULLIF(source_date,''),created_at))
                < julianday(?) RETURNING id""", (now,char,archive_before))
            changed_ids.update(r[0] for r in archived)
            snap.guards.commit(c, char, now, snap.session, snap.branch)
            fields = plan["state"].copy()
            for key in snap.disabled:
                fields.pop(key, None)
            if "emotional_afterglow" in snap.disabled:
                fields.pop("afterglow_sentiment", None)
                fields.pop("afterglow_expires_at", None)
            self._write_state(c, snap, now, fields)
        if changed_ids:
            self.db.maintenance.invalidate_retrieval(char, rows=changed_ids)
