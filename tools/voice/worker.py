"""常驻本机 CosyVoice 进程。stdin/stdout 各传一条 UTF-8 JSON 记录，诊断写入 stderr。"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import math
import os
import sys
import time
import traceback
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, List, Optional, Tuple

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from backend.voice.audio_post import (  # noqa: E402
    clean_stream_first_chunk,
    compress_internal_pauses,
    evaluate_synth_anomaly,
    normalize_lufs,
    time_stretch_wsola,
    trim_edge_silence_and_fade,
)
from backend.voice.cosyvoice_process import resolve_cosyvoice_speed  # noqa: E402
from backend.voice.cancel_signal import StopFlag, VoiceCancelSignal  # noqa: E402
from backend.voice.zh_text_norm import (  # noqa: E402
    has_paralinguistic_tags,
    normalize_zh_spoken_text,
    strip_paralinguistic_tags,
)


def apply_cuda_hw_accel(enabled: bool) -> bool:
    """在支持 CUDA 的语音进程中无损开关 TF32 与 cuDNN benchmark（CPU 或无 torch 环境安全跳过）。"""
    torch_mod = sys.modules.get("torch")
    if torch_mod is None:
        return False
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is None or not callable(getattr(cuda, "is_available", None)) or not cuda.is_available():
        return False
    flag = bool(enabled)
    backends = getattr(torch_mod, "backends", None)
    if backends is not None:
        cuda_backend = getattr(backends, "cuda", None)
        matmul = getattr(cuda_backend, "matmul", None)
        if matmul is not None and hasattr(matmul, "allow_tf32"):
            matmul.allow_tf32 = flag
        cudnn = getattr(backends, "cudnn", None)
        if cudnn is not None:
            if hasattr(cudnn, "allow_tf32"):
                cudnn.allow_tf32 = flag
            if hasattr(cudnn, "benchmark"):
                cudnn.benchmark = flag
    return flag


def apply_stream_chunk_gain(
    samples: np.ndarray,
    gain_db: float = -2.5,
    peak_limit_db: float = -1.0,
) -> np.ndarray:
    """对流式单个 PCM 分块施加固定增益并做对称峰值限幅，返回连续单声道 float32 波形。"""
    if not math.isfinite(float(gain_db)) or not math.isfinite(float(peak_limit_db)):
        raise ValueError("流式增益和峰值限幅必须为有限数值。")
    x = np.asarray(samples, dtype=np.float32)
    if x.size == 0:
        return np.empty(0, dtype=np.float32)
    if x.ndim == 2:
        if x.shape[0] == 1:
            x = x[0]
        elif x.shape[1] == 1:
            x = x[:, 0]
        else:
            x = x.mean(axis=1, dtype=np.float32)
    elif x.ndim > 2:
        x = x.reshape(-1)
    x = np.ascontiguousarray(x, dtype=np.float32)
    if not np.isfinite(x).all():
        raise ValueError("流式音频分块包含非有限样本。")
    gain = float(10.0 ** (float(gain_db) / 20.0))
    limit = float(10.0 ** (float(peak_limit_db) / 20.0))
    out = np.clip(x * gain, -limit, limit).astype(np.float32, copy=False)
    out = np.ascontiguousarray(out, dtype=np.float32)
    if not np.isfinite(out).all():
        raise ValueError("流式增益处理后包含非有限样本。")
    return out


def _write_wire_frame(wire: BinaryIO, payload: dict) -> None:
    wire.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
    if hasattr(wire, "flush"):
        wire.flush()


def handle_synthesize_stream(
    model: Any,
    request: dict,
    wire: BinaryIO,
    *,
    err_stream: Any = None,
) -> None:
    """处理 synthesize_stream 请求：逐块增益并立即刷出 chunk，结束后刷出 done 或 error 终结帧。"""
    with VoiceCancelSignal.receive(request) as cancel:
        _stream_request(model, request, wire, err_stream, cancel)


def _stream_request(model, request, wire, err_stream, cancel: Optional[StopFlag]) -> None:
    req_id = request["id"]
    log_out = sys.stderr if err_stream is None else err_stream
    try:
        lora_available = bool(getattr(model, "lora_available", False))
        if cancel is not None and cancel.is_set():
            _write_wire_frame(wire, {"id": req_id, "event": "done", "sample_rate": int(model.sample_rate),
                                     "lora_available": lora_available, "chunks": 0, "duration_ms": 0, "cancelled": True})
            return
        reference = Path(request["reference"])
        t_ref0 = time.perf_counter()
        model.set_reference(reference, request["transcript"])
        ref_ms = round((time.perf_counter() - t_ref0) * 1000)

        if lora_available and "lora_enabled" in request:
            model.set_lora_enabled(bool(request["lora_enabled"]))
        if "hw_accel" in request:
            apply_cuda_hw_accel(bool(request["hw_accel"]))

        eff_speed = resolve_cosyvoice_speed(float(request.get("speed", 1.0)))
        if eff_speed != 1.0:
            raise ValueError(f"流式合成仅支持原速 1.0，收到 speed={eff_speed}。")

        text = str(request["text"])
        paralinguistic_enabled = bool(request.get("paralinguistic_enabled", True))
        if not paralinguistic_enabled:
            text = strip_paralinguistic_tags(text)
        text = normalize_zh_spoken_text(text)
        use_text_frontend = not has_paralinguistic_tags(text)
        seed = int(request.get("seed", 42))
        t_syn0 = time.perf_counter()
        first_chunk_ms: Optional[int] = None
        seq = 0
        total_samples = 0
        sample_rate = int(model.sample_rate)

        def on_audio(chunk: Any) -> None:
            nonlocal first_chunk_ms, seq, total_samples, sample_rate
            samples = apply_stream_chunk_gain(chunk.samples)
            if samples.size == 0:
                return
            chunk_sr = int(getattr(chunk, "sample_rate", model.sample_rate))
            sample_rate = chunk_sr
            if seq == 0:
                samples = clean_stream_first_chunk(samples, chunk_sr)
                if samples.size == 0:
                    return
            if first_chunk_ms is None:
                first_chunk_ms = round((time.perf_counter() - t_syn0) * 1000)
            frame = {
                "id": req_id,
                "event": "chunk",
                "seq": seq,
                "sample_rate": chunk_sr,
                "pcm": base64.b64encode(samples.astype("<f4", copy=False).tobytes()).decode("ascii"),
            }
            _write_wire_frame(wire, frame)
            seq += 1
            total_samples += int(samples.size)

        if cancel is None or not cancel.is_set():
            model.synthesize(
                text,
                on_audio,
                seed=seed,
                stream=True,
                speed=1.0,
                text_frontend=use_text_frontend,
                **({"cancel": cancel} if cancel is not None else {}),
            )
        total_ms = round((time.perf_counter() - t_syn0) * 1000)
        dur_s = total_samples / float(max(1, sample_rate))
        total_dur_ms = round(dur_s * 1000)
        ttfa_ms = total_ms if first_chunk_ms is None else first_chunk_ms
        print(
            f"[cv3-stream] ttfa_ms={ttfa_ms} total_ms={total_ms} chunks={seq} "
            f"dur_s={dur_s:.2f} chars={len(text)} "
            f"ref_hit={int(getattr(model, 'last_ref_cache_hit', False))} ref_ms={ref_ms}",
            file=log_out,
            flush=True,
        )
        _write_wire_frame(
            wire,
            {
                "id": req_id,
                "event": "done",
                "sample_rate": sample_rate,
                "lora_available": lora_available,
                "chunks": seq,
                "duration_ms": total_dur_ms,
            },
        )
    except Exception as exc:
        traceback.print_exc(file=log_out)
        _write_wire_frame(
            wire,
            {
                "id": req_id,
                "event": "error",
                "error": str(exc),
            },
        )


def _postprocess_synthesized_pcm(
    raw_pcm: np.ndarray,
    sr: int,
    *,
    speed: float = 1.0,
    compact_pauses: bool = False,
    target_lufs: float = -20.0,
) -> np.ndarray:
    """首尾轻裁 -> 可选句内长空白温和收紧 -> 保音质 WSOLA 变速不变调 -> 目标响度对齐。"""
    pcm = trim_edge_silence_and_fade(raw_pcm, sr)
    if compact_pauses:
        pcm = compress_internal_pauses(pcm, sr)
    eff_speed = resolve_cosyvoice_speed(speed)
    if eff_speed != 1.0:
        pcm = time_stretch_wsola(pcm, sr, eff_speed)
    return normalize_lufs(pcm, sr, target_lufs=target_lufs)


def _synthesize_guarded(
    model: Any,
    text: str,
    *,
    seed: int,
    speed: float,
    text_frontend: bool = True,
    target_lufs: float = -20.0,
    max_attempts: int = 2,
    instruct_text: str = "",
    compact_pauses: bool = False,
    cancel: StopFlag | None = None,
) -> Tuple[np.ndarray, int]:
    """整句原速合成（避免上游有损频谱插值）+ 最多 max_attempts 轮异常重抽 + 后处理与 WSOLA 调速。"""
    candidates: List[Tuple[float, int, np.ndarray]] = []
    attempts = max(1, int(max_attempts))
    clean_instruct = (instruct_text or "").strip()
    options = {"cancel": cancel} if cancel is not None else {}
    for attempt_idx in range(attempts):
        if cancel is not None and cancel.is_set():
            return np.empty(0, dtype=np.float32), attempt_idx
        cur_seed = int(seed) + attempt_idx * 101
        chunks: List[np.ndarray] = []
        if clean_instruct and callable(getattr(model, "synthesize_instruct", None)):
            model.synthesize_instruct(
                text,
                clean_instruct,
                lambda c: chunks.append(c.samples),
                seed=cur_seed,
                text_frontend=text_frontend,
                **options,
            )
        else:
            model.synthesize(
                text,
                lambda c: chunks.append(c.samples),
                seed=cur_seed,
                stream=False,
                speed=1.0,
                text_frontend=text_frontend,
                **options,
            )
        if cancel is not None and cancel.is_set():
            return np.empty(0, dtype=np.float32), attempt_idx + 1
        if not chunks:
            continue
        raw_pcm = np.concatenate(chunks).astype(np.float32, copy=False)
        anomalous, penalty, _ = evaluate_synth_anomaly(raw_pcm, model.sample_rate, text)
        tries = attempt_idx + 1
        candidates.append((penalty, tries, raw_pcm))
        if not anomalous:
            return _postprocess_synthesized_pcm(
                raw_pcm,
                model.sample_rate,
                speed=speed,
                compact_pauses=compact_pauses,
                target_lufs=target_lufs,
            ), tries

    if not candidates:
        raise ValueError("语音引擎未返回可播放的波形。")
    candidates.sort(key=lambda item: item[0])
    _, used_tries, chosen_pcm = candidates[0]
    return _postprocess_synthesized_pcm(
        chosen_pcm,
        model.sample_rate,
        speed=speed,
        compact_pauses=compact_pauses,
        target_lufs=target_lufs,
    ), used_tries


def handle_synthesize_request(
    model: Any,
    request: dict,
    *,
    err_stream: Any = None,
) -> dict:
    """执行单条 prime 或 synthesize 请求并返回响应字典。"""
    with VoiceCancelSignal.receive(request) as cancel:
        return _synthesize_request(model, request, err_stream, cancel)


def _synthesize_request(model, request, err_stream, cancel: Optional[StopFlag]) -> dict:
    log_out = sys.stderr if err_stream is None else err_stream
    if cancel is not None and cancel.is_set():
        return {"id": request["id"], "sample_rate": int(model.sample_rate), "cancelled": True,
                "lora_available": bool(getattr(model, "lora_available", False))}
    reference = Path(request["reference"])
    t_ref0 = time.perf_counter()
    model.set_reference(reference, request["transcript"])
    ref_ms = round((time.perf_counter() - t_ref0) * 1000)
    lora_available = bool(getattr(model, "lora_available", False))
    response: dict = {
        "id": request["id"],
        "sample_rate": int(model.sample_rate),
        "lora_available": lora_available,
    }
    op = request.get("op")
    if op == "prime":
        return response
    if op != "synthesize":
        raise ValueError("语音进程收到未知操作。")

    if "hw_accel" in request:
        apply_cuda_hw_accel(bool(request["hw_accel"]))

    text = str(request["text"])
    paralinguistic_enabled = bool(request.get("paralinguistic_enabled", True))
    if not paralinguistic_enabled:
        text = strip_paralinguistic_tags(text)
    text = normalize_zh_spoken_text(text)
    use_text_frontend = not has_paralinguistic_tags(text)

    instruct_text = str(request.get("instruct_text") or "").strip()
    compact_pauses = bool(request.get("compact_pauses", False))
    default_lufs = float(getattr(model, "default_target_lufs", -20.0))
    raw_lufs = request.get("target_lufs")
    target_lufs = max(-26.0, min(-15.0, float(raw_lufs))) if raw_lufs is not None else default_lufs

    want_lora = bool(request.get("lora_enabled", True))
    default_llm = float(getattr(model, "default_llm_scale", 1.0))
    default_flow = float(getattr(model, "default_flow_scale", 1.0))
    has_scale_api = callable(getattr(model, "set_lora_scales", None))
    t_syn0 = time.perf_counter()
    with ExitStack() as restore:
        if cancel is not None and cancel.is_set():
            return {**response, "cancelled": True}
        if lora_available:
            if not want_lora:
                model.set_lora_enabled(False)
            elif instruct_text and has_scale_api:
                inst_scale = max(0.0, min(1.0, float(request.get("llm_scale", 0.5))))
                if callable(getattr(model, "instruct_scale", None)):
                    restore.enter_context(model.instruct_scale(inst_scale, cancel))
                else:
                    restore.callback(model.set_lora_scales, default_llm, default_flow)
                    model.set_lora_scales(inst_scale, default_flow)
            elif has_scale_api:
                model.set_lora_scales(default_llm, default_flow)
            else:
                model.set_lora_enabled(True)
        if cancel is not None and cancel.is_set():
            return {**response, "cancelled": True}
        pcm, used_tries = _synthesize_guarded(
            model,
            text,
            seed=int(request["seed"]),
            speed=float(request["speed"]),
            text_frontend=use_text_frontend,
            target_lufs=target_lufs,
            max_attempts=2,
            instruct_text=instruct_text,
            compact_pauses=compact_pauses,
            cancel=cancel,
        )
        if cancel is not None and cancel.is_set():
            return {**response, "cancelled": True}

    synth_ms = round((time.perf_counter() - t_syn0) * 1000)
    dur_s = len(pcm) / float(max(1, model.sample_rate))
    rtf = (synth_ms / 1000.0) / max(0.05, dur_s)
    mode_tag = "instruct" if instruct_text else "zs"
    print(
        f"[cv3] mode={mode_tag} ref_hit={int(getattr(model, 'last_ref_cache_hit', False))} "
        f"ref_ms={ref_ms} synth_ms={synth_ms} tries={used_tries} "
        f"dur_s={dur_s:.2f} rtf={rtf:.2f} chars={len(text)}",
        file=log_out,
        flush=True,
    )
    response["pcm"] = base64.b64encode(pcm.astype("<f4", copy=False)).decode("ascii")
    response["tries"] = used_tries
    return response


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--precision", choices=("fp16", "fp32"), default="fp16")
    parser.add_argument("--lora-dir", type=Path, default=None)
    args = parser.parse_args()
    # 第三方模块及原生运行库可能直接写文件描述符 1。给协议保留独立副本。
    wire = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    runtime = args.runtime.resolve()
    os.environ["TQDM_DISABLE"] = "1"
    from backend.voice.cosyvoice3 import LocalCosyVoice3, configure_offline_caches

    configure_offline_caches(runtime)
    lock = json.loads((HERE / "runtime.json").read_text(encoding="utf-8"))
    model = LocalCosyVoice3(
        runtime / "upstream",
        runtime / "models" / lock["model_id"].split("/")[-1],
        fp16=args.precision == "fp16",
        lora_dir=args.lora_dir,
        lora_enabled=True,
    )
    apply_cuda_hw_accel(True)
    # 上游 INFO 日志包含逐字台词，常驻服务只保留警告与错误。
    logging.getLogger().setLevel(logging.WARNING)
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            del line
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
        except Exception as exc:
            wire.write((json.dumps({"id": None, "error": f"invalid_json: {exc}"}, ensure_ascii=False) + "\n").encode("utf-8"))
            wire.flush()
            request = line = None
            continue
        if request.get("op") == "synthesize_stream":
            handle_synthesize_stream(model, request, wire)
            del request
            continue
        try:
            response = handle_synthesize_request(model, request, err_stream=sys.stderr)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            response = {"id": request["id"], "error": str(exc)}
        wire.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
        del request, response


if __name__ == "__main__":
    main()
