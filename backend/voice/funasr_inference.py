"""Shared CPU inference for the core environment and the optional bundled worker."""
from __future__ import annotations

import os
import re
import time
from copy import copy
from pathlib import Path

import numpy as np

from backend.core.paths import ASR_SUBDIR, PUNC_SUBDIR, VAD_SUBDIR

# Only reconsider isolated syllables. A common reply already recognized by
# the full pipeline always wins, even if changing pitch suggests another one.
_ANSWERS = frozenset("好行是否对错不没能会有")
_REPLIES = _ANSWERS | frozenset("嗯啊哦哎")
_KEEP_FIRST = _REPLIES | frozenset("别要在想懂停等来去听唱说请走给看")
_SHORT_TOKEN = re.compile(r"([\u4e00-\u9fff]|[A-Za-z]{1,4})[。！？.!?]?")


def load_cpu_model(directory: Path):
    from funasr import AutoModel

    paths = [directory / name for name in (ASR_SUBDIR, VAD_SUBDIR, PUNC_SUBDIR)]
    if not all(path.is_dir() for path in paths):
        raise RuntimeError("未检测到完整的本地 FunASR 模型包")
    if any((path / "requirements.txt").exists() for path in paths):
        # Some earlier FunASR releases automatically run pip on this file.
        raise RuntimeError("离线识别需要不含安装脚本的标准 FunASR 模型包")
    cpu = {"device": "cpu", "ngpu": 0, "ncpu": min(4, max(2, (os.cpu_count() or 4) // 2)),
           "disable_update": True, "disable_pbar": True, "disable_log": True, "trust_remote_code": False}
    return AutoModel(model=str(paths[0]), vad_model=str(paths[1]), punc_model=str(paths[2]),
                     vad_kwargs={**cpu, "max_single_segment_time": 30000}, punc_kwargs=dict(cpu), **cpu)


def _text(first):
    value = first.get("text") if isinstance(first, dict) else first
    return str(value or "").strip()


def _review_syllable(model, pcm, text):
    token = _SHORT_TOKEN.fullmatch(text)
    if not token or token[1] in _KEEP_FIRST or not callable(getattr(model, "inference", None)):
        return text

    # 16 kHz mono. Reject clicks, silence and longer speech. Keep 50 ms of
    # surrounding sound for one crop so weak onsets are not always clipped.
    magnitude = np.abs(pcm)
    active = np.flatnonzero(magnitude > max(0.003, magnitude.max(initial=0) * .02))
    if not active.size or not 1280 <= active[-1] - active[0] <= 8000:
        return text
    core = pcm[active[0]:active[-1] + 1]
    context = pcm[max(0, active[0] - 800):active[-1] + 800]
    if token[1].isascii():
        views = [core, context, np.tile(context, 2), np.tile(core, 2)]
    else:
        views = []
        for samples, speed in ((context, .75), (context, .77), (core, .75)):
            slow = np.interp(np.arange(0, samples.size, speed), np.arange(samples.size), samples)
            views.append(np.pad(slow.astype(np.float32), (1600, 2400)))
    # Run one batch with the same acoustic model, without VAD and punctuation.
    # Avoid injecting random noise into the review or consuming the primary
    # recognizer's RNG sequence. Keep its frontend and kwargs unchanged.
    try:
        kwargs = dict(model.kwargs)
        if hasattr(kwargs.get("frontend"), "dither"):
            kwargs["frontend"] = copy(kwargs["frontend"])
            kwargs["frontend"].dither = 0.0
        results = model.inference(input=views, kwargs=kwargs, batch_size=len(views))
    except (AttributeError, TypeError, ValueError, RuntimeError, IndexError):
        return text
    if not isinstance(results, list) or len(results) != len(views):
        return text
    votes = [_text(result) for result in results]
    if token[1].isascii():
        # Require the same single character both alone and repeated.
        matches = {single for single, double in zip(votes[:2], reversed(votes[2:]))
                   if single in _REPLIES and double == single * 2}
        if len(matches) != 1:
            return text
        candidate = matches.pop()
    elif len(set(votes)) == 1 and votes[0] in _ANSWERS:
        candidate = votes[0]
    else:
        return text
    return candidate + text[token.end(1):]


def recognize(model, pcm, duration_ms):
    started = time.perf_counter()
    result = model.generate(input=pcm, batch_size_s=300, hotword="")
    text = _text(result[0]) if isinstance(result, list) and result else ""
    if duration_ms <= 2000:
        text = _review_syllable(model, pcm, text)
    return {"text": text, "duration_ms": duration_ms, "device": "cpu",
            "process_ms": round((time.perf_counter() - started) * 1000)}
