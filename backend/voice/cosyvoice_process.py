"""把独立解释器内的 CosyVoice 3 接到酒馆原有的整句 TTS 接口。"""
from __future__ import annotations

import base64
import dataclasses
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import BinaryIO, Callable, Optional

import numpy as np

from backend.core.instance import user_data_path
from backend.voice.audio_post import normalize_lufs, trim_edge_silence_and_fade
from backend.voice.base import BaseTTSEngine, EmotionRecipe, SynthesizedClip
from backend.voice.cancel_signal import VoiceCancelSignal
from backend.voice.worker_process import VoiceWorkerProcess, stop_voice_worker

_SLOW_EMOTION_IDS = frozenset(("soft_gentle", "soft_empathy", "whisper_soft", "sad_vulnerable"))
_STYLE_STRIP_RE = re.compile(r"[<>|\[\]{}()\"'`\r\n\t]+")


def should_compact_pauses_for_recipe(recipe: EmotionRecipe, requested: bool) -> bool:
    """慢情绪（轻声、共情、耳语、委屈或停顿 >= 260ms）不做句内压缩，保留完整呼吸感。"""
    if not requested:
        return False
    if recipe.id in _SLOW_EMOTION_IDS:
        return False
    pause_ms = getattr(recipe, "cosyvoice_pause_ms", None)
    if pause_ms is not None and int(pause_ms) >= 260:
        return False
    return True


def build_dynamic_instruct_text(style_phrase: str) -> str:
    """将对话 AI 传入的简短情景语气清洗并组装为安全的 CosyVoice 3 指令。"""
    cleaned = _STYLE_STRIP_RE.sub(" ", style_phrase or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ，。！？!?、:：;；")
    for suffix in ("的语气来说", "的语气说", "的语气", "语气", "地说一句话", "地说"):
        if cleaned.endswith(suffix) and len(cleaned) - len(suffix) >= 2:
            cleaned = cleaned[: -len(suffix)].strip()
            break
    if len(cleaned) < 2:
        return ""
    cleaned = cleaned[:20].strip()
    return f"You are a helpful assistant. 请用{cleaned}的语气说一句话。<|endofprompt|>"


def short_empathy_style(recipe: Optional[EmotionRecipe], text: str) -> str:
    """Keep brief reassurances steady without altering the spoken words."""
    if (recipe is None or recipe.id != "soft_empathy" or recipe.instruct_text.strip()
            or recipe.alt_refs or not 5 <= len(text) <= 24):
        return ""
    # Preserve intentional repeats, explicit vocal cues and longer streamed lines.
    if re.fullmatch(r"嗯[，,]\s*[^嗯\s<>\[\]][^嗯<>\[\]]*", text.strip()):
        return "认真、平静、轻柔"
    return ""


def resolve_cosyvoice_speed(speed: float, deadzone: float = 0.015) -> float:
    """在死区 [1-deadzone, 1+deadzone] 内归 1.0，跳过 CosyVoice 3 线性 Mel 谱插值保持原音清晰度。"""
    val = float(speed)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("语速必须是正的有限数值。")
    return 1.0 if abs(val - 1.0) < deadzone else val


def _is_terminal_wire_frame(raw_line: bytes) -> bool:
    """无 event 字段（旧单行 prime/synthesize）或 event 为 done/error 时结束当前请求回包。"""
    try:
        msg = json.loads(raw_line)
    except Exception:
        return True
    if not isinstance(msg, dict):
        return True
    event = msg.get("event")
    return event is None or event in ("done", "error")


def _resolve_manifest_lora_files(lora_dir: Path) -> tuple[str, str]:
    llm_file, flow_file = "llm_lora_best.pt", "flow_lora_best.pt"
    mf = lora_dir / "manifest.json"
    if mf.is_file():
        try:
            raw = json.loads(mf.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cand_llm = str(raw.get("llm_file") or "").strip()
                cand_flow = str(raw.get("flow_file") or "").strip()
                if cand_llm and "/" not in cand_llm and "\\" not in cand_llm and cand_llm not in (".", ".."):
                    llm_file = cand_llm
                if cand_flow and "/" not in cand_flow and "\\" not in cand_flow and cand_flow not in (".", ".."):
                    flow_file = cand_flow
        except Exception:
            pass
    return llm_file, flow_file


def resolve_lora_dir(app_root: Path, lora_dir: Optional[Path]) -> Optional[Path]:
    env_dir = os.environ.get("YTAVERN_COSYVOICE_LORA_DIR", "").strip()
    if env_dir.lower() == "off":
        return None
    cand = Path(env_dir) if env_dir else lora_dir
    if cand is None:
        from backend.core.character_pack import resolve_active_character_pack, resolve_pack_lora_dir
        from backend.core.config_manager import load_user_config
        try:
            cand = resolve_pack_lora_dir(resolve_active_character_pack(load_user_config(), app_root=app_root))
        except FileNotFoundError:
            return None
        if cand is None:
            return None
    cand = cand.resolve()
    llm_file, flow_file = _resolve_manifest_lora_files(cand)
    if (cand / llm_file).is_file() and (cand / flow_file).is_file():
        return cand
    return None


def resolve_recipe_wav_path(
    recipe: EmotionRecipe, app_root: Path, pack_root: Optional[Path] = None,
) -> Path:
    if pack_root is not None:
        candidate = pack_root / recipe.ref_wav_rel
        if candidate.is_file():
            return candidate.resolve()
    return (app_root / recipe.ref_wav_rel).resolve()


def _worker_io(stdin: BinaryIO, stdout: BinaryIO, requests: queue.Queue, replies: queue.Queue) -> None:
    """单个 worker 的收发线程拥有两端管道，所有队列和句柄只属于这一代进程。"""
    try:
        with stdin, stdout:
            while True:
                item = requests.get()
                if item is None:
                    return
                if isinstance(item, tuple):
                    payload, written_event = item
                else:
                    payload, written_event = item, None
                stdin.write(payload)
                stdin.flush()
                if written_event is not None:
                    written_event.set()
                del item, payload, written_event
                while True:
                    response = stdout.readline()
                    if not response:
                        return
                    replies.put(response)
                    terminal = _is_terminal_wire_frame(response)
                    del response
                    if terminal:
                        break
    except OSError as exc:
        replies.put(exc.with_traceback(None))
    finally:
        replies.put(None)


class CosyVoice3Process(BaseTTSEngine):
    engine_id = "cosyvoice3"
    supports_hw_accel = True
    supports_cv3_refactor_options = True
    _STREAM_DRAIN_TIMEOUT_S: float = 30.0
    _CANCEL_DRAIN_TIMEOUT_S: float = 5.0

    def __init__(
        self, app_root: Path, runtime: Path, precision: str = "fp16",
        lora_dir: Optional[Path] = None,
        recipe_wav_resolver: Optional[Callable[[EmotionRecipe], Path]] = None,
    ) -> None:
        if precision not in ("fp16", "fp32"):
            raise ValueError("CosyVoice 精度选项为 fp16 或 fp32。")
        self._app_root = app_root
        self._runtime = runtime.resolve()
        self._python = self._runtime / "python/python.exe"
        self._script = Path(__file__).resolve().parents[2] / "tools/voice/worker.py"
        self._precision = precision
        configured_data = os.environ.get("YTAVERN_USER_DATA", "").strip()
        self._user_data = user_data_path(app_root, configured_data) if configured_data else None
        logging_root = self._user_data or self._runtime
        self._log_path = logging_root / "logs" / f"backend-worker-{os.getpid()}.log"
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._child: Optional[subprocess.Popen] = None
        self._requests: queue.Queue = queue.Queue()
        self._replies: queue.Queue = queue.Queue()
        self._io_thread: Optional[threading.Thread] = None
        self._seq = 0
        self._recipes: dict[str, EmotionRecipe] = {}
        self._anchor = "default_warm"
        self._sample_rate = 24000
        self.lora_available: bool = False
        self._lora_dir = lora_dir
        self._recipe_wav_resolver = recipe_wav_resolver
        self._ref_rotator: dict[str, int] = {}

    def _resolve_lora_dir(self) -> Optional[Path]:
        return resolve_lora_dir(self._app_root, self._lora_dir)

    def _start(self) -> None:
        if not self._python.is_file():
            raise FileNotFoundError(f"未找到 CosyVoice 解释器，请先运行 tools/voice/prepare.py。需要 {self._python}")
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        if self._user_data is not None:
            env["YTAVERN_USER_DATA"] = str(self._user_data)
        for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE"):
            env.pop(key, None)
        # 旧启动器会在 PATH 前面设置其 Python 与本地 DLL 目录。
        host = Path(sys.executable).resolve().parent
        host_dlls = {host, host / "Library/bin", host / "Lib/site-packages/torch/lib"}
        paths = [p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p).resolve() not in host_dlls]
        env["PATH"] = os.pathsep.join([str(self._python.parent), *paths])
        env["PYTHONNOUSERSITE"] = "1"
        cmd = [
            str(self._python), "-B", "-X", "utf8", "-u", str(self._script),
            "--runtime", str(self._runtime), "--precision", self._precision,
        ]
        lora_dir = self._resolve_lora_dir()
        if lora_dir is not None:
            cmd.extend(["--lora-dir", str(lora_dir)])
        child = VoiceWorkerProcess(
            cmd, log_path=self._log_path,
            cwd=self._runtime, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._child = child
        self._requests = queue.Queue()
        self._replies = queue.Queue()
        self._io_thread = threading.Thread(
            target=_worker_io, args=(child.stdin, child.stdout, self._requests, self._replies),
            name="cosyvoice-io", daemon=True,
        )
        try:
            self._io_thread.start()
        except BaseException:
            self._stop()
            raise

    def _stop(self) -> None:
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

    def _exchange(self, request: dict, cancel: Optional[threading.Event] = None) -> tuple[Optional[dict], int]:
        """同一时刻只有一个请求。传输中断时重启一次；普通取消优先优雅排空保活进程，遇管道背压或超时再强停。"""
        for attempt in (1, 2):
            if self._closed.is_set():
                raise RuntimeError("CosyVoice 进程已关闭。")
            if cancel is not None and cancel.is_set():
                return None, attempt
            if self._child is None or self._child.poll() is not None:
                self._stop()
                self._start()
            self._seq += 1
            req_id = self._seq
            request["id"] = req_id
            draining = False
            drain_deadline: Optional[float] = None
            written_event = threading.Event()
            signal = VoiceCancelSignal.issue(request, enabled=cancel is not None)
            try:
                deadline = time.monotonic() + 240
                payload = json.dumps(request, ensure_ascii=True).encode("ascii") + b"\n"
                self._requests.put_nowait((payload, written_event))
                while time.monotonic() < deadline:
                    if self._closed.is_set():
                        self._stop()
                        return None, attempt
                    if not draining and cancel is not None and cancel.is_set():
                        if signal is not None:
                            signal.set()
                        if not written_event.wait(timeout=0.20):
                            # stdin 管道背压阻塞（子进程未读取），必须立即强停避免卡死
                            self._stop()
                            return None, attempt
                        draining = True
                        drain_deadline = min(deadline, time.monotonic() + self._CANCEL_DRAIN_TIMEOUT_S)
                    if draining and drain_deadline is not None and time.monotonic() >= drain_deadline:
                        self._stop()
                        return None, attempt
                    try:
                        item = self._replies.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if item is None:
                        raise EOFError("进程在返回结果前退出。")
                    if isinstance(item, OSError):
                        raise item
                    response = json.loads(item)
                    if response.get("id") != req_id:
                        raise ValueError("请求和回包编号不一致。")
                    if self._closed.is_set():
                        self._stop()
                        return None, attempt
                    if draining or (cancel is not None and cancel.is_set()):
                        return None, attempt
                    if "error" in response:
                        raise RuntimeError(f"CosyVoice 合成失败，{response['error']}")
                    return response, attempt
                raise TimeoutError("语音进程在 240 秒内没有返回。")
            except (OSError, EOFError, ValueError) as exc:
                self._stop()
                if self._closed.is_set() or draining or (cancel is not None and cancel.is_set()):
                    return None, attempt
                if attempt == 2:
                    raise RuntimeError(f"CosyVoice 进程连接失败，诊断日志在 {self._log_path}") from exc
            finally:
                if signal is not None:
                    signal.close()
        raise AssertionError("两次语音请求均已处理。")

    def _reference(self, recipe: EmotionRecipe) -> dict:
        wav = (self._recipe_wav_resolver(recipe) if self._recipe_wav_resolver is not None
               else resolve_recipe_wav_path(recipe, self._app_root))
        return {"reference": str(wav.resolve()), "transcript": recipe.ref_text}

    def _reference_variants(self, recipe: EmotionRecipe) -> list[dict]:
        variants = [self._reference(recipe)]
        for alt_wav_rel, alt_text in getattr(recipe, "alt_refs", ()) or ():
            if not alt_wav_rel or not alt_text:
                continue
            try:
                alt_recipe = dataclasses.replace(recipe, ref_wav_rel=alt_wav_rel, ref_text=alt_text)
                alt_ref = self._reference(alt_recipe)
                if Path(alt_ref["reference"]).is_file():
                    variants.append(alt_ref)
            except Exception:
                continue
        return variants

    def _pick_reference(self, recipe: EmotionRecipe, variant_index: Optional[int] = None) -> dict:
        variants = self._reference_variants(recipe)
        if len(variants) <= 1:
            return variants[0]
        if variant_index is not None:
            return variants[int(variant_index) % len(variants)]
        idx = self._ref_rotator.get(recipe.id, 0)
        self._ref_rotator[recipe.id] = (idx + 1) % len(variants)
        return variants[idx % len(variants)]

    def warmup(self, recipes: dict[str, EmotionRecipe], anchor_id: str = "default_warm") -> None:
        with self._lock:
            if anchor_id not in recipes:
                raise ValueError(f"找不到参考音配方 {anchor_id}")
            primed: set[tuple[str, str]] = set()
            anchor_variants = self._reference_variants(recipes[anchor_id])
            response, _ = self._exchange({"op": "prime", **anchor_variants[0]})
            if response is None:
                raise RuntimeError("准备参考音时语音服务已关闭。")
            primed.add((anchor_variants[0]["reference"], anchor_variants[0]["transcript"]))
            self._sample_rate = int(response["sample_rate"])
            self.lora_available = bool(response.get("lora_available", False))
            for ref in anchor_variants[1:]:
                key = (ref["reference"], ref["transcript"])
                if key in primed:
                    continue
                extra_resp, _ = self._exchange({"op": "prime", **ref})
                if extra_resp is None:
                    raise RuntimeError("预热情绪参考音时语音服务已关闭。")
                primed.add(key)
            for rid, rec in recipes.items():
                if rid == anchor_id:
                    continue
                for ref in self._reference_variants(rec):
                    key = (ref["reference"], ref["transcript"])
                    if key in primed:
                        continue
                    extra_resp, _ = self._exchange({"op": "prime", **ref})
                    if extra_resp is None:
                        raise RuntimeError("预热情绪参考音时语音服务已关闭。")
                    primed.add(key)
            self._recipes = dict(recipes)
            self._anchor = anchor_id
            self._ref_rotator.clear()

    def synthesize_sentence(self, text: str, emotion_id: str, speed: Optional[float] = None,
                            anchor_alpha: Optional[float] = None, seed: int = 42,
                            cancel_event: Optional[threading.Event] = None, prev_emotion_id: Optional[str] = None,
                            prev_speed: Optional[float] = None, transition_smoothing: float = 0.0,
                            lora_enabled: Optional[bool] = None,
                            hw_accel: Optional[bool] = None,
                            compact_pauses: bool = True,
                            paralinguistic_enabled: bool = True,
                            instruct_enabled: bool = True,
                            instruct_override: str = "",
                            ref_variant_index: Optional[int] = None) -> SynthesizedClip:
        with self._lock:
            if not self._recipes:
                raise RuntimeError("请先加载 CosyVoice 参考音配方。")
            recipe = self._recipes.get(emotion_id) or self._recipes[self._anchor]
            rate = float(recipe.default_speed if speed is None else speed)
            if not math.isfinite(rate) or not text.strip():
                raise ValueError("语速应为有限数值，台词应含可朗读文本。")
            recipe_instruct = str(getattr(recipe, "instruct_text", "") or "").strip() if instruct_enabled else ""
            dynamic_instruct = build_dynamic_instruct_text(
                instruct_override or short_empathy_style(recipe, text)
            ) if instruct_enabled else ""
            effective_instruct = dynamic_instruct or recipe_instruct
            use_instruct = bool(effective_instruct)
            ref_payload = (
                self._reference(recipe)
                if use_instruct
                else self._pick_reference(recipe, variant_index=ref_variant_index)
            )
            request: dict = {
                "op": "synthesize",
                "text": text,
                "speed": max(0.75, min(1.30, rate)),
                "seed": int(seed),
                "lora_enabled": True if lora_enabled is None else bool(lora_enabled),
                "hw_accel": True if hw_accel is None else bool(hw_accel),
                "target_lufs": float(recipe.target_dbfs),
                "compact_pauses": should_compact_pauses_for_recipe(recipe, bool(compact_pauses)),
                "paralinguistic_enabled": bool(paralinguistic_enabled),
                **ref_payload,
            }
            if use_instruct:
                request["instruct_text"] = effective_instruct
                llm_scale = float(getattr(recipe, "instruct_llm_scale", 0.5)) if recipe_instruct else 0.65
                request["llm_scale"] = max(0.0, min(1.0, llm_scale))
            response, tries = self._exchange(request, cancel_event)
            if response is None:
                return SynthesizedClip(self._sample_rate, np.empty(0, dtype=np.float32), 0, tries, True, recipe.id)
            audio = np.frombuffer(base64.b64decode(response["pcm"], validate=True), dtype="<f4")
            sr = int(response["sample_rate"])
            if sr != self._sample_rate or not audio.size or not np.isfinite(audio).all():
                raise RuntimeError("语音进程返回的采样率或波形不符合约定。")
            worker_tries = int(response.get("tries", 1))
            return SynthesizedClip(sr, audio, round(audio.size / sr * 1000), max(tries, worker_tries), False, recipe.id)

    def _exchange_stream(
        self,
        request: dict,
        cancel: Optional[threading.Event] = None,
        on_chunk: Optional[Callable[[np.ndarray, int, int], None]] = None,
    ) -> tuple[list[np.ndarray], int, int, bool]:
        """单句流式收发：取消时停发 on_chunk 但继续排空至 done/error，避免残包污染后续请求。"""
        for attempt in (1, 2):
            if self._closed.is_set():
                raise RuntimeError("CosyVoice 进程已关闭。")
            if cancel is not None and cancel.is_set():
                return [], self._sample_rate, attempt, True
            if self._child is None or self._child.poll() is not None:
                self._stop()
                self._start()
            self._seq += 1
            req_id = self._seq
            request["id"] = req_id
            emitted_any = False
            cancelled = False
            drain_deadline: Optional[float] = None
            callback_error: Optional[Exception] = None
            terminal_reached = False
            raw_chunks: list[np.ndarray] = []
            stream_sr = self._sample_rate
            expected_seq = 0
            signal = VoiceCancelSignal.issue(request, enabled=cancel is not None or on_chunk is not None)
            try:
                deadline = time.monotonic() + 240
                self._requests.put_nowait(json.dumps(request, ensure_ascii=True).encode("ascii") + b"\n")
                while time.monotonic() < deadline:
                    if self._closed.is_set():
                        self._stop()
                        return [], self._sample_rate, attempt, True
                    if not cancelled and cancel is not None and cancel.is_set():
                        cancelled = True
                        drain_deadline = min(deadline, time.monotonic() + self._STREAM_DRAIN_TIMEOUT_S)
                    if cancelled:
                        if signal is not None:
                            signal.set()
                        if drain_deadline is not None and time.monotonic() >= drain_deadline:
                            break
                    try:
                        item = self._replies.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if item is None:
                        raise EOFError("进程在返回结果前退出。")
                    if isinstance(item, OSError):
                        raise item
                    frame = json.loads(item)
                    if not isinstance(frame, dict):
                        raise ValueError("语音进程返回了非对象格式的流式帧。")
                    if frame.get("id") != req_id:
                        raise ValueError("请求和回包编号不一致。")
                    event = frame.get("event")
                    if event == "chunk":
                        if not cancelled and cancel is not None and cancel.is_set():
                            cancelled = True
                            drain_deadline = min(deadline, time.monotonic() + self._STREAM_DRAIN_TIMEOUT_S)
                        if cancelled:
                            continue
                        try:
                            pcm = np.frombuffer(base64.b64decode(frame["pcm"], validate=True), dtype="<f4").copy()
                            sr = int(frame["sample_rate"])
                            seq = int(frame.get("seq", expected_seq))
                        except (KeyError, TypeError) as exc:
                            raise ValueError(f"语音进程返回的流式分块缺少必要字段或类型无效: {exc}") from exc
                        if sr != self._sample_rate or not pcm.size or not np.isfinite(pcm).all():
                            raise ValueError("语音进程返回的流式分块采样率或波形不符合约定。")
                        stream_sr = sr
                        raw_chunks.append(pcm)
                        expected_seq += 1
                        if on_chunk is not None:
                            if cancel is not None and cancel.is_set():
                                cancelled = True
                                drain_deadline = min(deadline, time.monotonic() + self._STREAM_DRAIN_TIMEOUT_S)
                                continue
                            emitted_any = True
                            try:
                                on_chunk(pcm, sr, seq)
                            except Exception as cb_exc:
                                callback_error = cb_exc
                                cancelled = True
                                drain_deadline = min(deadline, time.monotonic() + self._STREAM_DRAIN_TIMEOUT_S)
                            else:
                                if cancel is not None and cancel.is_set():
                                    cancelled = True
                                    drain_deadline = min(deadline, time.monotonic() + self._STREAM_DRAIN_TIMEOUT_S)
                    elif event == "done":
                        if "lora_available" in frame:
                            self.lora_available = bool(frame["lora_available"])
                        terminal_reached = True
                        break
                    elif event == "error":
                        terminal_reached = True
                        if callback_error is not None:
                            break
                        if cancelled or self._closed.is_set() or (cancel is not None and cancel.is_set()):
                            break
                        raise RuntimeError(f"CosyVoice 流式合成失败，{frame.get('error', '未知错误')}")
                    else:
                        raise ValueError(f"语音进程返回了未知的流式事件 {event!r}。")
                if not terminal_reached:
                    self._stop()
                    if callback_error is None:
                        if cancelled or self._closed.is_set() or (cancel is not None and cancel.is_set()):
                            return [], self._sample_rate, attempt, True
                        raise TimeoutError("语音进程在 240 秒内没有完成流式返回。")
            except (OSError, EOFError, ValueError) as exc:
                self._stop()
                if callback_error is not None:
                    raise callback_error
                if self._closed.is_set() or cancelled or (cancel is not None and cancel.is_set()):
                    return [], self._sample_rate, attempt, True
                if emitted_any or attempt == 2:
                    raise RuntimeError(f"CosyVoice 进程连接失败，诊断日志在 {self._log_path}") from exc
                continue
            finally:
                if signal is not None:
                    signal.close()
            if callback_error is not None:
                raise callback_error
            if cancelled or self._closed.is_set() or (cancel is not None and cancel.is_set()):
                return [], self._sample_rate, attempt, True
            return raw_chunks, stream_sr, attempt, False
        raise AssertionError("两次流式语音请求均已处理。")

    def synthesize_sentence_stream(
        self,
        text: str,
        emotion_id: str,
        *,
        speed: Optional[float] = None,
        anchor_alpha: Optional[float] = None,
        seed: int = 42,
        cancel_event: Optional[threading.Event] = None,
        on_chunk: Optional[Callable[[np.ndarray, int, int], None]] = None,
        lora_enabled: bool = True,
        hw_accel: Optional[bool] = None,
        prev_emotion_id: Optional[str] = None,
        prev_speed: Optional[float] = None,
        transition_smoothing: float = 0.0,
        compact_pauses: bool = True,
        paralinguistic_enabled: bool = True,
        instruct_enabled: bool = True,
        instruct_override: str = "",
    ) -> SynthesizedClip:
        with self._lock:
            if not self._recipes:
                raise RuntimeError("请先加载 CosyVoice 参考音配方。")
            recipe = self._recipes.get(emotion_id) or self._recipes[self._anchor]
            rate = float(recipe.default_speed if speed is None else speed)
            if not math.isfinite(rate) or not text.strip():
                raise ValueError("语速应为有限数值，台词应含可朗读文本。")
            clamped_rate = max(0.75, min(1.30, rate))
            recipe_instruct = str(getattr(recipe, "instruct_text", "") or "").strip() if instruct_enabled else ""
            use_instruct = bool(instruct_enabled and (
                recipe_instruct or build_dynamic_instruct_text(instruct_override or short_empathy_style(recipe, text))
            ))
            if resolve_cosyvoice_speed(clamped_rate) != 1.0 or use_instruct:
                return self.synthesize_sentence(
                    text,
                    emotion_id,
                    speed=speed,
                    anchor_alpha=anchor_alpha,
                    seed=seed,
                    cancel_event=cancel_event,
                    prev_emotion_id=prev_emotion_id,
                    prev_speed=prev_speed,
                    transition_smoothing=transition_smoothing,
                    lora_enabled=lora_enabled,
                    hw_accel=hw_accel,
                    compact_pauses=compact_pauses,
                    paralinguistic_enabled=paralinguistic_enabled,
                    instruct_enabled=instruct_enabled,
                    instruct_override=instruct_override,
                )
            request = {
                "op": "synthesize_stream",
                "text": text,
                "speed": 1.0,
                "seed": int(seed),
                "lora_enabled": True if lora_enabled is None else bool(lora_enabled),
                "hw_accel": True if hw_accel is None else bool(hw_accel),
                "paralinguistic_enabled": bool(paralinguistic_enabled),
                **self._pick_reference(recipe),
            }
            raw_chunks, stream_sr, tries, cancelled = self._exchange_stream(
                request,
                cancel=cancel_event,
                on_chunk=on_chunk,
            )
            if cancelled:
                return SynthesizedClip(self._sample_rate, np.empty(0, dtype=np.float32), 0, tries, True, recipe.id)
            if not raw_chunks:
                raise RuntimeError("语音进程未返回可播放的流式波形。")
            merged = np.concatenate(raw_chunks).astype(np.float32, copy=False)
            trimmed = trim_edge_silence_and_fade(merged, stream_sr)
            audio = normalize_lufs(trimmed, stream_sr, target_lufs=float(recipe.target_dbfs))
            if stream_sr != self._sample_rate or not audio.size or not np.isfinite(audio).all():
                raise RuntimeError("语音进程返回的采样率或波形不符合约定。")
            return SynthesizedClip(stream_sr, audio, round(audio.size / stream_sr * 1000), tries, False, recipe.id)
