"""The accepted chat clock and single outstanding recall request for each character."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json


_SWIPE_HAS_RESPONSE = """(w.raw_content<>'' OR w.display_text<>'' OR w.thought_text<>''
                         OR w.prompt_tokens>0 OR w.cached_tokens>0 OR w.completion_tokens>0)"""


def signature(values) -> str:
    data = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _state(conn, character):
    return conn.execute("SELECT recall_turn,pending_recall FROM rolling_context_state WHERE character_id=?",
                        (character,)).fetchone()


def _accepted_turn(conn, character, session, branch, state):
    if state and state["recall_turn"] is not None:
        return state["recall_turn"]
    # Earlier databases had only per-item deadlines and visible chat history. A discarded,
    # hidden or superseded branch must not move the clock behind its last recorded recall.
    last_recall = conn.execute("""
        SELECT MAX(cooldown_until_turn - CASE category WHEN 'core_fact' THEN 4 WHEN 'milestone' THEN 4
                    WHEN 'inside_joke' THEN 8 ELSE 12 END) FROM memory_items
        WHERE character_id=? AND recall_count>0
        """, (character,)).fetchone()[0]
    answered = conn.execute(f"""
        SELECT COUNT(*) FROM messages a WHERE a.session_id=? AND a.branch_id=? AND a.role='assistant'
          AND a.is_hidden=0 AND (a.source='proactive' OR (a.source='chat' AND EXISTS (
              SELECT 1 FROM messages q WHERE q.branch_id=a.branch_id AND q.seq=a.seq-1
              AND q.role='user' AND q.is_hidden=0)))
          AND EXISTS (SELECT 1 FROM swipes w WHERE w.message_id=a.id AND {_SWIPE_HAS_RESPONSE})
        """, (session, branch)).fetchone()[0]
    return max(last_recall or 0, answered)


def _latest(conn, character, session, branch):
    return conn.execute("""
        SELECT a.id,a.seq,a.role,a.source,a.is_hidden,aw.id AS swipe,
               q.id AS question,q.seq AS question_seq,q.is_hidden AS question_hidden,
               qw.id AS question_swipe,qw.raw_content,qw.display_text,qw.attachments_json,
               COALESCE(r.last_settled_seq,-1) AS cursor
        FROM sessions s
        LEFT JOIN rolling_context_state r ON r.character_id=s.character_id
            AND r.primary_session_id IN ('',s.id) AND r.primary_branch_id IN ('',s.active_branch_id)
        LEFT JOIN messages a ON a.id=(SELECT id FROM messages WHERE branch_id=s.active_branch_id
                                     AND session_id=s.id ORDER BY seq DESC LIMIT 1)
        LEFT JOIN swipes aw ON aw.message_id=a.id AND aw.swipe_index=a.active_swipe_index
        LEFT JOIN messages q ON q.branch_id=a.branch_id AND q.session_id=a.session_id AND q.seq=a.seq-1 AND q.role='user'
        LEFT JOIN swipes qw ON qw.message_id=q.id AND qw.swipe_index=q.active_swipe_index
        WHERE s.character_id=? AND s.id=? AND s.active_branch_id=? AND s.is_primary_companion=1 AND s.is_test_session=0
        """, (character, session, branch)).fetchone()


def _input_digest(latest, message, swipe, source):
    if latest is None:
        return None
    if source == "proactive":
        # Proactive replies acquire their first message row only after a nonsilent response.
        return signature([latest["id"], latest["swipe"], latest["seq"]])
    if (latest["id"] != message or latest["swipe"] != swipe or latest["role"] != "assistant"
            or latest["source"] != "chat" or latest["is_hidden"] or not latest["question_swipe"]
            or latest["question_hidden"] or latest["question_seq"] <= latest["cursor"]):
        return None
    return signature([latest[name] for name in ("question", "question_swipe", "raw_content",
                                                 "display_text", "attachments_json")])


@dataclass
class RecallRequest:
    character: str
    session: str
    branch: str
    message: str
    swipe: str
    source: str
    number: int
    input_digest: str
    revision: tuple
    retry: bool
    receipt: str | None = None

    def still_open(self, conn):
        latest = _latest(conn, self.character, self.session, self.branch)
        return _input_digest(latest, self.message, self.swipe, self.source) == self.input_digest

    def claim(self, conn, stamp):
        if self.receipt is None or not self.still_open(conn):
            return False
        pending = self.receipt if self.source == "proactive" else ""
        return bool(conn.execute("""
            UPDATE rolling_context_state SET recall_turn=?,pending_recall=?,updated_at=?
            WHERE character_id=? AND recall_turn=? AND pending_recall=?
            """, (self.number, pending, stamp, self.character, self.number-1, self.receipt)).rowcount)


def _pending(state):
    if state and state["pending_recall"]:
        try:
            value = json.loads(state["pending_recall"])
        except (TypeError, ValueError):
            return {}
        if isinstance(value, dict):
            return value
    return {}


def reserve_user_recall(conn, session, branch, message):
    """Reserve the new question alongside its two message rows, before prompt or provider failures."""
    state = conn.execute("""
        INSERT INTO rolling_context_state(character_id,pending_recall,updated_at)
        SELECT character_id,?,last_user_interaction_at FROM sessions
        WHERE id=? AND active_branch_id=? AND is_primary_companion=1 AND is_test_session=0
        ON CONFLICT(character_id) DO UPDATE SET pending_recall=excluded.pending_recall
        RETURNING character_id,recall_turn
        """, (json.dumps({"message": message}), session, branch)).fetchone()
    if state and state["recall_turn"] is None:
        character = state["character_id"]
        number = _accepted_turn(conn, character, session, branch, state)
        conn.execute("UPDATE rolling_context_state SET recall_turn=? WHERE character_id=?", (number, character))


def discard_pending_recall(conn, session, branch, message, swipe):
    state = conn.execute("""
        SELECT r.character_id,r.pending_recall FROM rolling_context_state r JOIN sessions s USING(character_id)
        JOIN messages m ON m.session_id=s.id AND m.branch_id=s.active_branch_id
        JOIN swipes w ON w.message_id=m.id AND w.swipe_index=m.active_swipe_index
        WHERE s.id=? AND s.active_branch_id=? AND s.is_primary_companion=1 AND s.is_test_session=0
          AND m.id=? AND w.id=?
        """, (session, branch, message, swipe)).fetchone()
    if _pending(state).get("message") == message:
        conn.execute("UPDATE rolling_context_state SET pending_recall='' WHERE character_id=?", (state["character_id"],))


class RecallTurns:
    def __init__(self, db):
        self.db = db

    def read(self, character, session, branch, message, swipe, source, *, retry=False):
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            state = _state(conn, character)
            number = 1 + _accepted_turn(conn, character, session, branch, state)
            if not message or source not in ("chat", "proactive"):
                return number, None, None
            pending = _pending(state)
            if retry and (source != "chat" or pending.get("message") != message):
                return number, None, None
            digest = _input_digest(_latest(conn, character, session, branch), message, swipe, source)
            if digest is None:
                return number, None, None
            request = RecallRequest(character, session, branch, message, swipe, source, number, digest,
                                    self.db.maintenance.memory_revision(character), retry)
            previous = pending.get("selection") if retry and pending.get("input") == digest else None
            return number, request, previous

    def stage(self, request, selection, stamp, is_current):
        receipt = json.dumps({"message": request.message, "swipe": request.swipe, "input": request.input_digest,
                              "selection": selection}, separators=(",", ":"))
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = _state(conn, request.character)
            if (self.db.maintenance.memory_revision(request.character) != request.revision
                    or not is_current() or not request.still_open(conn)
                    or (request.retry and _pending(state).get("message") != request.message)
                    or (state and state["recall_turn"] not in (None, request.number-1))):
                return
            if request.source == "proactive":
                # Unsuccessful automatic replies leave no message to retry. Retain the user's pending selection.
                receipt = state["pending_recall"] if state else ""
            conn.execute("""
                INSERT INTO rolling_context_state(character_id,recall_turn,pending_recall,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(character_id) DO UPDATE SET recall_turn=excluded.recall_turn,
                    pending_recall=excluded.pending_recall,updated_at=excluded.updated_at
                """, (request.character, request.number-1, receipt, stamp))
            request.receipt = receipt


def detach_primary_recall(conn, session_id, stamp):
    previous = conn.execute("SELECT character_id,active_branch_id FROM sessions WHERE id=? "
                            "AND is_primary_companion=1 AND is_test_session=0", (session_id,)).fetchone()
    if previous:
        character = previous["character_id"]
        number = _accepted_turn(conn, character, session_id, previous["active_branch_id"], _state(conn, character))
        conn.execute("""
            INSERT INTO rolling_context_state(character_id,recall_turn,pending_recall,updated_at) VALUES(?,?,'',?)
            ON CONFLICT(character_id) DO UPDATE SET recall_turn=excluded.recall_turn,pending_recall=''
            """, (character, number, stamp))


def missing_recall_columns(conn):
    return {"recall_turn", "pending_recall"} - {row[1] for row in conn.execute("PRAGMA table_info(rolling_context_state)")}


def upgrade_recall_turns(conn, stamp):
    missing = missing_recall_columns(conn)
    if not missing:
        return
    if "recall_turn" in missing:
        conn.execute("ALTER TABLE rolling_context_state ADD COLUMN recall_turn INTEGER")
    if "pending_recall" in missing:
        conn.execute("ALTER TABLE rolling_context_state ADD COLUMN pending_recall TEXT NOT NULL DEFAULT ''")
    for session in conn.execute("SELECT id,character_id,active_branch_id FROM sessions WHERE is_primary_companion=1"):
        char, sid, branch = session["character_id"], session["id"], session["active_branch_id"]
        number = _accepted_turn(conn, char, sid, branch, _state(conn, char))
        latest = _latest(conn, char, sid, branch)
        pending = ""
        if latest and _input_digest(latest, latest["id"], latest["swipe"], "chat") and not conn.execute(
                f"SELECT 1 FROM swipes w WHERE w.message_id=? AND {_SWIPE_HAS_RESPONSE} LIMIT 1", (latest["id"],)).fetchone():
            pending = json.dumps({"message": latest["id"]})
        conn.execute("""
            INSERT INTO rolling_context_state(character_id,recall_turn,pending_recall,updated_at) VALUES(?,?,?,?)
            ON CONFLICT(character_id) DO UPDATE SET recall_turn=excluded.recall_turn,pending_recall=excluded.pending_recall
            """, (char, number, pending, stamp))
