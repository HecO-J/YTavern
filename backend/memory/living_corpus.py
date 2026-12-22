"""Load active character indexes and prepare missing document vectors away from chat threads."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic

import numpy as np

from backend.core.logging_setup import get_logger
from backend.memory.retrieval_index import CharacterIndex, unit_vector
from backend.memory.seed_memory import SeedPack, load_seed_pack
from backend.storage.repositories.library_schema import library_revision, seed_hash
from backend.storage.repositories.memory_v2_repo import segment_memory_text
from backend.storage.repositories.sleep_repo import RuntimeReader


LOW_MOOD_ANCHORS = ("今天压力太大好难受", "被骂了心情很低落想哭", "最近好焦虑睡不着", "感觉撑不住了好累",
                    "工作和生活让我喘不过气，连着忙了好几个晚上，累得快撑不下去。", "身边一个能说心事的人都没有",
                    "我下班就一个人呆坐着，什么都不想干，很想有人陪我说会儿话。",
                    "最近事堆在一起，胸口像压着一块石头。")
_LOG = get_logger("memory.living_corpus")


@dataclass
class _Loaded:
    seeds: SeedPack
    library_version: int
    revision: tuple = ()
    index: CharacterIndex | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    worker: threading.Thread | None = None
    attempted: tuple = ()


def _managed_seeds(conn, character, original, seed_only):
    """Return an independent view. Only an unmodified, complete package can write an NPZ."""
    if not original.rows:
        return original
    columns = "record_id, disabled" if seed_only else "record_id, disabled, original_hash, override_text"
    controls = {r["record_id"]: r for r in conn.execute(
        f"SELECT {columns} FROM memory_control WHERE character_id=? AND kind='seed'", (character,))}
    if not controls:
        return original
    rows, vectors = [], dict(original.vectors)
    changed = False
    for row in original.rows:
        rid = row["id"]
        rule = controls.get(rid)
        if rule and rule["disabled"]:
            changed = True
            vectors.pop(rid, None)
            continue
        if (not seed_only and rule and rule["override_text"] and seed_hash(row) == rule["original_hash"]):
            # Drop old topic cues, dates and embedding. The usage shadow still belongs to the original.
            text = rule["override_text"]
            body, cues = segment_memory_text(text, text, [])
            row = dict(row, _original_seed=row, text_full=text, embed_text=text, text_fuzzy="",
                       topic_cluster=rid, cue_tags_json="[]", segmented_text=body, segmented_cues=cues,
                       event_year=None, event_date=None, source_date="", user_locked=1)
            row.pop("cue_policy", None)
            changed = True
            vectors.pop(rid, None)
        rows.append(row)
    return SeedPack(rows=rows, vectors=vectors) if changed else original


class LivingCorpora:
    def __init__(self, repo, embedder):
        self.repo, self.embedder = repo, embedder
        self.reader = RuntimeReader(repo.db)
        self._lock = threading.RLock()
        self._loaded = {}
        self._threads = set()
        self.anchors = None
        self._anchors_lock = threading.Lock()
        self._closed = False

    def _version(self, character, seed_only):
        if not seed_only:
            return self.reader.library_version(character)
        # A stand-alone temporary chat must not pin a database handle or open
        # the primary conversation's persistent mood reader.
        with self.repo.db.connect() as conn:
            return library_revision(conn, character)

    @contextmanager
    def open(self, pack, seed_enabled, *, seed_only=False, prepare_vectors=True):
        maintenance = self.repo.db.maintenance
        with maintenance.connection(), self._lock:
            if self._closed:
                raise RuntimeError("记忆检索已关闭")
            scope = (pack.id, pack.pack_root, pack.user_data_dir, pack.seed_memory_dir, seed_enabled)
            key = (*scope, seed_only)
            revision = ((*maintenance.memory_revision(pack.id), 0, 0) if seed_only
                        else maintenance.retrieval_revision(pack.id))
            state = self._loaded.get(key)
            if state and (state.revision[:2] != revision[:2]
                          or state.library_version != self._version(pack.id, seed_only)):
                self._discard(state)
                state = None
            if state is None:
                seeds = load_seed_pack(pack if seed_enabled else None, self.embedder.model_name)
                with self.repo.db.connect() as conn:
                    conn.execute("BEGIN")
                    version = library_revision(conn, pack.id)
                    seeds = _managed_seeds(conn, pack.id, seeds, seed_only)
                state = _Loaded(seeds, version)
                self._loaded[key] = state
            if state.index is None or state.revision[:3] != revision[:3]:
                self._refresh_index(pack.id, state, revision, seed_only)
            if state.revision and state.revision[3] != revision[3]:
                state.index.usage.update(self.repo.recall_usage(pack.id))
            state.revision = revision
            if prepare_vectors and self.embedder.is_ready() and not state.worker and state.attempted != revision[:3]:
                missing = [(r["id"], r["embed_text"], r["source_type"]) for i, r in enumerate(state.index.rows)
                           if i not in state.index.vector_positions]
                state.attempted = revision[:3]
                if missing or self.anchors is None:
                    worker = threading.Thread(target=self._prepare, args=(pack.id, state, missing, revision[:2]),
                                              name="living-memory-embeddings", daemon=True)
                    state.worker = worker
                    self._threads.add(worker)
                    worker.start()
            yield state.index, (*revision, state.library_version)

    def _refresh_index(self, character_id, state, revision, seed_only):
        model = self.embedder.model_name
        if state.index and not seed_only:
            maintenance = self.repo.db.maintenance
            row_ids = maintenance.changed_index_rows(character_id, state.revision[2], revision[2])
            if row_ids:
                # Read each vector and its displayed text from the same WAL snapshot.
                rows = self.repo.retrieval_rows(character_id, model, row_ids)
                if (len(rows) == len(row_ids) and all(r["source_type"] == "live" for r in rows)
                        and maintenance.retrieval_revision(character_id)[:3] == revision[:3]):
                    try:
                        state.index.refresh(rows)
                    except Exception:
                        state.index.close()
                        state.index = None
                        raise
                    return
        stored = [] if seed_only else self.repo.retrieval_rows(character_id, model)
        index = CharacterIndex(character_id, stored, state.seeds)
        if state.index:
            state.index.close()
        state.index = index

    def _prepare(self, character_id, state, missing, revision):
        complete = False
        try:
            with self._anchors_lock:
                if self.anchors is None and not state.cancelled.is_set():
                    vectors = self.embedder.embed(list(LOW_MOOD_ANCHORS))
                    if vectors is not None:
                        prepared = [unit_vector(v) for v in vectors]
                        if len(prepared) == 8 and all(v is not None for v in prepared):
                            self.anchors = np.asarray(prepared, dtype=np.float32)
            documents_complete = True
            seed_vectors = {}
            for start in range(0, len(missing), 4):
                if state.cancelled.is_set():
                    return
                batch = missing[start:start+4]
                values = self.embedder.embed([text for _, text, _ in batch])
                if values is None or len(values) != len(batch) or state.cancelled.is_set():
                    return
                live = []
                for (rid, text, source), value in zip(batch, values):
                    vec = unit_vector(value)
                    if vec is None:
                        documents_complete = False
                    elif source == "seed":
                        seed_vectors[rid] = vec
                    else:
                        live.append((rid, text, vec.astype("<f4", copy=False).tobytes()))
                if live:
                    self.repo.save_prepared_vectors(character_id, self.embedder.model_name, live, revision)
            if seed_vectors and not state.cancelled.is_set():
                vectors = {**state.seeds.vectors, **seed_vectors}
                if state.seeds._pack is None:
                    # Management views can be partial or private. Keep their entire cache in RAM.
                    state.seeds.vectors = vectors
                elif not state.seeds.write_vectors(vectors):
                    return
                with self._lock:
                    if not state.cancelled.is_set() and state.index:
                        index = state.index
                        index.update_vectors({index.by_storage_id[f"seed:{character_id}:{rid}"]: vec
                                              for rid, vec in seed_vectors.items()})
            complete = documents_complete and self.anchors is not None
        except Exception as exc:
            _LOG.warning("后台准备记忆向量失败，文字检索仍可用：%s", exc)
        finally:
            with self._lock:
                if not complete:
                    state.attempted = ()
                self._threads.discard(threading.current_thread())
                state.worker = None

    def wait_ready(self, timeout=60):
        deadline = monotonic() + timeout
        with self._lock:
            threads = tuple(self._threads)
        for thread in threads:
            thread.join(max(0, deadline - monotonic()))
        return all(not t.is_alive() for t in threads)

    @staticmethod
    def _discard(state):
        state.cancelled.set()
        if state.index:
            state.index.close()

    def clear(self):
        with self._lock:
            self.reader.clear()
            for state in self._loaded.values():
                self._discard(state)
            self._loaded.clear()

    def close(self):
        with self._lock:
            self._closed = True
            self.clear()
            self.reader.clear(close=True)
            threads = tuple(self._threads)
        for thread in threads:
            thread.join()
