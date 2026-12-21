# -*- coding: utf-8 -*-
"""GPT-SoVITS v2ProPlus 底层声学处理、硬件 SM 自适应探测与步级可取消解码器工具。"""
from __future__ import annotations

import os
import re
import threading
from typing import Any, List, Optional, Tuple

import numpy as np
import torch
import torch.nn.functional as F

from backend.core.logging_setup import get_logger
from backend.voice.audio_post import normalize_dbfs as _normalize_dbfs

_LOGGER = get_logger("voice.gsv_utils")
ENG_RE = re.compile(r"[A-Za-z]")


def _force_g2pw_cpu_before_import() -> None:
    import onnxruntime as ort

    if getattr(ort.InferenceSession, "_yousa_cpu_patched", False):
        return
    orig_cls = ort.InferenceSession

    class _CpuG2pwSession(orig_cls):  # type: ignore[misc]
        _yousa_cpu_patched = True

        def __init__(self, path_or_bytes, sess_options=None, providers=None, *args, **kwargs):
            s = str(path_or_bytes).lower() if isinstance(path_or_bytes, (str, os.PathLike)) else ""
            if "g2pw" in s:
                providers = ["CPUExecutionProvider"]
            super().__init__(path_or_bytes, sess_options=sess_options, providers=providers, *args, **kwargs)

    ort.InferenceSession = _CpuG2pwSession  # type: ignore[assignment]


def _detect_lang(text: str) -> str:
    return "zh" if ENG_RE.search(text) else "all_zh"


def _trim_edges_and_fade(
    audio: np.ndarray,
    sr: int,
    thr_db: float = -46.0,
    keep_head_s: float = 0.025,
    keep_tail_s: float = 0.070,
    fade_ms: int = 15,
) -> np.ndarray:
    """非对称静音裁剪（前 25ms 干脆起音 + 尾 70ms 保护气音尾韵）叠加 Hann 柔滑淡入淡出。"""
    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    thr = 10.0 ** (thr_db / 20.0)
    idx = np.where(np.abs(audio) > thr)[0]
    if len(idx) > 0:
        s = max(0, int(idx[0]) - int(keep_head_s * sr))
        e = min(len(audio), int(idx[-1]) + 1 + int(keep_tail_s * sr))
        audio = audio[s:e]
    fade = min(int(fade_ms * sr / 1000), len(audio) // 6)
    if fade > 1:
        ramp = (0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, fade, dtype=np.float32)))).astype(np.float32)
        audio = audio.copy()
        audio[:fade] *= ramp
        audio[-fade:] *= ramp[::-1]
    return audio


def _resolve_device_and_half() -> Tuple[str, bool]:
    """跨 N 卡算力与空闲显存检测（GTX 16xx / Pascal 自动关闭半精度防爆音，低显存平滑回落 CPU）。"""
    if not torch.cuda.is_available():
        _LOGGER.info("未检测到 CUDA，语音引擎以 CPU float32 运行。")
        return "cpu", False
    try:
        free_b, total_b = torch.cuda.mem_get_info(0)
        free_mb = free_b / 1048576.0
        name = torch.cuda.get_device_name(0)
        major, _minor = torch.cuda.get_device_capability(0)
        if free_mb < 3500.0:
            _LOGGER.warning("显卡空闲显存 %.0f MB 低于 3.5GB（%s），自动回落至 CPU 推理以防 OOM。", free_mb, name)
            return "cpu", False
        is_half = True
        if major < 7 or any(gtx in name for gtx in ("1650", "1660", "1630", "1060", "1070", "1080", "MX", "P40", "P100")):
            is_half = False
            _LOGGER.info("检测到硬件 %s (SM %d.x)，已禁用半精度 is_half=False 防爆音与 NaN。", name, major)
        else:
            _LOGGER.info("语音引擎启用 CUDA: %s (SM %d.x, 空闲 %.0f/%.0f MB, half=%s)", name, major, free_mb, total_b / 1048576.0, is_half)
        return "cuda", is_half
    except Exception as exc:
        _LOGGER.warning("CUDA 探测失败 (%s)，回落 CPU 推理。", exc)
        return "cpu", False


def _decode_vits_with_ge(vits_model: Any, codes: torch.Tensor, text: torch.Tensor, ge: torch.Tensor, noise_scale: float = 0.5, speed: float = 1.0) -> torch.Tensor:
    """支持连续加权 ge_blend 注入而无需重新算 ref_enc/SV。"""
    y_lengths = torch.LongTensor([codes.size(2) * 2]).to(codes.device)
    text_lengths = torch.LongTensor([text.size(-1)]).to(text.device)

    quantized = vits_model.quantizer.decode(codes)
    if vits_model.semantic_frame_rate == "25hz":
        quantized = F.interpolate(quantized, size=int(quantized.shape[-1] * 2), mode="nearest")

    ge_in = ge.to(dtype=quantized.dtype, device=codes.device)
    ge_enc = vits_model.ge_to512(ge_in.transpose(2, 1)).transpose(2, 1) if vits_model.is_v2pro else ge_in
    x, m_p, logs_p, y_mask, _, _ = vits_model.enc_p(
        quantized,
        y_lengths,
        text,
        text_lengths,
        ge_enc,
        speed,
    )
    z_p = m_p + torch.randn_like(m_p) * torch.exp(logs_p) * noise_scale
    z = vits_model.flow(z_p, y_mask, g=ge_in, reverse=True)
    return vits_model.dec((z * y_mask)[:, :, :], g=ge_in)


def _t2s_infer_cancellable(
    t2s_model_wrapper: Any,
    x: List[torch.LongTensor],
    x_lens: torch.LongTensor,
    prompts: torch.LongTensor,
    bert_feature: List[torch.Tensor],
    top_k: int,
    top_p: float,
    early_stop_num: int,
    temperature: float,
    repetition_penalty: float,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[Optional[List[torch.Tensor]], Optional[List[int]]]:
    """支持步级轮询 cancel_event 的批尺寸=1 安全 T2S 解码（取消时优雅退出，不抛异常重载模型）。"""
    from AR.models.t2s_model import make_pad_mask_left, sample

    model = t2s_model_wrapper.model
    max_len = int(x_lens.max().item())
    x_list = []
    for x_item, bert_item in zip(x, bert_feature):
        xi = model.ar_text_embedding(x_item.unsqueeze(0))
        xi = xi + model.bert_proj(bert_item.transpose(0, 1).unsqueeze(0))
        xi = model.ar_text_position(xi).squeeze(0)
        if xi.shape[0] < max_len:
            xi = F.pad(xi, (0, 0, max_len - xi.shape[0], 0), value=0)
        x_list.append(xi)
    x_tensor = torch.stack(x_list, dim=0)

    y = prompts
    x_len = x_tensor.shape[1]
    y_emb = model.ar_audio_embedding(y)
    y_len = y_emb.shape[1]
    prefix_len = y.shape[1]
    y_lens = torch.LongTensor([y_len] * y_emb.shape[0]).to(x_tensor.device)
    y_pos = model.ar_audio_position(y_emb)
    xy_pos = torch.concat([x_tensor, y_pos], dim=1)

    bsz = x_tensor.shape[0]
    src_len = x_len + y_len
    y_pad_mask = make_pad_mask_left(y_lens, y_len)
    x_pad_mask = make_pad_mask_left(x_lens, max_len)
    padding_mask = torch.concat([x_pad_mask, y_pad_mask], dim=1)
    x_mask = F.pad(torch.zeros(x_len, x_len, dtype=torch.bool, device=x_tensor.device), (0, y_len), value=True)
    y_mask = F.pad(torch.triu(torch.ones(y_len, y_len, dtype=torch.bool, device=x_tensor.device), diagonal=1), (x_len, 0), value=False)
    causal_mask = torch.concat([x_mask, y_mask], dim=0).view(1, src_len, src_len).repeat(bsz, 1, 1).to(x_tensor.device)
    padding_mask = padding_mask.view(bsz, 1, src_len).repeat(1, src_len, 1)
    attn_mask = causal_mask.logical_or(padding_mask).unsqueeze(1).expand(-1, model.num_head, -1, -1).bool()

    y_list: List[Optional[torch.Tensor]] = [None] * bsz
    batch_idx_map = list(range(bsz))
    idx_list: List[Optional[int]] = [None] * bsz
    k_cache = None
    v_cache = None
    stop = False

    for idx in range(1500):
        if cancel_event is not None and (idx & 7) == 0 and cancel_event.is_set():
            return None, None
        if idx == 0:
            xy_dec, k_cache, v_cache = model.t2s_transformer.process_prompt(xy_pos, attn_mask, None)
        else:
            xy_dec, k_cache, v_cache = model.t2s_transformer.decode_next_token(xy_pos, k_cache, v_cache, attn_mask)

        logits = model.ar_predict_layer(xy_dec[:, -1])
        if idx == 0:
            attn_mask = F.pad(attn_mask[:, :, -1].unsqueeze(-2), (0, 1), value=False)
        else:
            attn_mask = F.pad(attn_mask, (0, 1), value=False)

        if idx < 11:
            logits = logits[:, :-1]

        samples = sample(logits, y, top_k=top_k, top_p=top_p, repetition_penalty=repetition_penalty, temperature=temperature)[0]
        y = torch.concat([y, samples], dim=1)
        tokens = torch.argmax(logits, dim=-1)

        reserved_idx = None
        if (model.EOS in samples[:, 0]) or (model.EOS in tokens):
            l = (samples[:, 0] == model.EOS).logical_or(tokens == model.EOS)
            removed = torch.where(l == True)[0].tolist()
            reserved_idx = torch.where(l == False)[0]
            for i in removed:
                bi = batch_idx_map[i]
                idx_list[bi] = idx
                y_list[bi] = y[i, :-1]
            batch_idx_map = [batch_idx_map[i] for i in reserved_idx.tolist()]

        if reserved_idx is not None:
            y = torch.index_select(y, dim=0, index=reserved_idx)
            attn_mask = torch.index_select(attn_mask, dim=0, index=reserved_idx)
            if k_cache is not None:
                for i in range(len(k_cache)):
                    k_cache[i] = torch.index_select(k_cache[i], dim=0, index=reserved_idx)
                    v_cache[i] = torch.index_select(v_cache[i], dim=0, index=reserved_idx)

        if (early_stop_num != -1 and (y.shape[1] - prefix_len) > early_stop_num) or idx == 1499:
            stop = True
            for i, bi in enumerate(batch_idx_map):
                idx_list[bi] = idx
                y_list[bi] = y[i, :-1]

        if None not in idx_list:
            stop = True
        if stop:
            break

        y_emb = model.ar_audio_embedding(y[:, -1:])
        xy_pos = y_emb * model.ar_audio_position.x_scale + model.ar_audio_position.alpha * model.ar_audio_position.pe[
            :, y_len + idx
        ].to(dtype=y_emb.dtype, device=y_emb.device)

    for i in range(len(idx_list)):
        if idx_list[i] is None:
            idx_list[i] = 1499
    return y_list, idx_list
