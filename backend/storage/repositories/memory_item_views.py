"""Snapshot reads for browsing live items together with a character's factory memories."""
from collections import defaultdict
import json
import re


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


def browse_items(db, character_id, seeds, *, source, category, state, query):
    needle = query.strip().casefold()
    cases = {"current": "NULLIF(superseded_by,'') IS NULL AND NOT is_archived_dormant",
             "dormant": "NULLIF(superseded_by,'') IS NULL AND is_archived_dormant",
             "superseded": "NULLIF(superseded_by,'') IS NOT NULL"}
    factory = []
    for row in seeds:
        item_state = "superseded" if row["superseded_by"] else "dormant" if row["is_archived_dormant"] else "current"
        if (category and row["category"] != category) or (state and item_state != state):
            continue
        if not needle or _contains(needle, row["text_full"], row["embed_text"], row["topic_cluster"], row["cue_tags_json"]):
            factory.append(row)

    with db.connect() as conn:
        conn.execute("BEGIN")
        live = []
        if source != "seed":
            sql = "SELECT * FROM memory_items WHERE character_id=? AND source_type='live'"
            args = [character_id]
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
            live = [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]
        return live + _with_usage(conn, character_id, factory)


def item_history(db, character_id, item_id, seeds):
    factory = {r["id"]: r for r in seeds}
    with db.connect() as conn:
        conn.execute("BEGIN")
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
        rows.update((r["id"], r) for r in _with_usage(conn, character_id, [factory[r] for r in family if r in factory]))
        return [rows[rid] for rid in reversed(family)]
