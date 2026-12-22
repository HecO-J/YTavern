"""Protect human decisions during background memory extraction.

Match a specific claim and its citations, not the entire message. Never send
these fingerprints to the model. Suggestions are deliberately outside the
searchable memory corpus and are committed with the consolidated fragment.
"""
from __future__ import annotations

from collections import defaultdict
import json
import re
import unicodedata

from backend.storage.db import utc_now_iso
from backend.storage.repositories.promise_delivery import PRIMARY_PROMISE_SCOPE
from backend.storage.repositories.recall_turns import signature


def _plain(text):
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return re.sub(r"\s+", "", text).strip("。.!！")


def _topic(row):
    topic = _plain(row.get("topic_cluster"))
    # Two facts can share an umbrella label ("饮食偏好") and even a source
    # message. Use a single more specific cue if the title isn't in the claim.
    if topic not in _plain(row["text_full"]) or not topic:
        try:
            cues = row.get("cue_tags") or json.loads(row.get("cue_tags_json") or "[]")
        except (ValueError, TypeError):
            cues = []
        if isinstance(cues,list) and len(cues)==1 and isinstance(cues[0],str):
            topic = _plain(cues[0])
    return "" if topic in {"general", "通用", "其他"} else topic


def protected_match(prior, new):
    if prior["subject_scope"] != new["subject_scope"]:
        return False
    if _plain(prior["text_full"]) == _plain(new["text_full"]):
        return True
    topic = _topic(prior)
    return bool(topic and topic == _topic(new))


def _identity(kind, row):
    text = row["text_full"] if kind == "live" else row["content"]
    subject = row.get("subject_scope", "") if kind == "live" else ""
    # An appointment with the same title but a new date needs confirmation,
    # not automatic rejection as a duplicate.
    time = row.get("trigger_at", "") if kind == "promise" else ""
    claim = signature([kind, subject, _plain(text), time])
    if kind == "promise":
        topic = _plain(text)
    else:
        topic = _topic(row) if kind == "live" else ""
    if not topic:
        return claim, ""
    return claim, signature([kind, subject, topic])


def _sources(kind, row):
    if kind == "promise":
        if row.get("source_msg_id"):
            yield signature(["appointment", row["source_msg_id"]])
        return
    try:
        refs = json.loads(row.get("evidence_refs_json") or "[]")
    except (ValueError, TypeError):
        return
    for ref in refs if isinstance(refs, list) else ():
        if kind == "slot" and isinstance(ref, str):
            yield signature(["item", ref])
        elif isinstance(ref, dict) and ref.get("origin_digest") and not ref.get("inferred"):
            yield signature(["message", ref["origin_digest"]])


def remember_guard(conn, character_id, kind, row):
    """Run before the old text and its verifiable source references are lost."""
    if kind not in {"live", "slot", "promise"}:
        return
    fact, topic = _identity(kind, row)
    stamp = utc_now_iso()
    conn.executemany("""
        INSERT OR IGNORE INTO memory_guards(character_id,kind,record_id,fact_key,source_key,topic_key,updated_at)
        VALUES(?,?,?,?,?,?,?)
    """, [(character_id, kind, row["id"], fact, key, topic, stamp)
          for key in set(_sources(kind, row)) or {""}])


def _target(conn, kind, params):
    """Only suggest against a currently eligible row on this character's timeline."""
    if kind == "promise":
        return conn.execute(f"""
            SELECT * FROM open_promises WHERE character_id=:character AND id=:id AND {PRIMARY_PROMISE_SCOPE}
            AND status IN ('pending','notified') AND (expires_at='' OR julianday(expires_at)>julianday(:now))
        """, params).fetchone()
    if kind == "slot":
        return conn.execute("""
            SELECT * FROM core_profile_slots WHERE character_id=:character AND id=:id
            AND status IN ('active','draft') AND NOT EXISTS (SELECT 1 FROM memory_control
                WHERE character_id=:character AND kind='slot' AND record_id=:id AND (disabled OR historical))
        """, params).fetchone()
    if kind != "live":
        return None
    visited = set()
    while params["id"] not in visited:
        visited.add(params["id"])
        row = conn.execute("""
            SELECT m.*,mc.historical FROM memory_items m LEFT JOIN memory_control mc
                ON m.character_id=mc.character_id AND mc.kind='live' AND m.id=mc.record_id
            WHERE m.character_id=:character AND m.id=:id AND m.source_type='live'
            AND COALESCE(mc.disabled,0)=0 AND COALESCE(mc.historical,0)<>2
        """, params).fetchone()
        if not row:
            return None
        if not row["superseded_by"]:
            return None if row["historical"] or row["is_archived_dormant"] else row
        params["id"] = row["superseded_by"]
    return None


class GuardedClaims:
    """One operation's decisions captured at the same version as the input messages."""

    def __init__(self, conn, character):
        self.exact = defaultdict(list)
        self.by_topic = {}
        self.pending = {}
        for kind, rid, fact, source, topic in conn.execute("""
                SELECT kind,record_id,fact_key,source_key,topic_key FROM memory_guards
                WHERE character_id=? ORDER BY updated_at DESC,record_id""", (character,)):
            self.exact[fact].append((source, rid))
            if topic:
                self.by_topic.setdefault(topic, rid)

    def allows(self, kind, row):
        fact, topic = _identity(kind, row)
        matches = self.exact.get(fact)
        if matches:
            sources = set(_sources(kind, row))
            if any(source in sources or (not source and not sources) for source, _ in matches):
                return False
            # Prior wording with new evidence is a suggestion, never a silent rewrite.
            self.suggest(kind, matches[0][1], row)
            return False
        if topic and topic in self.by_topic:
            self.suggest(kind, self.by_topic[topic], row)
            return False
        return True

    def suggest(self, kind, rid, row):
        self.pending[kind, rid] = dict(row)

    def commit(self, conn, character, now, session, branch):
        for (kind, rid), row in self.pending.items():
            target = _target(conn, kind, dict(character=character, id=rid, now=now, session=session, branch=branch))
            if target is None or _identity(kind, dict(target))[0] == _identity(kind,row)[0]:
                continue
            text = row["text_full"] if kind == "live" else row["content"]
            conn.execute("""
                INSERT INTO memory_suggestions(character_id,kind,record_id,content,payload_json,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(character_id,kind,record_id) DO UPDATE SET
                content=excluded.content,payload_json=excluded.payload_json,updated_at=excluded.updated_at
            """, (character, kind, target["id"], text, json.dumps(row, ensure_ascii=False), now))
