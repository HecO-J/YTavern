# -*- coding: utf-8 -*-
"""零显存纯 CPU 中文向量嵌入引擎：基于 onnxruntime (CPUExecutionProvider) + tokenizers 运行 bge-small-zh-v1.5 int8。"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import List, Optional

import numpy as np

from backend.core.logging_setup import get_logger
from backend.core.paths import resolve_embedding_model_dir
from backend.memory.types import EmbeddingProvider

_LOGGER = get_logger("memory.onnx_embedder")


class OnnxEmbeddingProvider(EmbeddingProvider):
    """本地离线 CPU int8 中文语义向量嵌入器（512 维，L2 归一化）。"""

    def __init__(self, model_dir: Optional[Path] = None, max_length: int = 512) -> None:
        self._dir = Path(model_dir) if model_dir else resolve_embedding_model_dir()
        self.model_name = self._dir.name if self._dir else "bge-small-zh-v1.5-int8"
        self.dimension = 512
        self._max_length = max_length
        self._lock = threading.Lock()
        self._session = None
        self._tokenizer = None
        self._input_names: set[str] = set()
        if self._dir is not None:
            self._load_locked()

    def _load_locked(self) -> None:
        if self._dir is None:
            return
        tok_file = self._dir / "tokenizer.json"
        onnx_file = self._dir / "model_quantized.onnx"
        if not onnx_file.is_file():
            onnx_file = self._dir / "model.onnx"
        if not tok_file.is_file() or not onnx_file.is_file():
            return

        import onnxruntime as ort
        from tokenizers import Tokenizer

        tok = Tokenizer.from_file(str(tok_file))
        tok.enable_truncation(max_length=self._max_length)
        tok.enable_padding(pad_id=0, pad_token="[PAD]")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = min(4, max(2, (os.cpu_count() or 4) // 2))
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(str(onnx_file), sess_options=opts, providers=["CPUExecutionProvider"])

        out_shape = sess.get_outputs()[0].shape
        if len(out_shape) >= 3 and isinstance(out_shape[-1], int) and out_shape[-1] > 0:
            self.dimension = int(out_shape[-1])

        self._tokenizer = tok
        self._session = sess
        self._input_names = {i.name for i in sess.get_inputs()}
        _LOGGER.info("CPU ONNX 语义嵌入器就绪: %s (dim=%d, file=%s)", self.model_name, self.dimension, onnx_file.name)

    def is_ready(self) -> bool:
        return self._session is not None and self._tokenizer is not None

    def embed(self, texts: List[str]) -> Optional[List[List[float]]]:
        clean = [str(t or "").strip() for t in texts]
        if not clean or not self.is_ready():
            return None

        with self._lock:
            tok = self._tokenizer
            sess = self._session
            if tok is None or sess is None:
                return None

            encodings = tok.encode_batch(clean)
        input_ids = np.asarray([e.ids for e in encodings], dtype=np.int64)
        attention_mask = np.asarray([e.attention_mask for e in encodings], dtype=np.int64)
        feed = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in self._input_names:
            feed["token_type_ids"] = np.asarray([e.type_ids for e in encodings], dtype=np.int64)

        # CPU InferenceSession.Run accepts concurrent calls. A document batch must not hold the tokenizer lock.
        hidden = sess.run(None, feed)[0]
        cls_vecs = hidden[:, 0, :].astype(np.float32, copy=False)
        norms = np.linalg.norm(cls_vecs, axis=1, keepdims=True)
        return (cls_vecs / np.maximum(norms, 1e-9)).tolist()
