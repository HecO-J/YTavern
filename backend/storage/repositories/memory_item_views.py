"""Snapshot reads for browsing live items together with a character's factory memories."""
from collections import defaultdict
from datetime import datetime, timezone
import json
import re

from backend.storage.repositories.sleep_repo import source_digest
from backend.storage.repositories.library_schema import seed_hash


_HAN_QUERY = re.compile(r"[\u4e00-\u9fff]+")


def _contains(needle, text, summary, topic, cues):
    return needle in " ".join((text, summary, topic, *json.loads(cues))).casefold()


def _with_usage(conn, character_id, seeds):
    if not seeds:
        return []
    prefix = f"seed:{character_id}:"
    usage = {rid: {"recall_count": count, "last_recalled_at": last} for rid, count, last in conn.execute("""
        SELECT id,recall_count,last_recalled_at FROM memory_items WHERE character_id=? AND source_type='seed'
        AND id IN (SELECT value FROM json_each(?))
        """, (character_id, json.dumps([prefix + r["id"] for r in seeds])))}
    return [{**row, **usage.get(prefix + row["id"], {})} for row in seeds]


def _visible_items(conn, character_id, seeds, personal):
    rows = conn.execute("""SELECT kind,record_id,disabled,historical,original_hash,override_text
                          FROM memory_control WHERE character_id=? AND kind IN ('seed','live')""",(character_id,))
    controls = {(r["kind"],r["record_id"]):dict(r) for r in rows}
    hidden = {rid for (kind,rid),rule in controls.items() if kind=="live" and (
              rule["disabled"] or rule["historical"]==2)}
    visible = []
    for row in seeds:
        rule=controls.get(("seed",row["id"]))
        if rule and rule["disabled"]:
            continue
        if personal and rule and rule["override_text"] and seed_hash(row)==rule["original_hash"]:
            text=rule["override_text"]
            row=dict(row,text_full=text,embed_text=text,topic_cluster=row["id"],cue_tags_json="[]",
                     event_date=None,event_year=None)
        visible.append(row)
    return visible,hidden


def browse_items(db, character_id, seeds, *, source, category, state, query, limit=None,personal=True):
    needle = query.strip().casefold()
    cases = {"current": "NULLIF(superseded_by,'') IS NULL AND NOT is_archived_dormant",
             "dormant": "NULLIF(superseded_by,'') IS NULL AND is_archived_dormant",
             "superseded": "NULLIF(superseded_by,'') IS NOT NULL"}
    with db.connect() as conn:
        conn.execute("BEGIN")
        seeds,hidden=_visible_items(conn, character_id, seeds,personal)
        factory = []
        for row in seeds:
            item_state = "superseded" if row["superseded_by"] else "dormant" if row["is_archived_dormant"] else "current"
            if (category and row["category"] != category) or (state and item_state != state):
                continue
            if not needle or _contains(needle, row["text_full"], row["embed_text"], row["topic_cluster"], row["cue_tags_json"]):
                factory.append(row)
        live = []
        if source != "seed":
            sql = "SELECT * FROM memory_items WHERE character_id=? AND source_type='live'"
            args = [character_id]
            if hidden:
                sql+=" AND id NOT IN (SELECT value FROM json_each(?))"
                args.append(json.dumps(sorted(hidden)))
            if state=="current":
                sql+=" AND NOT EXISTS (SELECT 1 FROM memory_control c WHERE c.character_id=memory_items.character_id AND c.kind='live' AND c.record_id=memory_items.id AND c.historical<>0)"
            if category:
                sql += " AND category=?"
                args.append(category)
            if state:
                sql += " AND " + cases[state]
            if needle:
                # Keep literal substrings, including spaces between fields or decoded tags.
                text = """text_full || ' ' || embed_text || ' ' || topic_cluster ||
                    COALESCE((SELECT ' ' || group_concat(value,' ') FROM json_each(cue_tags_json)), '')"""
                # Unicode case folding cannot introduce or change a unified Han ideograph.
                # Keep ordinary Chinese searches inside SQLite throughout the scan.
                if not _HAN_QUERY.fullmatch(needle):
                    conn.create_function("memory_casefold", 1, str.casefold, deterministic=True)
                    text = f"memory_casefold({text})"
                sql += f" AND instr({text}, ?) > 0"
                args.append(needle)
            sql += " ORDER BY id"
            if limit is not None:
                sql += " LIMIT ?"
                args.append(limit)
            live = [dict(r) for r in conn.execute(sql, args)]
        if limit is not None:
            factory = factory[:max(0, limit - len(live))]
        return live + _with_usage(conn, character_id, factory)


def _visible_evidence(conn, item, character_id, session_id, branch_id):
    """Only quote a verified active swipe in this exact primary conversation."""
    try:
        refs = json.loads(item["evidence_refs_json"])
    except (ValueError, TypeError):
        return []
    if not isinstance(refs, list):
        return []
    receipts = defaultdict(set)
    for ref in refs:
        if (isinstance(ref, dict) and not ref.get("inferred") and isinstance(ref.get("message_id"), str)
                and isinstance(ref.get("origin_digest"), str) and ref["origin_digest"]):
            receipts[ref["message_id"]].add(ref["origin_digest"])
    if not receipts:
        return []
    # Drive point lookups by the cited IDs. With an IN subquery SQLite can
    # instead walk the entire branch's message sequence just to find one quote.
    rows = conn.execute("""
        SELECT m.id, m.seq, m.role, m.created_at, w.id AS swipe_id, w.display_text, w.raw_content, w.attachments_json
        FROM sessions s JOIN branches b ON b.session_id=s.id AND b.id=s.active_branch_id
        CROSS JOIN json_each(?) receipt
        CROSS JOIN messages m ON m.id=receipt.value AND m.session_id=s.id AND m.branch_id=b.id
        JOIN swipes w ON w.message_id=m.id AND w.swipe_index=m.active_swipe_index
        WHERE s.character_id=? AND s.id=? AND b.id=? AND s.library_state='active'
          AND s.is_primary_companion=1 AND s.is_test_session=0 AND m.is_hidden=0
          AND m.role IN ('user','assistant')
        ORDER BY m.seq DESC
    """, (json.dumps(list(receipts)), character_id, session_id, branch_id))
    quotes = []
    for row in rows:
        if source_digest(character_id, session_id, branch_id, row) not in receipts[row["id"]]:
            continue
        # Never substitute raw model output, attachments or reasoning for visible chat.
        text = (row["display_text"] or "").strip()
        if not text:
            continue
        try:
            stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            day = (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).astimezone().date()
        except (ValueError, OverflowError, OSError):
            continue
        quotes.append({"date": day.isoformat(), "role": row["role"],
                       "text": text if len(text) <= 180 else text[:179] + "…"})
        if len(quotes) == 3:
            break
    return quotes[::-1]


def item_history(db, character_id, item_id, seeds, *, session_id=None, branch_id=None,personal=True):
    with db.connect() as conn:
        conn.execute("BEGIN")
        seeds,hidden=_visible_items(conn,character_id,seeds,personal)
        if item_id in hidden:
            return []
        factory = {r["id"]: r for r in seeds}
        # Current live items have no outgoing link. Only read edges, then fetch the requested family.
        links = dict(conn.execute("""
            SELECT id,superseded_by FROM memory_items WHERE character_id=? AND source_type='live'
            AND superseded_by IS NOT NULL ORDER BY id
            """, (character_id,)))
        links.update((rid, row["superseded_by"]) for rid, row in factory.items())

        def exists(rid):
            return rid in links or conn.execute(
                "SELECT 1 FROM memory_items WHERE character_id=? AND id=? AND source_type='live'",
                (character_id, rid)).fetchone() is not None

        if not exists(item_id):
            return []
        newest = item_id
        seen = set()
        while newest not in seen and (successor := links.get(newest)) and exists(successor):
            seen.add(newest)
            newest = successor

        parents = defaultdict(list)
        for rid, successor in links.items():
            if successor:
                parents[successor].append(rid)
        family = {}
        pending = [newest]
        while pending:
            rid = pending.pop()
            if rid not in family:
                family[rid] = None
                pending.extend(parents[rid])

        live_ids = [rid for rid in family if rid not in factory]
        rows = {r["id"]: r for r in conn.execute("""
            SELECT * FROM memory_items WHERE character_id=? AND source_type='live'
            AND id IN (SELECT value FROM json_each(?))
            """, (character_id, json.dumps(live_ids)))}
        if session_id and branch_id and item_id in rows:
            row = rows[item_id]
            rows[item_id] = dict(row, evidence=_visible_evidence(conn, row, character_id, session_id, branch_id))
        rows.update((r["id"], r) for r in _with_usage(conn, character_id, [factory[r] for r in family if r in factory]))
        return [rows[rid] for rid in reversed(family) if rid not in hidden]
