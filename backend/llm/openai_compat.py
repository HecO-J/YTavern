# -*- coding: utf-8 -*-
"""通用 OpenAI-Compatible 流式客户端（支持 DeepSeek/OneAPI/OpenRouter/Ollama），基于共享 HTTPX 传输层。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Dict, List

import httpx

from backend.llm.failures import model_failure
from backend.llm.base import AdapterCapabilities, ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.transport import (
    TagThoughtSplitter, apply_generation_options, build_async_client, format_http_error, iter_sse_data_lines, read_error_prefix,
    merge_usage_counts,
)


def normalize_openai_chat_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    if clean.endswith("/v1"):
        return clean + "/chat/completions"
    return clean + "/v1/chat/completions"


def sanitize_messages_for_openai(messages: List[Dict[str, Any]], strip_reasoning: bool = True) -> List[Dict[str, Any]]:
    """严格剔除历史消息中的 reasoning_content / 自定义元数据，避免 DeepSeek 等返回 HTTP 400。"""
    out: List[Dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role", "user"))
        content = msg.get("content", "")
        cleaned: Dict[str, Any] = {"role": role, "content": content}
        if not strip_reasoning and "reasoning_content" in msg:
            cleaned["reasoning_content"] = msg["reasoning_content"]
        if "name" in msg and msg["name"]:
            cleaned["name"] = str(msg["name"])
        out.append(cleaned)
    return out


class OpenAICompatAdapter(LLMAdapter):
    """标准 OpenAI Chat Completions SSE 适配器。"""

    capabilities = AdapterCapabilities(
        protocol="openai_compat",
        supports_vision=True,
        supports_native_thinking=True,
        supports_system_role=True,
        supports_streaming=True,
    )

    async def _stream_chat(
        self,
        profile: ConnectionProfile,
        api_key: str,
        messages: List[Dict[str, Any]],
        params: GenerationParams,
    ) -> AsyncIterator[StreamChunk]:
        url = normalize_openai_chat_url(profile.base_url)
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        headers.update(profile.extra_headers)

        payload: Dict[str, Any] = {
            "model": profile.model_id,
            "messages": sanitize_messages_for_openai(messages, strip_reasoning=profile.strip_history_reasoning),
            "stream": True,
            "max_tokens": int(params.max_tokens),
        }
        if params.temperature is not None:
            payload["temperature"] = float(params.temperature)
        if params.top_p is not None:
            payload["top_p"] = float(params.top_p)
        if params.presence_penalty is not None:
            payload["presence_penalty"] = float(params.presence_penalty)
        if params.frequency_penalty is not None:
            payload["frequency_penalty"] = float(params.frequency_penalty)
        if params.stop:
            payload["stop"] = list(params.stop)
        if profile.supports_stream_usage:
            payload["stream_options"] = {"include_usage": True}

        if profile.thinking_mode == "native_on":
            payload["thinking"] = {"type": "enabled"}
        elif profile.thinking_mode == "native_off":
            payload["thinking"] = {"type": "disabled"}

        apply_generation_options(payload, {**profile.extra_body, **params.extra_params}, messages,
                                 {"messages"}, unpack_extra_body=True)

        tag_mode = TagThoughtSplitter()
        try:
            async with await asyncio.to_thread(build_async_client, profile.timeout_s, profile.proxy_url) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 300:
                        raw_err = await read_error_prefix(resp)
                        err_txt = raw_err.decode("utf-8", errors="replace")[:500]
                        if resp.status_code == 400 and "stream_options" in payload and "stream_options" in err_txt.lower():
                            payload.pop("stream_options", None)
                            async with client.stream("POST", url, headers=headers, json=payload) as resp2:
                                async for chunk in self._consume_sse(resp2, tag_mode, params.soft_content_char_limit, api_key):
                                    yield chunk
                                return
                        yield StreamChunk(kind="error", error_message=format_http_error(resp.status_code, raw_err, api_key))
                        return

                    async for chunk in self._consume_sse(resp, tag_mode, params.soft_content_char_limit, api_key):
                        yield chunk
        except Exception as e:
            yield StreamChunk(kind="error", error_message=model_failure(e).detail)

    async def _consume_sse(
        self,
        resp: httpx.Response,
        tag_mode: TagThoughtSplitter,
        soft_limit: int,
        api_key: str,
    ) -> AsyncIterator[StreamChunk]:
        if resp.status_code >= 300:
            raw_err = await read_error_prefix(resp)
            yield StreamChunk(kind="error", error_message=format_http_error(resp.status_code, raw_err, api_key))
            return

        finish_reason = ""
        emitted_chars = 0
        totals: dict[str, int] = {}
        async for data_str in iter_sse_data_lines(resp):
            if data_str == "[DONE]":
                finish_reason = finish_reason or "stop"
                break
            if data_str.strip().lower() in ("", "ping", "keepalive"):
                continue
            obj = json.loads(data_str)

            error = obj.get("error")
            if error is not None:
                yield StreamChunk(kind="error", error_message=model_failure(error).detail)
                return
            usage = obj.get("usage")
            if isinstance(usage, dict):
                merge_usage_counts(totals, usage, "prompt_tokens", "completion_tokens",
                                   "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
                merge_usage_counts(totals, usage.get("prompt_tokens_details"), "cached_tokens")
                cached = totals.get("prompt_cache_hit_tokens") or totals.get("cached_tokens", 0)
                prompt = totals.get("prompt_tokens", 0)
                if not prompt and "prompt_cache_hit_tokens" in totals and "prompt_cache_miss_tokens" in totals:
                    prompt = totals["prompt_cache_hit_tokens"] + totals["prompt_cache_miss_tokens"]
                yield StreamChunk(kind="usage", prompt_tokens=prompt, cached_tokens=min(prompt, cached),
                                  completion_tokens=totals.get("completion_tokens", 0))

            choices = obj.get("choices") or []
            if not choices:
                continue
            c0 = choices[0]
            if c0.get("finish_reason"):
                finish_reason = str(c0["finish_reason"])
                if finish_reason in ("error", "content_filter"):
                    yield StreamChunk(kind="error", error_message=model_failure(finish_reason).detail)
                    return
            delta = c0.get("delta") or {}

            r_delta = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(r_delta, str) and r_delta:
                tag_mode.saw_native_reasoning = True
                yield StreamChunk(kind="thought_delta", text=r_delta)

            c_delta = delta.get("content")
            if isinstance(c_delta, str) and c_delta:
                for skind, stxt in tag_mode.feed(c_delta):
                    if stxt:
                        if skind == "content_delta":
                            emitted_chars += len(stxt)
                        yield StreamChunk(kind=skind, text=stxt)

            if soft_limit > 0 and emitted_chars >= soft_limit and c_delta and any(p in str(c_delta) for p in ("。", "！", "？", "!", "?")):
                for tail_kind, tail_txt in tag_mode.flush():
                    if tail_txt:
                        yield StreamChunk(kind=tail_kind, text=tail_txt)
                yield StreamChunk(kind="done", finish_reason="soft_limit")
                return

        for tail_kind, tail_txt in tag_mode.flush():
            if tail_txt:
                yield StreamChunk(kind=tail_kind, text=tail_txt)
        if finish_reason:
            yield StreamChunk(kind="done", finish_reason=finish_reason)
