"""Read character-pack memories and their optional local vector cache."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
import zipfile
import zlib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PureWindowsPath

import numpy as np

from backend.core.character_pack import CharacterPack, resolve_pack_seed_memory_dir
from backend.plugins.paths import safe_path
from backend.storage.repositories.memory_v2_repo import segment_memory_text


_SEED_ID = re.compile(r"seed_[0-9a-f]{12}")
_DIM = 512
_DEFAULTS = {
    "id": None, "source_type": "seed", "subject_scope": "user", "category": None, "durability": None,
    "text_full": None, "text_fuzzy": "", "embed_text": None, "topic_cluster": "general",
    "cue_tags_json": "[]", "event_year": None, "event_date": None, "source_date": "", "importance": 3,
    "confidence": "confirmed", "evidence_count": 1, "evidence_refs_json": "[]", "stability_days": 30.0,
    "last_recalled_at": "", "cooldown_until_turn": 0, "recall_count": 0, "superseded_by": None,
    "user_locked": 0, "is_archived_dormant": 0, "created_at": "", "updated_at": "",
}
_CHOICES = {
    "source_type": ("seed",),
    "subject_scope": ("self", "user", "shared", "third_party"),
    "category": ("core_fact", "milestone", "one_off_event", "background_fact", "inside_joke"),
    "durability": ("durable_trait", "temporary_state", "milestone_event"),
    "confidence": ("confirmed", "low_confidence"),
}
_PATH_ERRORS = (OSError, ValueError, RuntimeError)
_ARCHIVE_ERRORS = (*_PATH_ERRORS, TypeError, KeyError, EOFError, zipfile.BadZipFile, zlib.error)


def _json_list(value) -> list:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, list):
        raise ValueError("记忆条目中的列表格式无效")
    return parsed


def _seed_row(raw, character_id: str) -> dict | None:
    if not isinstance(raw, dict):
        return None
    row = {name: raw.get(name, default) for name, default in _DEFAULTS.items()}
    if not isinstance(row["id"], str) or not _SEED_ID.fullmatch(row["id"]):
        return None
    if any(row[name] not in values for name, values in _CHOICES.items()):
        return None
    if any(not isinstance(row[name], str) or not row[name].strip()
           for name in ("text_full", "embed_text", "topic_cluster")):
        return None
    if any(not isinstance(row[name], str)
           for name in ("text_fuzzy", "source_date", "last_recalled_at", "created_at", "updated_at")):
        return None
    if any(row[name] is not None and not isinstance(row[name], str) for name in ("event_date", "superseded_by")):
        return None
    if row["event_year"] is not None and type(row["event_year"]) is not int:
        return None
    if type(row["importance"]) is not int or not 1 <= row["importance"] <= 5:
        return None
    counters = ("evidence_count", "recall_count", "cooldown_until_turn")
    if any(type(row[name]) is not int or row[name] < 0 for name in counters):
        return None
    flags = ("is_archived_dormant", "user_locked")
    if any(type(row[name]) not in (int, bool) or row[name] not in (0, 1) for name in flags):
        return None
    days = row["stability_days"]
    if type(days) not in (int, float) or not math.isfinite(days) or days <= 0:
        return None

    cues = _json_list(row["cue_tags_json"])
    if not all(isinstance(cue, str) for cue in cues):
        return None
    if raw.get("cue_policy") == "focused":
        if (row["subject_scope"] != "self" or not 1 <= len(cues) <= 12
                or not all(2 <= len(cue.strip()) <= 24 for cue in cues)):
            return None
        row["cue_policy"] = "focused"
    evidence = _json_list(row["evidence_refs_json"])
    row["cue_tags_json"] = json.dumps(cues, ensure_ascii=False)
    row["evidence_refs_json"] = json.dumps(evidence, ensure_ascii=False, allow_nan=False)
    # JSON permits escaped lone surrogates. SQLite text and API responses require UTF-8.
    for value in row.values():
        if isinstance(value, str):
            value.encode("utf-8")
    row["character_id"] = character_id
    return row


def _seed_rows(data, character_id: str) -> list[dict]:
    if not isinstance(data, list):
        return []
    rows = {}
    duplicates = set()
    for entry in data:
        try:
            row = _seed_row(entry, character_id)
        except (ValueError, OverflowError, RecursionError):
            continue
        if row is None:
            continue
        if row["id"] in rows:
            duplicates.add(row["id"])
        rows[row["id"]] = row
    # A vector addressed to a repeated ID cannot be attributed to either text.
    return [row for rid, row in rows.items() if rid not in duplicates]


def _unit_vectors(values, count: int) -> np.ndarray | None:
    matrix = np.asarray(values)
    if matrix.shape != (count, _DIM) or matrix.dtype.kind not in "fiu":
        return None
    matrix = matrix.astype(np.float64)
    scale = np.max(np.abs(matrix), axis=1, keepdims=True)
    if not np.isfinite(scale).all() or (scale <= 0).any():
        return None
    matrix /= scale
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    return np.ascontiguousarray(matrix, dtype=np.float32)


def _text(value):
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _read_vectors(directory: Path, name: str, model_id: str, expected: set[str],
                  source_digest: str | None = None) -> dict[str, np.ndarray]:
    try:
        with np.load(safe_path(directory, name), allow_pickle=False) as archive:
            dim = archive["dim"].item()
            if type(dim) is not int or dim != _DIM or _text(archive["model_id"].item()) != model_id:
                return {}
            if source_digest is not None and _text(archive["source_sha256"].item()) != source_digest:
                return {}
            ids = archive["ids"]
            if ids.shape != (len(expected),) or ids.dtype.kind not in "SU":
                return {}
            ordered = [_text(value) for value in ids.tolist()]
            if set(ordered) != expected:
                return {}
            matrix = _unit_vectors(archive["vectors"], len(ordered))
            return {} if matrix is None else dict(zip(ordered, matrix))
    except _ARCHIVE_ERRORS:
        return {}


@dataclass
class SeedPack:
    rows: list[dict] = field(default_factory=list)
    vectors: dict[str, np.ndarray] = field(default_factory=dict)
    _pack: CharacterPack | None = field(default=None, repr=False)
    _model_id: str = field(default="", repr=False)
    _source_digest: str = field(default="", repr=False)

    def write_vectors(self, vectors: dict) -> bool:
        """Publish a full cache for this model and the source revision used by the worker."""
        if self._pack is None or not self._model_id or not self.rows:
            return False
        ids = [row["id"] for row in self.rows]
        if set(vectors) != set(ids):
            return False
        root = self._pack.user_data_dir
        cache_name = f"tmp/seed_vec_cache/{self._pack.id}.npz"
        owned_temp = None
        try:
            matrix = _unit_vectors([vectors[rid] for rid in ids], len(ids))
            if matrix is None:
                return False
            target = safe_path(root, cache_name)
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_name = f"tmp/seed_vec_cache/.{uuid.uuid4().hex}.tmp"
            stage = safe_path(root, temp_name)
            with stage.open("xb") as stream:
                owned_temp = temp_name
                np.savez(stream, ids=ids, vectors=matrix, dim=_DIM, model_id=self._model_id,
                         source_sha256=self._source_digest)
            directory = resolve_pack_seed_memory_dir(self._pack)
            if directory is None:
                return False
            current = safe_path(directory, "seed_memories.json").read_bytes()
            if hashlib.sha256(current).hexdigest() != self._source_digest:
                return False
            try:
                os.replace(safe_path(root, temp_name), safe_path(root, cache_name))
            except PermissionError:
                # Windows can deny replacement while a peer reads an identical, newly built cache.
                cached = _read_vectors(root, cache_name, self._model_id, set(ids), self._source_digest)
                if not cached or not np.allclose([cached[rid] for rid in ids], matrix, rtol=1e-6, atol=1e-7):
                    return False
            else:
                owned_temp = None
        except _ARCHIVE_ERRORS:
            return False
        finally:
            if owned_temp is not None:
                try:
                    safe_path(root, owned_temp).unlink(missing_ok=True)
                except _PATH_ERRORS:
                    pass
        self.vectors = dict(zip(ids, matrix))
        return True


@lru_cache(maxsize=2)
def _validated_rows(character_id: str, source: bytes):
    return _seed_rows(json.loads(source.decode("utf-8-sig")), character_id)


def _read_seed_document(pack: CharacterPack | None):
    if pack is None or not pack.id or PureWindowsPath(pack.id).name != pack.id:
        return None
    try:
        directory = resolve_pack_seed_memory_dir(pack)
        if directory is None:
            return None
        source = safe_path(directory, "seed_memories.json").read_bytes()
        # Exact bytes also detect replacements with identical size and timestamp.
        # Search indexing adds fields to its rows, so never expose the cached dictionaries.
        return directory, source, [row.copy() for row in _validated_rows(pack.id, source)]
    except _PATH_ERRORS:
        return None


def read_seed_items(pack: CharacterPack) -> list[dict]:
    document = _read_seed_document(pack)
    return document[2] if document else []


def load_seed_pack(pack: CharacterPack | None, model_id: str) -> SeedPack:
    """Preload searchable seed rows even when no vector model or archive is available."""
    document = _read_seed_document(pack)
    if document is None:
        return SeedPack()
    directory, source, rows = document
    for row in rows:
        row["segmented_text"], row["segmented_cues"] = segment_memory_text(
            row["text_full"], row["embed_text"], json.loads(row["cue_tags_json"]))
    digest = hashlib.sha256(source).hexdigest()
    seeds = SeedPack(rows=rows, _pack=pack, _model_id=model_id, _source_digest=digest)
    if rows and model_id:
        ids = {row["id"] for row in rows}
        seeds.vectors = _read_vectors(directory, "seed_embeddings.npz", model_id, ids)
        if not seeds.vectors:
            seeds.vectors = _read_vectors(pack.user_data_dir, f"tmp/seed_vec_cache/{pack.id}.npz",
                                          model_id, ids, digest)
    return seeds
