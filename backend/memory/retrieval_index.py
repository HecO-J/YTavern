"""One character's resident float32 matrix, pre-segmented full text and cue links."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter

import numpy as np


def unit_vector(value):
    if value is None:
        return None
    try:
        vec = np.frombuffer(value, dtype="<f4") if isinstance(value, bytes) else np.asarray(value, dtype=np.float32)
    except (ValueError, TypeError):
        return None
    if vec.shape != (512,) or not np.isfinite(vec).all():
        return None
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else None


def _confirmed_live(row):
    return bool(row and row["source_type"] == "live" and row["confidence"] == "confirmed"
                and not row["superseded_by"] and not row.get("historical") and not row["is_archived_dormant"])


class CharacterIndex:
    def __init__(self, character_id, stored, seeds):
        self.rows = []
        self.tokens = []
        self.cues = []
        self.term_frequency = Counter()
        self.cue_frequency = Counter()
        self.usage = {}
        self.by_storage_id = {}
        self.source_counts = {"seed": 0, "live": 0}
        self.confirmed_live = 0
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.executescript("""
            CREATE VIRTUAL TABLE docs USING fts5(body, cues, stable_id UNINDEXED);
            CREATE TABLE links(cue TEXT, pos INTEGER, PRIMARY KEY(cue,pos)) WITHOUT ROWID;
        """)
        vectors = {}
        overlays = {r["id"]: r for r in stored if r["source_type"] == "seed"}
        live = [r for r in stored if r["source_type"] == "live"]
        for raw in [*live, *seeds.rows]:
            row = dict(raw)
            seed = row["source_type"] == "seed"
            rid = row["id"]
            # The same inherited seed can belong to multiple characters, each with its own recall history.
            row["storage_id"] = f"seed:{character_id}:{rid}" if seed else rid
            vec = unit_vector(seeds.vectors.get(rid) if seed else row.pop("embedding_blob", None))
            pos = self._put_row(row)
            if seed and row["storage_id"] in overlays:
                self.usage[row["storage_id"]] = overlays[row["storage_id"]]
            if vec is not None:
                vectors[pos] = vec
        self.db.commit()
        self._pack_vectors(vectors)

    def _put_row(self, row):
        rid = row["storage_id"]
        pos = self.by_storage_id.get(rid)
        old = None
        if pos is None:
            pos = self.by_storage_id[rid] = len(self.rows)
            self.rows.append(row)
            self.tokens.append(frozenset())
            self.cues.append(())
            self.source_counts[row["source_type"]] += 1
        else:
            old = self.rows[pos]
            self.rows[pos] = row
        self.usage[rid] = row
        self.confirmed_live += _confirmed_live(row) - _confirmed_live(old)
        if old and all(old[k] == row[k] for k in ("segmented_text", "segmented_cues", "cue_tags_json")):
            return pos
        if old:
            self.db.execute("DELETE FROM docs WHERE rowid=?", (pos + 1,))
            self.db.executemany("DELETE FROM links WHERE cue=? AND pos=?", ((tag, pos) for tag in self.cues[pos]))
            for counts, previous in ((self.term_frequency, self.tokens[pos]), (self.cue_frequency, self.cues[pos])):
                counts.subtract(previous)
                for term in previous:
                    if not counts[term]:
                        del counts[term]
        body, cues = row["segmented_text"], row["segmented_cues"]
        self.tokens[pos] = frozenset((body + " " + cues).casefold().split())
        self.cues[pos] = tuple(dict.fromkeys(json.loads(row["cue_tags_json"])))
        self.term_frequency.update(self.tokens[pos])
        self.cue_frequency.update(self.cues[pos])
        self.db.execute("INSERT INTO docs(rowid,body,cues,stable_id) VALUES(?,?,?,?)",
                        (pos + 1, body, cues, row["source_type"] + ":" + row["id"]))
        self.db.executemany("INSERT INTO links VALUES(?,?)", ((tag, pos) for tag in self.cues[pos]))
        return pos

    def _pack_vectors(self, vectors):
        positions = sorted(vectors, key=lambda p: (self.rows[p]["source_type"], self.rows[p]["id"]))
        self.positions = np.asarray(positions, dtype=np.intp)
        self.vector_positions = {pos: offset for offset, pos in enumerate(positions)}
        self.matrix = np.ascontiguousarray([vectors[p] for p in positions], dtype=np.float32).reshape(-1, 512)
        self.matrix.flags.writeable = False

    def update_vectors(self, changes):
        updates = {}
        for pos, raw in changes.items():
            vec = unit_vector(raw)
            offset = self.vector_positions.get(pos)
            if (offset is None and vec is not None) or (offset is not None and not np.array_equal(vec, self.matrix[offset])):
                updates[pos] = vec
        if not updates:
            return
        if all(pos in self.vector_positions and vec is not None for pos, vec in updates.items()):
            matrix = self.matrix.copy()
            for pos, vec in updates.items():
                matrix[self.vector_positions[pos]] = vec
            matrix.flags.writeable = False
            self.matrix = matrix
            return
        vectors = dict(zip(self.positions, self.matrix))
        for pos, vec in updates.items():
            if vec is None:
                vectors.pop(pos, None)
            else:
                vectors[pos] = vec
        self._pack_vectors(vectors)

    def refresh(self, rows):
        """Refresh owned live rows and vector blobs under the corpus lock."""
        changes = {}
        with self.db:
            for raw in rows:
                row = dict(raw, storage_id=raw["id"])
                blob = row.pop("embedding_blob", None)
                changes[self._put_row(row)] = blob
        self.update_vectors(changes)

    def lexical(self, terms, blocked):
        """One MATCH, with separate top-20 lists for eligible hits and inspection of rejected hits."""
        if not terms:
            return {}
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in dict.fromkeys(terms))
        if not blocked:
            rows = self.db.execute("SELECT rowid,-bm25(docs) FROM docs WHERE docs MATCH ? "
                                   "ORDER BY rank,stable_id LIMIT 20", (match,))
        else:
            rows = self.db.execute("""
                WITH matches AS MATERIALIZED (
                    SELECT rowid AS nr,-bm25(docs) AS score,stable_id FROM docs WHERE docs MATCH ?
                ), numbered AS (
                    SELECT nr, score, row_number() OVER (
                        PARTITION BY nr IN (SELECT value FROM json_each(?)) ORDER BY score DESC,stable_id
                    ) AS place FROM matches
                ) SELECT nr,score FROM numbered WHERE place<=20
                """, (match, json.dumps([p+1 for p in blocked])))
        return {nr-1: max(0.0, score) for nr, score in rows}

    def neighbors(self, pos):
        tags = self.cues[pos]
        if not tags:
            return []
        return [r[0] for r in self.db.execute("SELECT DISTINCT pos FROM links WHERE cue IN "
                                               "(SELECT value FROM json_each(?)) AND pos<>? ORDER BY pos",
                                               (json.dumps(tags), pos))]

    def semantic(self, query):
        sims = np.full(len(self.rows), np.nan, dtype=np.float32)
        if self.positions.size and query is not None:
            sims[self.positions] = self.matrix @ query
        return sims

    def close(self):
        self.db.close()
