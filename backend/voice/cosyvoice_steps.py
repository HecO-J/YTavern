"""Cooperative stop for the packaged, single-request CosyVoice 3 worker."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from backend.voice.cancel_signal import StopFlag, VoiceCancelSignal as VoiceCancelSignal


class _TokenReader:
    def __init__(self, llm, cancel: StopFlag):
        self._llm = llm
        self._cancel = cancel
        self.failure: Exception | None = None

    def stopped(self) -> bool:
        return self.failure is not None or self._cancel.is_set()

    def __getattr__(self, key):
        return getattr(self._llm, key)

    def inference(self, *args, **kwargs):
        if self.stopped():
            return
        tokens = self._llm.inference(*args, **kwargs)
        try:
            for token in tokens:
                if self.stopped():
                    break
                yield token
        finally:
            if callable(getattr(tokens, "close", None)):
                tokens.close()


class _RequestModel:
    """Delegate to the pinned model's own scheduling, LoRA, flow and vocoder.

    Only the transient dictionaries and hop length belong to this sentence.
    Closing the outer TTS generator early would strand the producer thread and
    skip its post-yield cleanup. Instead end token production and let it join.
    """
    def __init__(self, core: Any, cancel: StopFlag):
        self._core = core
        self.tts_speech_token_dict = {}
        self.llm_end_dict = {}
        self.hift_cache_dict = {}
        self.llm = _TokenReader(core.llm, cancel)

    def __getattr__(self, key):
        return getattr(self._core, key)

    def llm_job(self, *args):
        try:
            type(self._core).llm_job(self, *args)
        except Exception as error:
            # Exceptions on the token thread don't reach the streaming loop.
            # Signal completion first, then re-raise on the requesting thread.
            self.llm.failure = error
            self.llm_end_dict[args[-1]] = True

    def token2wav(self, token, **kwargs):
        if not self.llm.stopped():
            try:
                return type(self._core).token2wav(self, token=token, **kwargs)
            except Exception as error:
                self.llm.failure = error
        # The scheduler calls .cpu() even for a cancelled final chunk.
        # Never feed a truncated token sequence to the decoder or playback.
        return token[:, :0]

    def tts(self, *args, **kwargs):
        if self.llm.stopped():
            return
        for output in type(self._core).tts(self, *args, **kwargs):
            if not self.llm.stopped():
                yield output
        if self.llm.failure is not None:
            failure, self.llm.failure = self.llm.failure, None
            raise failure


@contextmanager
def request_model(engine: Any, cancel: StopFlag | None):
    """Installed only under LocalCosyVoice3's lock. No class or module patches."""
    core = getattr(engine, "model", None)
    if (cancel is None or type(core).__name__ != "CosyVoice3Model"
            or hasattr(core.llm, "vllm")):
        yield
        return
    engine.model = _RequestModel(core, cancel)
    try:
        yield
    finally:
        engine.model = core
