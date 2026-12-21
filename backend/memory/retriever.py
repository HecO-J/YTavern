# -*- coding: utf-8 -*-
"""可插拔胶囊检索引擎：SQLite FTS5 + jieba BM25、纯向量余弦及 Hybrid RRF 融合检索。"""
from __future__ import annotations

import json
import logging
import math
import struct
from threading import Event
from abc import ABC, abstractmethod
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from backend.memory.types import CapsuleMatch, EmbeddingProvider
from backend.storage.repositories.memory_repo import MemoryRepository

_LOGGER = logging.getLogger(__name__)

_STOP_TOKENS = frozenset({"我们", "你们", "他们", "这个", "那个", "什么", "怎么", "为什么", "因为", "所以", "如果", "就是", "还是", "觉得", "时候", "今天", "昨天", "一下", "一点"})


def _tokenize_zh(text: str) -> List[str]:
    import jieba

    jieba.setLogLevel(logging.INFO)
    tokens = [w.strip() for w in jieba.cut(text or "") if w.strip()]
    out = [t for t in tokens if len(t) >= 2 and t not in _STOP_TOKENS]
    if not out:
        out = [t for t in tokens if t.isalnum() and t not in _STOP_TOKENS]
    return out


def _estimate_zh_tokens(text: str) -> int:
    return max(12, int(len(text or "") * 0.72) + 8)


def pack_vector_blob(vec: Sequence[float]) -> bytes:
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *[float(x) for x in vec])


def unpack_vector_blob(blob: Optional[bytes], expected_dim: int = 0) -> Optional[List[float]]:
    if not isinstance(blob, bytes) or not blob or len(blob) % 4:
        return None
    count = len(blob) // 4
    if count <= 0 or (expected_dim > 0 and count != expected_dim):
        return None
    values = list(struct.unpack(f"<{count}f", blob))
    return values if all(map(math.isfinite, values)) and any(values) else None


def _keywords(row: dict) -> list[str]:
    try:
        values = json.loads(row.get("keywords_json") or "[]")
    except (ValueError, TypeError):
        return []
    return [str(k) for k in values] if isinstance(values, list) else []


_FLOAT32_MAX = float(np.finfo(np.float32).max)


def _checked_vector(vector, dimension: int) -> list[float]:
    """Keep the provider's precision, but only accept rows storable as SQLite float32 blobs."""
    try:
        if not len(vector) or (dimension > 0 and len(vector) != dimension):
            return []
        values = list(map(float, vector))
        if not all(map(math.isfinite, values)) or max(map(abs, values)) > _FLOAT32_MAX:
            return []
        return values if math.hypot(*values) > 1e-9 else []
    except (TypeError, ValueError, OverflowError):
        return []


def embed_texts(provider: EmbeddingProvider, texts: list[str]) -> list[list[float]] | None:
    """A temporarily unavailable model must not prevent a text search or a save."""
    try:
        vectors = provider.embed(texts)
        if vectors is not None and len(vectors) == len(texts):
            dimension = getattr(provider, "dimension", 0)
            return [_checked_vector(vector, dimension) for vector in vectors]
    except Exception as exc:
        _LOGGER.warning("记忆暂时无法计算向量，已保留原文 (%s)", type(exc).__name__)
    return None


def capsule_batches(provider: EmbeddingProvider, rows: list[dict], cancel: Event | None = None):
    """Group similar lengths so a long note can't pad a whole history to 512 tokens."""
    documents = [(row, (row["summary_text"] + " " + " ".join(_keywords(row))).strip()) for row in rows]
    documents.sort(key=lambda pair: len(pair[1]))
    start = 0
    while start < len(documents):
        if cancel is not None and cancel.is_set():
            return
        length = len(documents[start][1])
        end = start + 1
        while (end < min(start + 8, len(documents))
               and len(documents[end][1]) <= min(160, max(48, length * 2))):
            end += 1
        batch = documents[start:end]
        start = end
        vectors = embed_texts(provider, [text for _, text in batch])
        if vectors is None or (cancel is not None and cancel.is_set()):
            return
        ready = [(row, vector) for (row, _), vector in zip(batch, vectors) if vector]
        if ready:
            yield ready


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-9 or nb <= 1e-9:
        return 0.0
    return dot / (na * nb)


class BaseCapsuleRetriever(ABC):
    @abstractmethod
    def retrieve(
        self,
        repo: MemoryRepository,
        session_id: str,
        pool: List[Dict[str, Any]],
        query_text: str,
        top_k: int,
        min_score: float,
        max_tokens: int,
        *, read_only: bool = False,
    ) -> List[CapsuleMatch]:
        """从候选池中召回最相关的记忆胶囊并受 Token 预算约束。"""


def _apply_budget(items: List[CapsuleMatch], top_k: int, max_tokens: int) -> List[CapsuleMatch]:
    selected: List[CapsuleMatch] = []
    used_tok = 0
    budget = max(120, int(max_tokens))
    for c in items:
        cost = _estimate_zh_tokens(c.summary_text)
        if selected and used_tok + cost > budget:
            continue
        selected.append(c)
        used_tok += cost
        if len(selected) >= max(1, top_k):
            break
    return selected


class FTS5BM25Retriever(BaseCapsuleRetriever):
    """结合 SQLite FTS5 bm25() 候选召回与 jieba 关键词 TF 精排。"""

    def retrieve(
        self,
        repo: MemoryRepository,
        session_id: str,
        pool: List[Dict[str, Any]],
        query_text: str,
        top_k: int,
        min_score: float,
        max_tokens: int,
        *, read_only: bool = False,
    ) -> List[CapsuleMatch]:
        q_list = _tokenize_zh(query_text)
        if not q_list or not pool:
            return []
        q_tokens = Counter(q_list)
        fts_scores = repo.search_fts_scores(session_id, list(dict.fromkeys(q_list)))

        scored: List[CapsuleMatch] = []
        for r in pool:
            cid = str(r["id"])
            kws_list = [k for k in _keywords(r) if k.strip()]
            doc_text = f"{r['summary_text']} {' '.join(kws_list)}"
            d_tokens = Counter(_tokenize_zh(doc_text))
            if not d_tokens and cid not in fts_scores:
                continue

            inter = sorted(set(q_tokens.keys()) & set(d_tokens.keys()))
            cos = 0.0
            if inter:
                num = sum(q_tokens[w] * d_tokens[w] for w in inter)
                denom = math.sqrt(sum(v * v for v in q_tokens.values())) * math.sqrt(sum(v * v for v in d_tokens.values()))
                cos = num / (denom + 1e-9)

            fts_s = fts_scores.get(cid, 0.0)
            blended = max(cos, 0.55 * cos + 0.45 * fts_s) if (cos > 0 or fts_s > 0) else 0.0
            if blended >= min_score:
                matched_kws = tuple(dict.fromkeys(inter + [k for k in kws_list if k in query_text]))
                scored.append(
                    CapsuleMatch(
                        id=cid,
                        summary_text=str(r["summary_text"]),
                        score=round(blended, 3),
                        start_seq=int(r["start_seq"]),
                        end_seq=int(r["end_seq"]),
                        matched_keywords=matched_kws[:6],
                        source="fts5",
                    )
                )

        scored.sort(key=lambda c: c.score, reverse=True)
        return _apply_budget(scored, top_k, max_tokens)


def _stored_scores(pool: list[dict], query: list[float]) -> dict[str, float]:
    """Compute in float64 in bounded blocks, preserving the original ranking order."""
    scores = {}
    dim = len(query)
    q = np.asarray(query, dtype=np.float64)
    norm = np.linalg.norm(q)
    if not np.isfinite(norm) or norm <= 1e-9:
        return scores
    for start in range(0, len(pool), 256):
        rows = [r for r in pool[start:start + 256] if r.get("embedding_dim") == dim
                and isinstance(r.get("embedding_blob"), bytes) and len(r["embedding_blob"]) == 4 * dim]
        if not rows:
            continue
        raw = b"".join(r["embedding_blob"] for r in rows)
        matrix = np.frombuffer(raw, dtype="<f4").reshape(-1, dim).astype(np.float64)
        lengths = np.sqrt(np.einsum("ij,ij->i", matrix, matrix))
        valid = (lengths > 1e-9) & np.isfinite(lengths)
        dots = np.einsum("ij,j->i", matrix, q)
        sims = np.divide(dots, norm * lengths, where=valid, out=np.zeros_like(dots))
        scores.update((row["id"], float(sim)) for row, sim, ok in zip(rows, sims, valid) if ok)
    return scores


class DenseVectorRetriever(BaseCapsuleRetriever):
    """基于本地 CPU ONNX 模型（或自定义 EmbeddingProvider）的语义余弦检索。"""

    def __init__(self, embedder: EmbeddingProvider) -> None:
        self.embedder = embedder

    def retrieve(
        self,
        repo: MemoryRepository,
        session_id: str,
        pool: List[Dict[str, Any]],
        query_text: str,
        top_k: int,
        min_score: float,
        max_tokens: int,
        *, read_only: bool = False,
    ) -> List[CapsuleMatch]:
        if not pool or not query_text.strip() or not self.embedder.is_ready():
            return []
        revision = repo.db.maintenance.restore_revision
        q_vecs = embed_texts(self.embedder, [query_text])
        if not q_vecs or not q_vecs[0]:
            return []
        q_vec = q_vecs[0]
        scores = _stored_scores(pool, q_vec)
        missing = [row for row in pool if row["id"] not in scores]
        for batch in capsule_batches(self.embedder, missing):
            prepared = []
            for row, vec in batch:
                if len(vec) == len(q_vec):
                    scores[row["id"]] = _cosine(q_vec, vec)
                    if not read_only:
                        prepared.append((row, pack_vector_blob(vec)))
            if prepared:
                repo.save_prepared_embeddings(prepared, self.embedder.model_name, revision)

        eff_threshold = max(0.32, min(0.65, min_score + 0.12))
        scored = []
        for row in pool:
            sim = scores.get(row["id"])
            if sim is not None and sim >= eff_threshold:
                scored.append(CapsuleMatch(
                    id=str(row["id"]), summary_text=str(row["summary_text"]), score=round(sim, 3),
                    start_seq=int(row["start_seq"]), end_seq=int(row["end_seq"]),
                    matched_keywords=tuple(_keywords(row)[:4]), source="onnx_vec",
                ))

        scored.sort(key=lambda c: c.score, reverse=True)
        return _apply_budget(scored, top_k, max_tokens)


class HybridRRFusionRetriever(BaseCapsuleRetriever):
    """混合倒排融合（FTS5 + jieba BM25 与 CPU ONNX 语义向量 RRF 融合）。"""

    def __init__(self, embedder: EmbeddingProvider) -> None:
        self.fts = FTS5BM25Retriever()
        self.dense = DenseVectorRetriever(embedder)

    def retrieve(
        self,
        repo: MemoryRepository,
        session_id: str,
        pool: List[Dict[str, Any]],
        query_text: str,
        top_k: int,
        min_score: float,
        max_tokens: int,
        *, read_only: bool = False,
    ) -> List[CapsuleMatch]:
        if not self.dense.embedder.is_ready():
            return self.fts.retrieve(repo, session_id, pool, query_text, top_k, min_score, max_tokens)

        fts_hits = self.fts.retrieve(repo, session_id, pool, query_text, max(6, top_k * 2), max(0.15, min_score * 0.7), max_tokens * 2)
        vec_hits = self.dense.retrieve(repo, session_id, pool, query_text, max(6, top_k * 2),
                                       min_score, max_tokens * 2, read_only=read_only)
        if not vec_hits:
            return _apply_budget([c for c in fts_hits if c.score >= min_score], top_k, max_tokens)
        if not fts_hits:
            return _apply_budget(vec_hits, top_k, max_tokens)

        by_id: Dict[str, CapsuleMatch] = {}
        rrf_scores: Dict[str, float] = {}
        k_rrf = 30.0

        for rank, item in enumerate(vec_hits):
            by_id[item.id] = item
            rrf_scores[item.id] = rrf_scores.get(item.id, 0.0) + 1.15 / (k_rrf + rank + 1)

        for rank, item in enumerate(fts_hits):
            if item.id in by_id:
                existing = by_id[item.id]
                by_id[item.id] = CapsuleMatch(
                    id=existing.id,
                    summary_text=existing.summary_text,
                    score=existing.score,
                    start_seq=existing.start_seq,
                    end_seq=existing.end_seq,
                    matched_keywords=tuple(dict.fromkeys(list(item.matched_keywords) + list(existing.matched_keywords)))[:6],
                    source="hybrid_rrf",
                )
            else:
                by_id[item.id] = item
            rrf_scores[item.id] = rrf_scores.get(item.id, 0.0) + 1.0 / (k_rrf + rank + 1)

        fused: List[CapsuleMatch] = []
        max_possible = 2.15 / (k_rrf + 1.0)
        for cid, rrf in rrf_scores.items():
            base = by_id[cid]
            norm_rrf = min(0.99, rrf / max_possible)
            final_score = round(max(base.score * 0.85, norm_rrf), 3)
            fused.append(
                CapsuleMatch(
                    id=base.id,
                    summary_text=base.summary_text,
                    score=final_score,
                    start_seq=base.start_seq,
                    end_seq=base.end_seq,
                    matched_keywords=base.matched_keywords,
                    source=base.source,
                )
            )
        fused.sort(key=lambda c: c.score, reverse=True)
        return _apply_budget(fused, top_k, max_tokens)
