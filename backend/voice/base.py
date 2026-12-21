# -*- coding: utf-8 -*-
"""TTS 引擎抽象接口、情绪配方结构与语音产出结果契约。"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, Optional

import numpy as np


@dataclass(frozen=True)
class EmotionRecipe:
    """单个情绪配方的声明式描述（支持相对主参考路径、多参考音池与原生指令引导）。"""

    id: str
    label: str
    ref_wav_rel: str
    ref_text: str
    anchor_alpha: float = 0.25  # 0.0=纯情绪参考，1.0=完全偏向默认底座
    default_speed: float = 1.0
    temperature: float = 0.50
    top_k: int = 15
    top_p: float = 0.65
    target_dbfs: float = -20.0
    default_pause_ms: int = 320
    description: str = ""
    instruct_text: str = ""
    instruct_llm_scale: float = 0.5
    alt_refs: tuple[tuple[str, str], ...] = ()
    cosyvoice_pause_ms: Optional[int] = None


@dataclass
class SynthesizedClip:
    sample_rate: int
    audio: np.ndarray  # float32 [-1.0, 1.0]
    duration_ms: int
    tries: int = 1
    cancelled: bool = False
    emotion_id: str = "default_warm"


class BaseTTSEngine:
    """所有语音后端适配器必须实现的统一接口（禁止向外界暴露无锁 run）。"""

    engine_id = "custom"

    def warmup(self, recipes: Dict[str, EmotionRecipe], anchor_id: str = "default_warm") -> None:
        raise NotImplementedError

    def synthesize_sentence(
        self,
        text: str,
        emotion_id: str,
        speed: Optional[float] = None,
        anchor_alpha: Optional[float] = None,
        seed: int = 42,
        cancel_event: Optional[threading.Event] = None,
        prev_emotion_id: Optional[str] = None,
        prev_speed: Optional[float] = None,
        transition_smoothing: float = 0.0,
        lora_enabled: Optional[bool] = None,
    ) -> SynthesizedClip:
        raise NotImplementedError

    def get_vram_status(self) -> Dict[str, float]:
        return {"free_mb": 0.0, "total_mb": 0.0}

    def request_stop(self) -> None:
        """通知正在预热的引擎中断工作，不阻塞事件循环。资源仍由 close 回收。"""

    def close(self) -> None:
        """服务关闭时释放本引擎拥有的外部资源。"""
