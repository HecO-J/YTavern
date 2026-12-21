# -*- coding: utf-8 -*-
"""GPT-SoVITS v2ProPlus 常驻推理核心：预缓存 EmotionTensorPack、连续 ref08 加权 ge 混合与跨句惯性平滑。"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import librosa
import numpy as np
import soundfile as sf
import torch

from backend.core.logging_setup import get_logger
from backend.core.paths import (
    APP_ROOT,
    TMP_TTS_YAML,
    configure_offline_and_loopback_env,
    gsv_working_dir,
    inject_gsv_sys_path,
    resolve_default_v2pp_weights,
    resolve_engine_layout,
)
from backend.voice.base import BaseTTSEngine, EmotionRecipe, SynthesizedClip
from backend.voice.gsv_utils import (
    _decode_vits_with_ge,
    _detect_lang,
    _force_g2pw_cpu_before_import,
    _normalize_dbfs,
    _resolve_device_and_half,
    _t2s_infer_cancellable,
    _trim_edges_and_fade,
)

_LOGGER = get_logger("voice.gsv")
CN_RE = re.compile(r"[\u4e00-\u9fff]")
ENG_RE = re.compile(r"[A-Za-z]")


@dataclass
class EmotionTensorPack:
    """内存预缓存的单个情绪参考特征包，避免切情绪时重跑 CNHubert/SV/读盘。"""

    recipe: EmotionRecipe
    prompt_semantic: torch.Tensor
    prompt_phones: List[int]
    prompt_bert: torch.Tensor
    prompt_norm_text: str
    ge: torch.Tensor  # [1, 512, 1]


class GSVV2ProPlusEngine(BaseTTSEngine):
    """线程安全锁定的 GPT-SoVITS v2ProPlus 常驻单实例推理引擎。"""

    engine_id = "gsv"

    def __init__(
        self, app_root: Path = APP_ROOT, *, gsv_root: Optional[Path] = None,
        gpt_weights: Optional[Path] = None, sovits_weights: Optional[Path] = None,
        recipe_wav_resolver: Optional[Callable[[EmotionRecipe], Path]] = None,
    ) -> None:
        self.app_root = app_root
        self.layout = resolve_engine_layout(app_root, gsv_root=gsv_root)
        if gpt_weights is None or sovits_weights is None:
            default_gpt, default_sovits = resolve_default_v2pp_weights(self.layout)
            gpt_weights = gpt_weights or default_gpt
            sovits_weights = sovits_weights or default_sovits
        self.gpt_path, self.sovits_path = gpt_weights.resolve(), sovits_weights.resolve()
        self._recipe_wav_resolver = recipe_wav_resolver
        self._gpu_lock = threading.Lock()
        self._packs: Dict[str, EmotionTensorPack] = {}
        self._anchor_id = "default_warm"
        self.tts: Any = None
        self.sampling_rate = 32000

    def ensure_loaded(self) -> None:
        if self.tts is not None:
            return
        configure_offline_and_loopback_env(self.layout)
        inject_gsv_sys_path(self.layout)
        _force_g2pw_cpu_before_import()

        with gsv_working_dir(self.layout):
            from GPT_SoVITS.TTS_infer_pack.TTS import TTS, TTS_Config

            device, is_half = _resolve_device_and_half()
            TMP_TTS_YAML.parent.mkdir(parents=True, exist_ok=True)
            tts_cfg = TTS_Config(
                {
                    "custom": {
                        "device": device,
                        "is_half": is_half,
                        "version": "v2ProPlus",
                        "t2s_weights_path": str(self.gpt_path),
                        "vits_weights_path": str(self.sovits_path),
                        "bert_base_path": str(self.layout.bert_dir),
                        "cnhuhbert_base_path": str(self.layout.cnhubert_dir),
                    }
                }
            )
            tts_cfg.configs_path = str(TMP_TTS_YAML)
            self.tts = TTS(tts_cfg)
            self.sampling_rate = int(self.tts.configs.sampling_rate)

    @torch.no_grad()
    def warmup(self, recipes: Dict[str, EmotionRecipe], anchor_id: str = "default_warm") -> None:
        self.ensure_loaded()
        self._anchor_id = anchor_id
        with self._gpu_lock:
            self._packs.clear()
            for eid, rec in recipes.items():
                wav_path = (self._recipe_wav_resolver(rec) if self._recipe_wav_resolver is not None
                            else self.app_root / rec.ref_wav_rel).resolve()
                if not wav_path.is_file():
                    raise FileNotFoundError(f"参考音不存在: {wav_path}")
                info = sf.info(str(wav_path))
                if not (3.3 <= info.duration <= 9.2):
                    raise ValueError(f"参考音 {wav_path.name} 时长 {info.duration:.2f}s 不在安全区间 [3.3, 9.2]s")

                with gsv_working_dir(self.layout):
                    wav16k, _ = librosa.load(str(wav_path), sr=16000)
                    zero_wav = np.zeros(
                        int(self.tts.configs.sampling_rate * 0.3),
                        dtype=np.float16 if self.tts.configs.is_half else np.float32,
                    )
                    w16 = torch.from_numpy(wav16k).to(self.tts.configs.device)
                    zw = torch.from_numpy(zero_wav).to(self.tts.configs.device)
                    if self.tts.configs.is_half:
                        w16 = w16.half()
                        zw = zw.half()
                    w16_cat = torch.cat([w16, zw]).unsqueeze(0)
                    hubert_feat = self.tts.cnhuhbert_model.model(w16_cat)["last_hidden_state"].transpose(1, 2)
                    codes = self.tts.vits_model.extract_latent(hubert_feat)
                    prompt_semantic = codes[0, 0].to(self.tts.configs.device)

                    spec, sv_audio = self.tts._get_ref_spec(str(wav_path))
                    spec = spec.to(dtype=self.tts.precision, device=self.tts.configs.device)
                    sv_emb = self.tts.sv_model.compute_embedding3(sv_audio) if self.tts.is_v2pro else None

                    vits = self.tts.vits_model
                    refer_lengths = torch.LongTensor([spec.size(2)]).to(spec.device)
                    refer_mask = torch.unsqueeze(
                        torch.arange(spec.size(2), device=spec.device).unsqueeze(0) < refer_lengths.unsqueeze(1), 1
                    ).to(spec.dtype)
                    ge = vits.ref_enc(spec[:, :704] * refer_mask, refer_mask)
                    if vits.is_v2pro and sv_emb is not None:
                        ge = ge + vits.sv_emb(sv_emb).unsqueeze(-1)
                        ge = vits.prelu(ge)

                    ptxt = rec.ref_text.strip()
                    if ptxt and ptxt[-1] not in ("。", "！", "？", ".", "!", "?"):
                        ptxt += "。"
                    plang = _detect_lang(ptxt)
                    p_phones, p_bert, p_norm = self.tts.text_preprocessor.segment_and_extract_feature_for_text(
                        ptxt, plang, self.tts.configs.version
                    )

                self._packs[eid] = EmotionTensorPack(
                    recipe=rec,
                    prompt_semantic=prompt_semantic,
                    prompt_phones=p_phones,
                    prompt_bert=p_bert.to(dtype=self.tts.precision, device=self.tts.configs.device),
                    prompt_norm_text=p_norm,
                    ge=ge.detach(),
                )

    def get_vram_status(self) -> Dict[str, float]:
        if not torch.cuda.is_available():
            return {"free_mb": 0.0, "total_mb": 0.0}
        free_b, total_b = torch.cuda.mem_get_info(0)
        return {"free_mb": round(free_b / 1048576, 1), "total_mb": round(total_b / 1048576, 1)}

    def _resolve_anchor_blended_ge(self, pack: EmotionTensorPack, anchor_pack: EmotionTensorPack, alpha_override: Optional[float] = None) -> torch.Tensor:
        alpha = pack.recipe.anchor_alpha if alpha_override is None else max(0.0, min(1.0, float(alpha_override)))
        if alpha > 0.0 and pack is not anchor_pack:
            return (1.0 - alpha) * pack.ge + alpha * anchor_pack.ge
        return pack.ge

    @torch.no_grad()
    def synthesize_sentence(
        self,
        text: str,
        emotion_id: str,
        speed: Optional[float] = None,
        anchor_alpha: Optional[float] = None,
        seed: int = 42,
        cancel_event: Optional[threading.Event] = None,
        max_retries: int = 3,
        prev_emotion_id: Optional[str] = None,
        prev_speed: Optional[float] = None,
        transition_smoothing: float = 0.0,
        lora_enabled: Optional[bool] = None,
    ) -> SynthesizedClip:
        self.ensure_loaded()
        if not self._packs:
            raise RuntimeError("TTS 引擎尚未调用 warmup() 预热参考情绪包")

        pack = self._packs.get(emotion_id) or self._packs.get(self._anchor_id) or next(iter(self._packs.values()))
        anchor_pack = self._packs.get(self._anchor_id, pack)
        rec = pack.recipe

        ge_blend = self._resolve_anchor_blended_ge(pack, anchor_pack, anchor_alpha)
        smooth = max(0.0, min(0.85, float(transition_smoothing or 0.0)))

        if prev_emotion_id and prev_emotion_id != rec.id and smooth > 0.0:
            prev_pack = self._packs.get(prev_emotion_id)
            if prev_pack is not None:
                ge_prev = self._resolve_anchor_blended_ge(prev_pack, anchor_pack, anchor_alpha)
                if ge_prev.shape == ge_blend.shape:
                    inertia = min(0.68, smooth * 0.90)
                    ge_blend = (1.0 - inertia) * ge_blend + inertia * ge_prev

        use_speed = rec.default_speed if speed is None else max(0.75, min(1.30, float(speed)))
        if prev_speed is not None and smooth > 0.0 and speed is None:
            max_delta = 0.045 + (1.0 - min(1.0, smooth / 0.45)) * 0.06
            use_speed = max(0.75, min(1.30, max(prev_speed - max_delta, min(prev_speed + max_delta, use_speed))))

        clean_target = text.strip()
        if clean_target and clean_target[-1] not in ("。", "！", "？", ".", "!", "?", "…"):
            clean_target += "。"
        t_lang = _detect_lang(clean_target)
        cn_cnt = max(1, len(CN_RE.findall(clean_target)) + len(ENG_RE.findall(clean_target)) // 3)
        max_dur = max(11.0, cn_cnt * 0.62)

        with self._gpu_lock:
            if cancel_event is not None and cancel_event.is_set():
                return SynthesizedClip(self.sampling_rate, np.zeros(0, dtype=np.float32), 0, 0, True, rec.id)

            from GPT_SoVITS.TTS_infer_pack.TTS import set_seed

            t_phones, t_bert, _ = self.tts.text_preprocessor.segment_and_extract_feature_for_text(
                clean_target, t_lang, self.tts.configs.version
            )
            t_bert = t_bert.to(dtype=self.tts.precision, device=self.tts.configs.device)
            all_bert = torch.cat([pack.prompt_bert, t_bert], dim=1)
            all_phones = torch.LongTensor(pack.prompt_phones + t_phones).to(self.tts.configs.device)
            batch_phones = torch.LongTensor(t_phones).unsqueeze(0).to(self.tts.configs.device)
            prompt = pack.prompt_semantic.unsqueeze(0).to(self.tts.configs.device)
            x_lens = torch.LongTensor([all_phones.shape[-1]]).to(self.tts.configs.device)

            best_audio: Optional[np.ndarray] = None
            tries = 0
            for attempt in range(max_retries):
                if cancel_event is not None and cancel_event.is_set():
                    return SynthesizedClip(self.sampling_rate, np.zeros(0, dtype=np.float32), 0, tries, True, rec.id)

                tries = attempt + 1
                cur_seed = seed + attempt * 101
                cur_temp = rec.temperature if attempt == 0 else max(0.35, rec.temperature - 0.08 * attempt)
                cur_k = rec.top_k if attempt == 0 else max(10, rec.top_k - 3 * attempt)
                set_seed(cur_seed)

                y_list, idx_list = _t2s_infer_cancellable(
                    self.tts.t2s_model,
                    [all_phones],
                    x_lens,
                    prompt,
                    [all_bert],
                    top_k=cur_k,
                    top_p=rec.top_p,
                    early_stop_num=int(self.tts.configs.hz * self.tts.configs.max_sec),
                    temperature=cur_temp,
                    repetition_penalty=1.35,
                    cancel_event=cancel_event,
                )
                if y_list is None or idx_list is None:
                    return SynthesizedClip(self.sampling_rate, np.zeros(0, dtype=np.float32), 0, tries, True, rec.id)

                idx_val = int(idx_list[0] or 0)
                if idx_val <= 0:
                    continue
                pred_sem = y_list[0][-idx_val:].unsqueeze(0).unsqueeze(0)
                o = _decode_vits_with_ge(self.tts.vits_model, pred_sem, batch_phones, ge_blend, speed=use_speed)
                raw_wav = o.detach()[0, 0, :].float().cpu().numpy()
                clean_wav = _trim_edges_and_fade(raw_wav, self.sampling_rate)
                best_audio = clean_wav
                dur = len(clean_wav) / self.sampling_rate
                if 0.45 <= dur <= max_dur:
                    break

            if torch.cuda.is_available() and (torch.cuda.mem_get_info(0)[0] / 1048576) < 1200.0:
                torch.cuda.empty_cache()

            if best_audio is None:
                _LOGGER.error("连续 %d 次合成未返回有效音频 (emotion=%s, chars=%d)", max_retries, rec.id, len(clean_target))
                raise RuntimeError("语音合成连续多次未生成有效音频段，请重试或缩短句长")

            eff_dbfs = rec.target_dbfs
            if smooth > 0.0:
                compress = min(0.70, smooth * 1.8)
                eff_dbfs = -20.0 + (rec.target_dbfs + 20.0) * (1.0 - compress)
                eff_dbfs = max(-20.8, min(-19.2, eff_dbfs))
            norm_wav = _normalize_dbfs(best_audio, target_dbfs=eff_dbfs, sr=self.sampling_rate)
            dur_ms = int(round(len(norm_wav) / self.sampling_rate * 1000))
            return SynthesizedClip(self.sampling_rate, norm_wav, dur_ms, tries, False, rec.id)
