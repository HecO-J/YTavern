# -*- coding: utf-8 -*-
"""内存音频解码器：基于 PyAV 将 WebM/Opus/WAV/OGG/MP3 统一转码为 16kHz 单声道 float32 PCM（零外部 ffprobe/ffmpeg 进程）。"""
from __future__ import annotations

import io
from typing import TYPE_CHECKING, Tuple

import numpy as np

if TYPE_CHECKING:
    import av

TARGET_SAMPLE_RATE = 16000


def _frame_to_float_array(frame: av.AudioFrame) -> np.ndarray:
    arr = frame.to_ndarray()
    if arr.ndim > 1:
        arr = arr.reshape(-1)
    if arr.dtype != np.float32:
        arr = arr.astype(np.float32)
    return arr


def decode_audio_to_16k_mono(raw_bytes: bytes, *, max_duration_sec: float = 65.0) -> Tuple[np.ndarray, int]:
    """将压缩或无损音频字节解码重采样为 16kHz mono float32 PCM，返回 (pcm, duration_ms)。"""
    if not raw_bytes or len(raw_bytes) < 64:
        raise ValueError("音频数据为空或过短")

    try:
        import av
    except ImportError as exc:
        raise RuntimeError("未安装离线语音识别依赖（av/funasr）") from exc

    buf = io.BytesIO(raw_bytes)
    chunks: list[np.ndarray] = []
    resampler = av.audio.resampler.AudioResampler(format="flt", layout="mono", rate=TARGET_SAMPLE_RATE)
    max_samples = int(max_duration_sec * TARGET_SAMPLE_RATE)
    total_samples = 0

    try:
        # The recording is self-contained. Demuxers may not open a second
        # resource (local file, device, playlist URL) from its metadata.
        with av.open(buf, mode="r", container_options={"protocol_whitelist": "-ALL"}) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                raise ValueError("上传文件中未检测到有效音轨")
            stream = audio_streams[0]
            for frame in container.decode(stream):
                for out_f in resampler.resample(frame):
                    part = _frame_to_float_array(out_f)
                    if part.size > 0:
                        chunks.append(part)
                        total_samples += int(part.size)
                if total_samples > max_samples:
                    raise ValueError(f"语音时长超过 {int(max_duration_sec)} 秒上限")
            for out_f in resampler.resample(None):
                part = _frame_to_float_array(out_f)
                if part.size > 0:
                    chunks.append(part)
                    total_samples += int(part.size)
            if total_samples > max_samples:
                raise ValueError(f"语音时长超过 {int(max_duration_sec)} 秒上限")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("无法解码录音，请重新录制或更换音频格式。") from exc

    if not chunks:
        raise ValueError("未提取到有效音频采样帧")

    pcm = np.concatenate(chunks).astype(np.float32, copy=False)
    np.clip(pcm, -1.0, 1.0, out=pcm)
    duration_ms = int(round(len(pcm) * 1000.0 / TARGET_SAMPLE_RATE))
    if duration_ms < 120:
        raise ValueError("说话时间过短（不足 0.12 秒）")
    return pcm, duration_ms
