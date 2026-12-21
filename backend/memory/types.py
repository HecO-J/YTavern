# -*- coding: utf-8 -*-
"""记忆系统纯数据契约与向量嵌入开放抽象基类。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple


class EmbeddingProvider:
    """向量嵌入可插拔抽象基类（支持本地 CPU int8 ONNX 模型或外部 Embeddings 服务）。"""

    model_name: str = "fts5_bm25"
    dimension: int = 0

    def is_ready(self) -> bool:
        return False

    def embed(self, texts: List[str]) -> Optional[List[List[float]]]:
        return None


@dataclass
class CapsuleMatch:
    id: str
    summary_text: str
    score: float
    start_seq: int
    end_seq: int
    matched_keywords: Tuple[str, ...] = field(default_factory=tuple)
    source: str = "fts5"
