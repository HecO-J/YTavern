"""Run GPT-SoVITS inference in its bundled Python interpreter."""
from __future__ import annotations

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from backend.core.instance import user_data_path
from backend.voice.base import BaseTTSEngine, EmotionRecipe, SynthesizedClip
from backend.voice.cancel_signal import VoiceCancelSignal
from backend.voice.cosyvoice_process import _worker_io, resolve_recipe_wav_path
from backend.voice.worker_process import VoiceWorkerProcess, stop_voice_worker


class GSVProcess(BaseTTSEngine):
    engine_id = "gsv"
    _CANCEL_DRAIN_TIMEOUT_S = 1.25

    def __init__(
        self, app_root: Path, gsv_root: Path, gpt_weights: Path, sovits_weights: Path, *,
        anchor_id: str = "default_warm",
        recipe_wav_resolver: Optional[Callable[[EmotionRecipe], Path]] = None,
        worker_script: Optional[Path] = None,
        python_exe: Optional[Path] = None,
    ) -> None:
        self._app_root = app_root.resolve()
        self._gsv_root = gsv_root.resolve()
        self._gpt_weights = gpt_weights.resolve()
        self._sovits_weights = sovits_weights.resolve()
        self._anchor_id = anchor_id
        self._recipe_wav_resolver = recipe_wav_resolver
        self._script = (worker_script or Path(__file__).resolve().parents[2] / "tools/voice/gsv_worker.py").resolve()
        self._python = (python_exe or self._gsv_root / "runtime/python.exe").resolve()
        self._log_dir = user_data_path(self._app_root, os.environ.get("YTAVERN_USER_DATA", "")) / "logs"
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._child: Optional[subprocess.Popen] = None
        self._seq = 0
        self._sample_rate = 32000
        self._warmup_request: Optional[dict] = None
        self._worker_ready = False

    def _build_worker_env(self) -> dict[str, str]:
        env = os.environ.copy()
        host_venvs = {Path(sys.prefix).resolve(), (self._app_root / ".venv").resolve()}
        if env.get("VIRTUAL_ENV"):
            host_venvs.add(Path(env["VIRTUAL_ENV"]).resolve())
        for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
            env.pop(key, None)
        env["PYTHONNOUSERSITE"] = "1"
        env["YTAVERN_ROOT"] = str(self._app_root)
        env["YTAVERN_USER_DATA"] = str(self._log_dir.parent)
        runtime = self._gsv_root / "runtime"
        paths = [str(runtime), str(runtime / "Library/bin")]
        excluded = {Path(path).resolve() for path in paths}
        host_bin = Path(sys.executable).resolve().parent
        excluded.update((host_bin, host_bin / "Library/bin", host_bin / "Lib/site-packages/torch/lib"))
        for path in filter(None, env.get("PATH", "").split(os.pathsep)):
            resolved = Path(path.strip('"')).resolve()
            if resolved not in excluded and not any(root in (resolved, *resolved.parents) for root in host_venvs):
                paths.append(path)
        env["PATH"] = os.pathsep.join(paths)
        return env

    def _start(self) -> None:
        self._log_dir.mkdir(parents=True, exist_ok=True)
        # stdout and stderr are independent pipes. Confirm that even a worker
        # which crashes on its first sentence has a complete startup log.
        self._log_ready = threading.Event()
        marker = "tavern-ready-" + os.urandom(12).hex()
        env = self._build_worker_env()
        env["YTAVERN_GSV_PARENT_LOG"] = marker
        cmd = [
            str(self._python), "-B", "-X", "utf8", "-u", str(self._script),
            "--gsv-root", str(self._gsv_root), "--gpt-weights", str(self._gpt_weights),
            "--sovits-weights", str(self._sovits_weights), "--anchor-id", self._anchor_id,
        ]
        child = VoiceWorkerProcess(
            cmd, cwd=self._gsv_root, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            log_path=lambda pid: self._log_dir / f"gsv-worker-{pid}.log",
            log_barrier=(marker.encode("ascii"), self._log_ready),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._child = child
        self._requests: queue.Queue = queue.Queue()
        self._replies: queue.Queue = queue.Queue()
        self._io_thread = threading.Thread(
            target=_worker_io, args=(child.stdin, child.stdout, self._requests, self._replies),
            name="gsv-io", daemon=True,
        )
        try:
            self._io_thread.start()
        except BaseException:
            self._stop()
            raise

    def _stop(self) -> None:
        self._worker_ready = False
        child = self._child
        if child is not None:
            stop_voice_worker(child, self._requests, self._io_thread, self._replies)
            self._child = None
            self._io_thread = None

    def request_stop(self) -> None:
        self._closed.set()

    def close(self) -> None:
        self.request_stop()
        with self._lock:
            self._stop()

    def _interrupted(self, cancel: Optional[threading.Event]) -> bool:
        return self._closed.is_set() or (cancel is not None and cancel.is_set())

    def _request(self, request: dict, cancel: Optional[threading.Event]) -> Optional[dict]:
        self._seq += 1
        packet = {**request, "id": self._seq}
        signal = VoiceCancelSignal.issue(packet, enabled=cancel is not None and request["op"] == "synthesize")
        try:
            written = threading.Event()
            payload = json.dumps(packet).encode("ascii") + b"\n"
            self._requests.put_nowait((payload, written))
            return self._read_reply(cancel, signal, written)
        finally:
            if signal is not None:
                signal.close()

    def _read_reply(self, cancel: Optional[threading.Event], signal: Optional[VoiceCancelSignal],
                    written: threading.Event) -> Optional[dict]:
        # Only one request can be active. Consume its exact terminal reply
        # before releasing the lock, even when no audio will be used.
        deadline = time.monotonic() + 240
        draining = False
        while time.monotonic() < deadline:
            if self._closed.is_set():
                self._stop()
                return None
            if not draining and cancel is not None and cancel.is_set():
                if signal is None:
                    self._stop()
                    return None
                signal.set()
                if not written.wait(timeout=.20):
                    self._stop()
                    return None
                draining = True
                deadline = min(deadline, time.monotonic() + self._CANCEL_DRAIN_TIMEOUT_S)
            try:
                item = self._replies.get(timeout=.05)
            except queue.Empty:
                continue
            if item is None:
                raise EOFError("GPT-SoVITS worker exited before replying")
            if isinstance(item, OSError):
                raise item
            response = json.loads(item)
            if not isinstance(response, dict) or response.get("id") != self._seq:
                raise ValueError("GPT-SoVITS response ID does not match request")
            if draining or self._interrupted(cancel):
                return None
            if "error" in response:
                raise RuntimeError(f"GPT-SoVITS: {response['error']}")
            if response.get("cancelled"):
                raise ValueError("GPT-SoVITS cancelled an active request")
            return response
        if draining:
            self._stop()
            return None
        raise TimeoutError("GPT-SoVITS worker did not reply within 240 seconds")

    def _prime(self, request: dict, cancel: Optional[threading.Event]) -> Optional[dict]:
        self._log_ready.clear()
        response = self._request(request, cancel)
        if response is not None:
            if response.get("ready") is not True or response.get("sample_rate") != self._sample_rate:
                raise ValueError("Invalid GPT-SoVITS warmup response")
            if response.get("log_marker"):
                # Diagnostics must never indefinitely block a working engine.
                self._log_ready.wait(timeout=1)
            self._worker_ready = True
        return response

    def _exchange(self, request: dict, cancel: Optional[threading.Event] = None) -> tuple[Optional[dict], int]:
        if self._closed.is_set():
            raise RuntimeError("GPT-SoVITS process is closed")
        for attempt in (1, 2):
            if self._interrupted(cancel):
                return None, attempt
            try:
                if self._child is None or self._child.poll() is not None:
                    self._stop()
                    self._start()
                if request["op"] == "warmup":
                    response = self._prime(request, cancel)
                else:
                    if not self._worker_ready and self._prime(self._warmup_request, cancel) is None:
                        self._stop()
                        return None, attempt
                    response = self._request(request, cancel)
                return response, attempt
            except (OSError, EOFError, ValueError) as exc:
                self._stop()
                if self._interrupted(cancel):
                    return None, attempt
                if attempt == 2:
                    raise RuntimeError(f"GPT-SoVITS worker connection failed. See {self._log_dir}") from exc
        raise AssertionError("Unreachable")

    def warmup(self, recipes: dict[str, EmotionRecipe], anchor_id: Optional[str] = None) -> None:
        with self._lock:
            if anchor_id is None:
                anchor_id = self._anchor_id
            if anchor_id not in recipes:
                raise ValueError(f"Unknown GPT-SoVITS anchor recipe: {anchor_id}")
            wire_recipes = []
            for recipe in recipes.values():
                wav = (self._recipe_wav_resolver(recipe) if self._recipe_wav_resolver is not None
                       else resolve_recipe_wav_path(recipe, self._app_root))
                wire_recipes.append({
                    "id": recipe.id, "ref_wav_path": str(wav.resolve()), "ref_text": recipe.ref_text,
                    "anchor_alpha": recipe.anchor_alpha, "default_speed": recipe.default_speed,
                    "temperature": recipe.temperature, "top_k": recipe.top_k,
                    "top_p": recipe.top_p, "target_dbfs": recipe.target_dbfs,
                })
            request = {"op": "warmup", "anchor_id": anchor_id, "recipes": wire_recipes}
            try:
                response, _ = self._exchange(request)
            except RuntimeError:
                self._stop()
                raise
            if response is None:
                raise RuntimeError("GPT-SoVITS warmup interrupted")
            self._warmup_request = request
            self._emotion_ids = {recipe["id"] for recipe in wire_recipes}

    def synthesize_sentence(
        self, text: str, emotion_id: str, speed: Optional[float] = None,
        anchor_alpha: Optional[float] = None, seed: int = 42, cancel_event: Optional[threading.Event] = None,
        prev_emotion_id: Optional[str] = None, prev_speed: Optional[float] = None,
        transition_smoothing: float = 0.0, lora_enabled: Optional[bool] = None,
    ) -> SynthesizedClip:
        with self._lock:
            if self._warmup_request is None:
                raise RuntimeError("Warm up GPT-SoVITS before synthesis")
            request = {
                "op": "synthesize", "text": text, "emotion_id": emotion_id,
                "speed": speed, "anchor_alpha": anchor_alpha, "seed": seed,
                "prev_emotion_id": prev_emotion_id, "prev_speed": prev_speed,
                "transition_smoothing": transition_smoothing,
            }
            response, tries = self._exchange(request, cancel_event)
            if response is None:
                resolved = emotion_id if emotion_id in self._emotion_ids else self._warmup_request["anchor_id"]
                return SynthesizedClip(self._sample_rate, np.empty(0, dtype=np.float32), 0, tries, True, resolved)
            audio = np.frombuffer(base64.b64decode(response["pcm"], validate=True), dtype="<f4")
            if response["sample_rate"] != self._sample_rate or not audio.size or not np.isfinite(audio).all():
                raise RuntimeError("Invalid GPT-SoVITS audio response")
            return SynthesizedClip(
                self._sample_rate, audio, int(response["duration_ms"]),
                max(tries, int(response["tries"])), False, response["emotion_id"],
            )
