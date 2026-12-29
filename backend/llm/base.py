# -*- coding: utf-8 -*-
"""通用 LLM 连接与流式输出抽象（开放能力声明与插件协议契约）。"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field, replace
import json
import logging
import re
from typing import Any, AsyncIterator, Callable, Dict, List, Literal, Optional, get_args

from backend.core.async_limits import timeout_at
from backend.core.security import redact_text
from backend.llm.contracts import (
    GenerationPurpose, ModelCapabilities, ResolvedGeneration, StreamLifecycle, StreamStatus, ThinkingMode,
)
from backend.llm.failures import model_failure


_LOGGER = logging.getLogger("ytavern.llm.stream")
_FINISH_REASONS = {
    "stop", "length", "max_tokens", "max_output_tokens", "soft_limit", "end_turn", "stop_sequence",
    "tool_calls", "function_call", "tool_use", "pause_turn", "refusal", "content_filter", "completed",
}


@dataclass(frozen=True)
class AdapterCapabilities:
    """适配器与当前激活模型的能力声明，供多模态降级与界面能力展示。"""

    protocol: str = "openai_compat"
    supports_vision: bool = True
    supports_native_thinking: bool = True
    supports_system_role: bool = True
    supports_streaming: bool = True


@dataclass(frozen=True)
class StreamChunk:
    """所有 LLM 适配器统一吐出的标准事件单元。"""

    kind: Literal["thought_delta", "content_delta", "usage", "done", "error"]
    text: str = ""
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = ""
    error_message: str = ""
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    usage_incomplete: bool = False
    error_code: str = ""
    error_phase: str = ""


@dataclass
class ConnectionProfile:
    """与预设完全解耦的通用 API 连接配置（不含明文 Key）。"""

    id: str
    name: str
    provider_type: str = "openai_compat"
    base_url: str = "https://api.deepseek.com"
    model_id: str = "deepseek-flash"
    timeout_s: float = 90.0
    proxy_url: Optional[str] = None
    supports_stream_usage: bool = True
    supports_system_role: bool = True
    supports_vision: bool = True
    strip_history_reasoning: bool = True
    thinking_mode: ThinkingMode = "auto"
    extra_headers: Dict[str, str] = field(default_factory=dict)
    extra_body: Dict[str, Any] = field(default_factory=dict)
    context_window: Optional[int] = None
    input_token_limit: Optional[int] = None
    vendor: str = ""
    vendor_dialect: str = ""
    capabilities: Optional[ModelCapabilities] = None
    output_token_limit: Optional[int] = None
    requires_key: bool = True


@dataclass
class GenerationParams:
    temperature: float = 0.85
    top_p: float = 0.95
    max_tokens: int = 2048
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    stop: Optional[List[str]] = None
    soft_content_char_limit: int = 420
    extra_params: Dict[str, Any] = field(default_factory=dict)
    purpose: str = "chat"
    on_status: Optional[Callable[[StreamStatus], None]] = None
    resolved: Optional[ResolvedGeneration] = None
    request_id: str = ""


def _notify(params: GenerationParams, status: StreamStatus) -> None:
    if params.on_status is not None:
        try:
            params.on_status(status)
        except Exception:
            # An optional UI observer must not interrupt the response.
            pass


def _failure(code: str, phase: str) -> StreamChunk:
    return StreamChunk(kind="error", error_message=model_failure(code).notice, error_code=code, error_phase=phase)


class _StreamState:
    """Per-request budgets and progress. Only time spent reading the adapter counts."""

    def __init__(self, profile: ConnectionProfile, params: GenerationParams):
        self.params = params
        self.phase = "headers"
        self.headers_ms: Optional[int] = None
        self.first_token_ms: Optional[int] = None
        self.last_queued_ms: Optional[int] = None
        self.reasoning = False
        self.has_reply = False
        self.saw_usage = False
        self.usage_incomplete = False
        self.tail_grace_left: Optional[float] = None
        self.tail_finish_reason = ""

        deep = params.resolved.deep_thinking if params.resolved is not None else (
            profile.thinking_mode == "native_on" or profile.extra_body.get("reasoning_effort") in ("max", "xhigh")
        )
        self.idle = self.idle_left = float(profile.timeout_s)
        self.first_reply_left = self.idle * (8 if deep else 3)
        self.thought_left = 524288 if deep else 131072

    def wait_budget(self) -> tuple[float, str]:
        if self.tail_grace_left is not None:
            return self.tail_grace_left, "timeout"
        if not self.has_reply and self.first_reply_left <= self.idle_left:
            return self.first_reply_left, "reasoning_timeout"
        return self.idle_left, "timeout"

    def lifecycle(self, item: StreamLifecycle, elapsed_ms: int) -> None:
        if type(item.elapsed_ms) is int and item.elapsed_ms > 0:
            elapsed_ms = item.elapsed_ms
        if item.event == "headers_received" and self.phase == "headers":
            self.headers_ms = elapsed_ms
            self.phase = "first_token"
            self.idle_left = self.idle
            _notify(self.params, StreamStatus("waiting_first_token", elapsed_ms))
        elif item.event == "heartbeat" and self.first_token_ms is None:
            if self.last_queued_ms is None or elapsed_ms - self.last_queued_ms >= 1000:
                self.last_queued_ms = elapsed_ms
                _notify(self.params, StreamStatus("queued", elapsed_ms))
        elif item.event == "tail_grace" and self.tail_grace_left is None:
            # A second finish frame must not extend the original deadline.
            self.tail_grace_left = max(0.2, min(5.0, float(item.grace_s)))
            self.tail_finish_reason = item.pending_finish_reason or "stop"

    def consume(self, item: StreamChunk | StreamLifecycle, waited: float, elapsed_ms: int) -> Optional[StreamChunk]:
        self.first_reply_left -= waited
        self.idle_left -= waited
        if self.tail_grace_left is not None:
            self.tail_grace_left -= waited
        if isinstance(item, StreamLifecycle):
            self.lifecycle(item, elapsed_ms)
            return None

        if item.kind == "usage":
            # Each usage chunk is a cumulative snapshot. A later frame can fill a missing counter.
            self.saw_usage = True
            self.usage_incomplete = item.usage_incomplete
        else:
            self.usage_incomplete |= item.usage_incomplete
        if item.kind == "thought_delta":
            # Enforce the cap before any consumer can buffer excess reasoning.
            self.thought_left -= max(1, len(item.text))
            if self.thought_left < 0:
                return _failure("reasoning_limit", self.phase)
        # Preserve whitespace without letting it refresh idle time.
        if item.kind in ("thought_delta", "content_delta") and item.text.strip():
            self.idle_left = self.idle
            self.phase = "stream"
            if self.first_token_ms is None:
                self.first_token_ms = elapsed_ms
            if item.kind == "content_delta":
                self.has_reply = True
            elif not self.reasoning:
                self.reasoning = True
                _notify(self.params, StreamStatus("reasoning", elapsed_ms))
        return item

    def finish(self, terminal: Optional[StreamChunk]) -> StreamChunk:
        if terminal is not None and terminal.kind == "error":
            # Never infer a local deadline from an upstream error code (including HTTP 408/504).
            code = terminal.error_code or model_failure(terminal.error_message).code
            return replace(terminal, error_code=code, error_phase=terminal.error_phase or self.phase)
        # EOF is only a successful end after an explicit upstream finish signal.
        if terminal is None and self.tail_grace_left is None:
            return _failure("interrupted", self.phase)
        if not self.has_reply:
            return _failure("empty", self.phase)
        if terminal is None:
            self.usage_incomplete |= not self.saw_usage
            return StreamChunk(kind="done", finish_reason=self.tail_finish_reason, usage_incomplete=self.usage_incomplete)
        return replace(terminal, finish_reason=terminal.finish_reason or self.tail_finish_reason,
                       usage_incomplete=self.usage_incomplete)


def _log_stream(
    profile: ConnectionProfile, params: GenerationParams, api_key: str, terminal: StreamChunk,
    state: _StreamState, total_ms: int,
) -> None:
    if not _LOGGER.isEnabledFor(logging.INFO):
        return

    def identifier(value: str) -> str:
        # IDs can come from custom gateways. Reject URLs, query strings and free text.
        if not isinstance(value, str) or not re.fullmatch(r"[\w.-][\w./:+-]{0,191}", value) or "://" in value:
            return ""
        return "" if api_key and api_key in value else redact_text(value)

    record = {
        "req_id": identifier(params.request_id),
        "purpose": params.purpose if params.purpose in get_args(GenerationPurpose) else "unknown",
        "protocol": identifier(profile.provider_type),
        "vendor": identifier(profile.vendor),
        "model_id": identifier(profile.model_id),
        "headers_ms": state.headers_ms,
        "first_token_ms": state.first_token_ms,
        "total_ms": total_ms,
        "error_phase": terminal.error_phase if terminal.error_phase in ("headers", "first_token", "stream") else "",
        "usage_incomplete": state.usage_incomplete,
    }
    # Upstream finish reasons and error strings are untrusted, even on success.
    if terminal.kind == "done":
        reason = terminal.finish_reason
        record["finish_reason"] = reason if isinstance(reason, str) and reason in _FINISH_REASONS else "unknown"
    else:
        record["error_code"] = model_failure(terminal.error_code).code
    _LOGGER.info(json.dumps(record, ensure_ascii=False))


class LLMAdapter:
    """所有模型接入层的抽象基类。"""

    capabilities = AdapterCapabilities()

    async def stream_chat(
        self,
        profile: ConnectionProfile,
        api_key: str,
        messages: List[Dict[str, Any]],
        params: GenerationParams,
    ) -> AsyncIterator[StreamChunk]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        state = _StreamState(profile, params)
        terminal = None
        _notify(params, StreamStatus("waiting_headers"))
        try:
            async with aclosing(self._stream_chat(profile, api_key, messages, params)) as events:
                while True:
                    # HTTP read timeouts alone cannot detect a peer sending only heartbeats.
                    wait, timeout_code = state.wait_budget()
                    before = loop.time()
                    try:
                        if wait <= 0:
                            raise TimeoutError
                        async with timeout_at(before + wait):
                            item = await anext(events)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        # Only expiry of our own tail read may complete like a clean EOF.
                        if state.tail_grace_left is None:
                            terminal = _failure(timeout_code, state.phase)
                        break
                    now = loop.time()
                    chunk = state.consume(item, now - before, int((now - started) * 1000))
                    if chunk is None:
                        continue
                    if chunk.kind in ("done", "error"):
                        terminal = chunk
                        break
                    yield chunk
            terminal = state.finish(terminal)
        finally:
            _log_stream(profile, params, api_key, terminal or _failure("interrupted", state.phase),
                        state, int((loop.time() - started) * 1000))
        # Close the response before consumers can break/raise on a terminal event.
        yield terminal

    async def _stream_chat(
        self, profile: ConnectionProfile, api_key: str, messages: List[Dict[str, Any]], params: GenerationParams,
    ) -> AsyncIterator[StreamChunk | StreamLifecycle]:
        raise NotImplementedError
        if False:
            yield StreamChunk(kind="done")

    async def complete_once(
        self,
        profile: ConnectionProfile,
        api_key: str,
        messages: List[Dict[str, Any]],
        params: GenerationParams,
    ) -> Dict[str, Any]:
        thought_parts: List[str] = []
        content_parts: List[str] = []
        usage: Dict[str, int] = {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
        usage_meta = {"cache_write_tokens": 0, "reasoning_tokens": 0}
        usage_incomplete = False
        finish_reason = ""
        async for ch in self.stream_chat(profile, api_key, messages, params):
            if ch.kind == "thought_delta":
                thought_parts.append(ch.text)
            elif ch.kind == "content_delta":
                content_parts.append(ch.text)
            elif ch.kind == "usage":
                usage_incomplete = ch.usage_incomplete
                usage = {
                    "prompt_tokens": ch.prompt_tokens,
                    "cached_tokens": ch.cached_tokens,
                    "completion_tokens": ch.completion_tokens,
                }
                usage_meta = {"cache_write_tokens": ch.cache_write_tokens, "reasoning_tokens": ch.reasoning_tokens}
            elif ch.kind == "done":
                usage_incomplete |= ch.usage_incomplete
                finish_reason = ch.finish_reason
            elif ch.kind == "error":
                raise RuntimeError(ch.error_message)
        return {
            "thought": "".join(thought_parts),
            "content": "".join(content_parts),
            "usage": usage,
            "finish_reason": finish_reason,
            "usage_incomplete": usage_incomplete,
            "usage_meta": usage_meta,
        }
