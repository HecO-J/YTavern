# -*- coding: utf-8 -*-
"""通用 LLM 连接与流式输出抽象（开放能力声明与插件协议契约）。"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Literal, Optional

from backend.core.async_limits import timeout_at
from backend.llm.failures import model_failure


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


@dataclass
class ConnectionProfile:
    """与预设完全解耦的通用 API 连接配置（不含明文 Key）。"""

    id: str
    name: str
    provider_type: Literal["openai_compat", "anthropic", "gemini"] = "openai_compat"
    base_url: str = "https://api.deepseek.com"
    model_id: str = "deepseek-flash"
    timeout_s: float = 90.0
    proxy_url: Optional[str] = None
    supports_stream_usage: bool = True
    supports_system_role: bool = True
    supports_vision: bool = True
    strip_history_reasoning: bool = True
    thinking_mode: Literal["auto", "native_on", "native_off", "tag_fallback"] = "auto"
    extra_headers: Dict[str, str] = field(default_factory=dict)
    extra_body: Dict[str, Any] = field(default_factory=dict)
    context_window: Optional[int] = None
    input_token_limit: Optional[int] = None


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
        has_reply = False
        terminal = StreamChunk(kind="error", error_message=model_failure("interrupted").notice)
        # HTTP read timeouts alone cannot detect a peer sending only heartbeats.
        # Time just the wait for real progress, never downstream playback or DB work.
        idle = float(profile.timeout_s)
        loop = asyncio.get_running_loop()
        # Reasoning tokens show network progress, not completion. Allow longer
        # deliberation for explicitly deep profiles but cap accumulated thought
        # before any consumer (including SSE snapshots) can buffer the excess.
        deep = profile.thinking_mode == "native_on" or profile.extra_body.get("reasoning_effort") in ("max", "xhigh")
        thought_left = 524288 if deep else 131072
        first_reply_left = idle * (8 if deep else 3)
        idle_left = idle
        async with aclosing(self._stream_chat(profile, api_key, messages, params)) as events:
            while True:
                before = loop.time()
                first_limit = not has_reply and first_reply_left <= idle_left
                wait = first_reply_left if first_limit else idle_left
                try:
                    if wait <= 0:
                        raise TimeoutError
                    async with timeout_at(before + wait):
                        chunk = await anext(events)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    code = "reasoning_timeout" if first_limit else "timeout"
                    terminal = StreamChunk(kind="error", error_message=model_failure(code).notice)
                    break
                elapsed = loop.time() - before
                first_reply_left -= elapsed
                if chunk.kind == "thought_delta":
                    thought_left -= max(1, len(chunk.text))
                    if thought_left < 0:
                        terminal = StreamChunk(kind="error", error_message=model_failure("reasoning_limit").notice)
                        break
                progress = chunk.kind in ("thought_delta", "content_delta") and bool(chunk.text.strip())
                if chunk.kind == "content_delta" and progress:
                    has_reply = True
                if chunk.kind in ("done", "error"):
                    terminal = chunk
                    if chunk.kind == "done" and not has_reply:
                        terminal = StreamChunk(kind="error", error_message=model_failure("empty").notice)
                    break
                # Preserve spaces and line breaks in the reply, but do not let
                # an endless stream of blank deltas keep a stalled turn alive.
                idle_left = idle if progress else idle_left - elapsed
                yield chunk
        # Close the response before consumers can break/raise on a terminal event.
        yield terminal

    async def _stream_chat(
        self, profile: ConnectionProfile, api_key: str, messages: List[Dict[str, Any]], params: GenerationParams,
    ) -> AsyncIterator[StreamChunk]:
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
        async for ch in self.stream_chat(profile, api_key, messages, params):
            if ch.kind == "thought_delta":
                thought_parts.append(ch.text)
            elif ch.kind == "content_delta":
                content_parts.append(ch.text)
            elif ch.kind == "usage":
                usage = {
                    "prompt_tokens": ch.prompt_tokens,
                    "cached_tokens": ch.cached_tokens,
                    "completion_tokens": ch.completion_tokens,
                }
            elif ch.kind == "error":
                raise RuntimeError(ch.error_message)
        return {
            "thought": "".join(thought_parts),
            "content": "".join(content_parts),
            "usage": usage,
        }
