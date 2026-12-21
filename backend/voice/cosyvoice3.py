"""本地 CosyVoice 3 适配器。在独立的语音进程中创建实例，支持 v2 LoRA 挂载与开关。"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Optional, Tuple

import numpy as np

from backend.voice.cosyvoice_steps import request_model, StopFlag

from tools.voice.lora_utils import (iter_lora_modules, load_lora, merge_lora,
                                    set_lora_enabled, set_lora_scale, unmerge_lora)


def configure_offline_caches(runtime: Path) -> None:
    data_override = os.environ.get("YTAVERN_USER_DATA", "").strip()
    cache = runtime.resolve() / "cache"
    if data_override:
        from backend.core.instance import user_data_path

        app_root = Path(os.environ.get("YTAVERN_ROOT") or Path(__file__).resolve().parents[2])
        cache = user_data_path(app_root, data_override) / "cache/cosyvoice3"
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", MODELSCOPE_OFFLINE="1")
    for name, subdir in {"HF_HOME": "huggingface", "MODELSCOPE_CACHE": "modelscope",
                         "TORCH_HOME": "torch", "MPLCONFIGDIR": "matplotlib", "NUMBA_CACHE_DIR": "numba"}.items():
        os.environ[name] = str(cache / subdir)


def resolve_cosyvoice_speed(speed: float, deadzone: float = 0.015) -> float:
    """在死区 [1-deadzone, 1+deadzone] 内归 1.0，跳过 CosyVoice 3 线性 Mel 谱插值保持原音清晰度。"""
    val = float(speed)
    if not np.isfinite(val) or val <= 0.0:
        raise ValueError("语速必须是正的有限数值。")
    return 1.0 if abs(val - 1.0) < deadzone else val


def _assert_eval_mode(root: Any, label: str) -> None:
    root.eval()
    if any(m.training for m in root.modules()):
        raise RuntimeError(f"CosyVoice 3 {label} 模块未处于 eval() 推理状态。")


def _resolve_lora_roots(model_core: Any) -> Tuple[Any, Any]:
    """定位 CosyVoice3 Qwen2 LLM 主干与 DiT estimator 子模块（兼容扁平单测桩）。"""
    llm_outer = model_core.llm
    llm_inner = getattr(llm_outer, "llm", None)
    llm_root = getattr(llm_inner, "model", llm_outer) if llm_inner is not None else getattr(llm_outer, "model", llm_outer)

    flow_outer = model_core.flow
    flow_decoder = getattr(flow_outer, "decoder", None)
    flow_root = getattr(flow_decoder, "estimator", flow_outer) if flow_decoder is not None else getattr(flow_outer, "estimator", flow_outer)
    return llm_root, flow_root


def read_lora_manifest(lora_dir: Path) -> dict[str, Any]:
    """读取 LoRA 目录下的 manifest.json，缺失字段安全回退到默认值。"""
    base = Path(lora_dir)
    out: dict[str, Any] = {
        "llm_file": "llm_lora_best.pt",
        "flow_file": "flow_lora_best.pt",
        "llm_scale": 1.0,
        "flow_scale": 1.0,
        "target_lufs": -20.0,
    }
    manifest_path = base / "manifest.json"
    if not manifest_path.is_file():
        return out
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return out
    if not isinstance(raw, dict):
        return out
    for key in ("llm_file", "flow_file"):
        val = str(raw.get(key) or "").strip()
        if val and "/" not in val and "\\" not in val and val != "." and val != "..":
            out[key] = val
    for key in ("llm_scale", "flow_scale"):
        if raw.get(key) is not None:
            try:
                num = float(raw[key])
                if np.isfinite(num):
                    out[key] = max(0.0, min(2.0, num))
            except (TypeError, ValueError):
                pass
    if raw.get("target_lufs") is not None:
        try:
            lufs = float(raw["target_lufs"])
            if np.isfinite(lufs):
                out["target_lufs"] = max(-30.0, min(-12.0, lufs))
        except (TypeError, ValueError):
            pass
    return out


def _transfer_budget(device) -> int:
    """Limit transient copies to spare VRAM. Leave room for synthesis and the stage."""
    if device.type != "cuda":
        return 0
    import torch

    try:
        free, total = torch.cuda.mem_get_info(device)
    except (AttributeError, RuntimeError):
        return 0
    return max(0, min(total // 4, free - max(1792 * 1024**2, total // 5)))


def _stage_backup(backup, device):
    return backup.to(device=device, copy=True)


def _set_layer_scale(layer, scale: float) -> None:
    layer.unmerge()
    layer.enabled = scale > 0
    layer.scale = scale
    if layer.enabled:
        layer.merge(keep_exact_backup=True)


def _restore_layer(layer, scale: float, backup) -> None:
    try:
        _set_layer_scale(layer, scale)
    finally:
        layer._base_weight_backup = backup


def _apply_branch_lora_scale(outer: Any, root: Any, label: str, scale: float) -> float:
    want = max(0.0, min(2.0, float(scale)))
    if want <= 0.0:
        unmerge_lora(root)
        set_lora_enabled(root, False)
        _assert_eval_mode(outer, label)
        return 0.0
    unmerge_lora(root)
    set_lora_enabled(root, True)
    set_lora_scale(root, want)
    merge_lora(root, keep_exact_backup=True)
    _assert_eval_mode(outer, label)
    return want


def attach_cosyvoice_loras(model_core: Any, lora_dir: Optional[Path], *, enabled: bool = True) -> bool:
    """加载 LLM + Flow LoRA 权重（尊重 manifest.json 缩放）并强制保持推理态 eval()，避免 Dropout 泄漏。"""
    model_core.llm.eval()
    model_core.flow.eval()
    if lora_dir is None:
        return False
    base = Path(lora_dir)
    manifest = read_lora_manifest(base)
    llm_ckpt = base / manifest["llm_file"]
    flow_ckpt = base / manifest["flow_file"]
    if not llm_ckpt.is_file() or not flow_ckpt.is_file():
        return False

    llm_scale = float(manifest["llm_scale"])
    flow_scale = float(manifest["flow_scale"])
    llm_root, flow_root = _resolve_lora_roots(model_core)
    load_lora(llm_root, llm_ckpt, strict=True, enabled=bool(enabled and llm_scale > 0.0), scale=llm_scale)
    load_lora(flow_root, flow_ckpt, strict=True, enabled=bool(enabled and flow_scale > 0.0), scale=flow_scale)
    if enabled:
        if llm_scale > 0.0:
            merge_lora(llm_root, keep_exact_backup=True)
        if flow_scale > 0.0:
            merge_lora(flow_root, keep_exact_backup=True)
    _assert_eval_mode(model_core.llm, "llm")
    _assert_eval_mode(model_core.flow, "flow")
    return True


def set_cosyvoice_lora_scales(
    model_core: Any,
    llm_scale: float,
    flow_scale: float,
    *,
    current_llm: Optional[float] = None,
    current_flow: Optional[float] = None,
) -> Tuple[float, float]:
    """运行时无损动态调整 LLM 与 Flow LoRA 缩放强度（未变化的分支跳过重合并以零开销）。"""
    llm_root, flow_root = _resolve_lora_roots(model_core)
    new_llm = float(llm_scale)
    new_flow = float(flow_scale)
    if current_llm is None or abs(new_llm - float(current_llm)) > 1e-6:
        new_llm = _apply_branch_lora_scale(model_core.llm, llm_root, "llm", new_llm)
    else:
        _assert_eval_mode(model_core.llm, "llm")
    if current_flow is None or abs(new_flow - float(current_flow)) > 1e-6:
        new_flow = _apply_branch_lora_scale(model_core.flow, flow_root, "flow", new_flow)
    else:
        _assert_eval_mode(model_core.flow, "flow")
    return new_llm, new_flow


def set_cosyvoice_lora_enabled(
    model_core: Any,
    enabled: bool,
    *,
    llm_scale: float = 1.0,
    flow_scale: float = 1.0,
) -> bool:
    """运行时无损开关 LLM + Flow LoRA（开启时合并以消除逐层开销，关闭时按精确备份还原基座）。"""
    llm_root, flow_root = _resolve_lora_roots(model_core)
    total = 0
    for label, outer, root, sc in (
        ("llm", model_core.llm, llm_root, float(llm_scale)),
        ("flow", model_core.flow, flow_root, float(flow_scale)),
    ):
        if enabled and sc > 0.0:
            unmerge_lora(root)
            total += set_lora_enabled(root, True)
            set_lora_scale(root, sc)
            merge_lora(root, keep_exact_backup=True)
        else:
            unmerge_lora(root)
            total += set_lora_enabled(root, False)
        _assert_eval_mode(outer, label)
    return total > 0 and bool(enabled)


def normalize_cosyvoice_instruct(instruct_text: str) -> str:
    """确保指令文本包含上游 CosyVoice3LM 强制要求的 <|endofprompt|> 标记。"""
    cleaned = (instruct_text or "").strip()
    if not cleaned:
        return "You are a helpful assistant.<|endofprompt|>"
    if "<|endofprompt|>" in cleaned:
        return cleaned
    if cleaned.startswith("You are a helpful assistant."):
        return cleaned + "<|endofprompt|>"
    return f"You are a helpful assistant. {cleaned}<|endofprompt|>"


@dataclass(frozen=True)
class PcmChunk:
    """单声道 float32 波形。offset 从本次合成的第一个源样本开始计数。"""

    samples: np.ndarray
    sample_rate: int
    offset: int


class LocalCosyVoice3:
    def __init__(
        self,
        source_dir: Path,
        model_dir: Path,
        *,
        fp16: bool = True,
        lora_dir: Optional[Path] = None,
        lora_enabled: bool = True,
    ) -> None:
        source_dir = source_dir.resolve()
        model_dir = model_dir.resolve()
        matcha_dir = source_dir / "third_party" / "Matcha-TTS"
        for path in (source_dir / "cosyvoice", matcha_dir / "matcha", model_dir / "cosyvoice3.yaml"):
            if not path.exists():
                raise FileNotFoundError(f"CosyVoice 3 缺少本地资源 {path}")
        # 官方源码及其锁定的子模块只在此进程可见。
        sys.path[:0] = [str(source_dir), str(matcha_dir)]
        import torch
        from cosyvoice.cli.cosyvoice import CosyVoice3
        from cosyvoice.utils.common import set_all_random_seed

        if fp16 and not torch.cuda.is_available():
            raise RuntimeError("FP16 档需要 CUDA。CPU 测试请显式选择 FP32。")
        self._model = CosyVoice3(str(model_dir), fp16=fp16)
        self.sample_rate = int(self._model.sample_rate)
        self._first_hop = self._model.model.token_hop_len
        self._set_seed = set_all_random_seed
        self._lock = RLock()
        self._reference_ready = False
        self._spk_cache: dict[tuple[Path, int, str], str] = {}
        self._active_spk_id: Optional[str] = None
        self._active_ref_wav: Optional[Path] = None
        self.last_ref_cache_hit: bool = False
        manifest = read_lora_manifest(lora_dir) if lora_dir is not None else {
            "llm_scale": 1.0,
            "flow_scale": 1.0,
            "target_lufs": -20.0,
        }
        self.default_llm_scale: float = float(manifest["llm_scale"])
        self.default_flow_scale: float = float(manifest["flow_scale"])
        self.default_target_lufs: float = float(manifest["target_lufs"])
        self.lora_available = attach_cosyvoice_loras(self._model.model, lora_dir, enabled=lora_enabled)
        self._lora_enabled = bool(lora_enabled) if self.lora_available else False
        self._cur_llm_scale: float = self.default_llm_scale if self._lora_enabled else 0.0
        self._cur_flow_scale: float = self.default_flow_scale if self._lora_enabled else 0.0

    def set_lora_enabled(self, enabled: bool) -> bool:
        with self._lock:
            if not self.lora_available:
                self._lora_enabled = False
                self._cur_llm_scale = 0.0
                self._cur_flow_scale = 0.0
                return False
            want = bool(enabled)
            target_llm = self.default_llm_scale if want else 0.0
            target_flow = self.default_flow_scale if want else 0.0
            if (
                want == self._lora_enabled
                and abs(self._cur_llm_scale - target_llm) <= 1e-6
                and abs(self._cur_flow_scale - target_flow) <= 1e-6
            ):
                return self._lora_enabled
            self._cur_llm_scale, self._cur_flow_scale = set_cosyvoice_lora_scales(
                self._model.model,
                target_llm,
                target_flow,
                current_llm=self._cur_llm_scale,
                current_flow=self._cur_flow_scale,
            )
            self._lora_enabled = want and (self._cur_llm_scale > 0.0 or self._cur_flow_scale > 0.0)
            return self._lora_enabled

    def set_lora_scales(self, llm_scale: float, flow_scale: float) -> Tuple[float, float]:
        with self._lock:
            if not self.lora_available:
                self._cur_llm_scale = 0.0
                self._cur_flow_scale = 0.0
                self._lora_enabled = False
                return 0.0, 0.0
            self._cur_llm_scale, self._cur_flow_scale = set_cosyvoice_lora_scales(
                self._model.model,
                llm_scale,
                flow_scale,
                current_llm=self._cur_llm_scale,
                current_flow=self._cur_flow_scale,
            )
            self._lora_enabled = self._cur_llm_scale > 0.0 or self._cur_flow_scale > 0.0
            return self._cur_llm_scale, self._cur_flow_scale

    @contextmanager
    def instruct_scale(self, scale: float, cancel: Optional[StopFlag]):
        """Temporarily rescale only the LLM. The caller holds this lock through inference.

        A stop during a large host transfer should only have to unwind layers
        already changed. Keep their exact bases on the device when space permits,
        and always put the original CPU tensors back, including on inference errors.
        """
        import torch

        with self._lock:
            self.set_lora_scales(self.default_llm_scale, self.default_flow_scale)
            if not self.lora_available or abs(scale - self.default_llm_scale) <= 1e-6:
                yield
                return
            root, _ = _resolve_lora_roots(self._model.model)
            budget = None
            staged = False
            try:
                with ExitStack() as restore:
                    for _, layer in iter_lora_modules(root):
                        if cancel is not None and cancel.is_set():
                            break
                        device = layer.weight.device
                        if budget is None:
                            budget = _transfer_budget(device)
                        host = layer._base_weight_backup
                        restore.callback(_restore_layer, layer, self.default_llm_scale, host)
                        if host is not None and budget:
                            size = host.numel() * host.element_size()
                            if size <= budget:
                                try:
                                    layer._base_weight_backup = _stage_backup(host, device)
                                    budget -= size
                                    staged = True
                                except torch.cuda.OutOfMemoryError:
                                    # Other GPU clients can allocate after the free-space check.
                                    budget = 0
                        _set_layer_scale(layer, scale)
                    yield
            finally:
                if staged:
                    # These buffers would otherwise stay reserved between requests.
                    torch.cuda.empty_cache()

    def set_reference(self, wav: Path, transcript: str) -> None:
        import soundfile as sf

        wav = wav.resolve(strict=True)
        transcript = transcript.strip()
        if not transcript:
            raise ValueError("参考原声需要匹配的逐字稿。")
        mtime_ns = int(wav.stat().st_mtime_ns)
        key = (wav, mtime_ns, transcript)
        with self._lock:
            frontend = getattr(self._model, "frontend", None)
            spk2info = getattr(frontend, "spk2info", None)
            cached_id = self._spk_cache.get(key)
            if cached_id and isinstance(spk2info, dict) and cached_id in spk2info:
                self._active_spk_id = cached_id
                self._active_ref_wav = wav
                self._reference_ready = True
                self.last_ref_cache_hit = True
                return

            info = sf.info(str(wav))
            if info.samplerate < 16000 or not 0 < info.frames <= info.samplerate * 30:
                raise ValueError("请使用采样率至少 16 kHz、时长不超过 30 秒的非空参考音。")
            prompt = "You are a helpful assistant.<|endofprompt|>" + transcript
            digest = hashlib.sha1(f"{wav}|{mtime_ns}|{transcript}".encode("utf-8")).hexdigest()[:12]
            spk_id = f"ref_{digest}"
            if len(self._spk_cache) >= 32:
                oldest_key = next(iter(self._spk_cache))
                oldest_id = self._spk_cache.pop(oldest_key)
                if isinstance(spk2info, dict) and oldest_id != spk_id:
                    spk2info.pop(oldest_id, None)

            self._reference_ready = False
            self._model.add_zero_shot_spk(prompt, str(wav), spk_id)
            self._spk_cache[key] = spk_id
            self._active_spk_id = spk_id
            self._active_ref_wav = wav
            self._reference_ready = True
            self.last_ref_cache_hit = False

    def synthesize(
        self,
        text: str,
        on_audio: Callable[[PcmChunk], None],
        *,
        seed: int = 42,
        stream: bool = False,
        speed: float = 1.0,
        text_frontend: bool = False,
        cancel: StopFlag | None = None,
    ) -> None:
        """顺序交付 PCM。打断时终止后续语音令牌生成，并让本轮推理收尾。"""
        text = text.strip()
        if not text:
            raise ValueError("合成文本为空。")
        effective_speed = resolve_cosyvoice_speed(speed)
        if stream and effective_speed != 1.0:
            raise ValueError("此版本的 CosyVoice 3 调速需要整句模式。")
        with self._lock, request_model(self._model, cancel):
            if not self._reference_ready or not self._active_spk_id:
                raise RuntimeError("请先调用 set_reference。")
            if cancel is not None and cancel.is_set():
                return
            if stream:
                # 此固定版本会逐块增大 hop 并把它留在模型对象上。独立句均从训练时的初始块长开始。
                self._model.model.token_hop_len = self._first_hop
            self._set_seed(seed)
            audio = self._model.inference_zero_shot(
                text, "", "", zero_shot_spk_id=self._active_spk_id, stream=stream,
                speed=effective_speed, text_frontend=text_frontend,
            )
            offset = 0
            try:
                for output in audio:
                    if cancel is not None and cancel.is_set():
                        continue
                    waveform = output["tts_speech"].detach().float().cpu().numpy()
                    if waveform.ndim != 2 or waveform.shape[0] != 1:
                        raise ValueError(f"CosyVoice 返回了未知的音频形状 {waveform.shape}")
                    samples = waveform[0]
                    if samples.size == 0:
                        continue
                    if not np.isfinite(samples).all():
                        raise ValueError("CosyVoice 返回的波形含非有限样本。")
                    on_audio(PcmChunk(samples, self.sample_rate, offset))
                    offset += samples.size
            finally:
                # 上游在最后一次 yield 后收尾。回调报错也要走过该轮清理。
                for _ in audio:
                    pass

    def synthesize_instruct(
        self,
        text: str,
        instruct_text: str,
        on_audio: Callable[[PcmChunk], None],
        *,
        seed: int = 42,
        text_frontend: bool = True,
        cancel: StopFlag | None = None,
    ) -> None:
        """原生指令引导合成（instruct2），复用已预热的参考音特征缓存，避免重复 CPU 提取。"""
        text = text.strip()
        if not text:
            raise ValueError("合成文本为空。")
        norm_instruct = normalize_cosyvoice_instruct(instruct_text)
        with self._lock, request_model(self._model, cancel):
            if not self._reference_ready or not self._active_spk_id:
                raise RuntimeError("请先调用 set_reference。")
            if cancel is not None and cancel.is_set():
                return
            self._set_seed(seed)
            frontend = getattr(self._model, "frontend", None)
            spk2info = getattr(frontend, "spk2info", None)
            extract_text = getattr(frontend, "_extract_text_token", None)
            normalize_text = getattr(frontend, "text_normalize", None)
            model_core = getattr(self._model, "model", None)
            tts_fn = getattr(model_core, "tts", None)

            offset = 0
            if (
                isinstance(spk2info, dict)
                and self._active_spk_id in spk2info
                and callable(extract_text)
                and callable(normalize_text)
                and callable(tts_fn)
            ):
                base_info = spk2info[self._active_spk_id]
                prompt_tok, prompt_tok_len = extract_text(norm_instruct)
                segments = list(normalize_text(text, split=True, text_frontend=text_frontend))
                for seg_text in segments:
                    if cancel is not None and cancel.is_set():
                        return
                    text_tok, text_tok_len = extract_text(seg_text)
                    model_input = dict(base_info)
                    model_input.pop("llm_prompt_speech_token", None)
                    model_input.pop("llm_prompt_speech_token_len", None)
                    model_input["prompt_text"] = prompt_tok
                    model_input["prompt_text_len"] = prompt_tok_len
                    model_input["text"] = text_tok
                    model_input["text_len"] = text_tok_len
                    audio = tts_fn(**model_input, stream=False, speed=1.0)
                    try:
                        for output in audio:
                            if cancel is not None and cancel.is_set():
                                continue
                            waveform = output["tts_speech"].detach().float().cpu().numpy()
                            if waveform.ndim != 2 or waveform.shape[0] != 1:
                                raise ValueError(f"CosyVoice 返回了未知的音频形状 {waveform.shape}")
                            samples = waveform[0]
                            if samples.size == 0:
                                continue
                            if not np.isfinite(samples).all():
                                raise ValueError("CosyVoice 返回的波形含非有限样本。")
                            on_audio(PcmChunk(samples, self.sample_rate, offset))
                            offset += samples.size
                    finally:
                        for _ in audio:
                            pass
                return

            ref_wav_str = str(self._active_ref_wav or "")
            audio = self._model.inference_instruct2(
                text, norm_instruct, ref_wav_str, zero_shot_spk_id="", stream=False, speed=1.0,
                text_frontend=text_frontend,
            )
            try:
                for output in audio:
                    if cancel is not None and cancel.is_set():
                        continue
                    waveform = output["tts_speech"].detach().float().cpu().numpy()
                    if waveform.ndim != 2 or waveform.shape[0] != 1:
                        raise ValueError(f"CosyVoice 返回了未知的音频形状 {waveform.shape}")
                    samples = waveform[0]
                    if samples.size == 0:
                        continue
                    if not np.isfinite(samples).all():
                        raise ValueError("CosyVoice 返回的波形含非有限样本。")
                    on_audio(PcmChunk(samples, self.sample_rate, offset))
                    offset += samples.size
            finally:
                for _ in audio:
                    pass
