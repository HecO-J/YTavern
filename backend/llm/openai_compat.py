# -*- coding: utf-8 -*-
"""通用 OpenAI-Compatible 流式客户端（支持 DeepSeek/OneAPI/OpenRouter/Ollama），基于共享 HTTPX 传输层。"""
from __future__ import annotations

from typing import Any, AsyncIterator, Dict, List

import httpx

from backend.llm.base import AdapterCapabilities, ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.contracts import StreamLifecycle
from backend.llm.endpoints import resolve_endpoint
from backend.llm.transport import (
    SSEReadBudget, TagThoughtSplitter, adapter_generation, build_async_client, iter_sse_events,
    merge_usage_counts, open_sse_stream, stream_error,
)


def normalize_openai_chat_url(base_url: str) -> str:
    return resolve_endpoint("openai_compat", base_url, "chat")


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


def _usage(totals: dict[str, int], usage: dict) -> StreamChunk:
    merge_usage_counts(totals, usage, "prompt_tokens", "completion_tokens", "cached_tokens",
                       "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "reasoning_tokens",
                       "cache_write_tokens", "cache_creation_input_tokens")
    merge_usage_counts(totals, usage.get("prompt_tokens_details"), "cached_tokens", "cache_write_tokens",
                       "cache_creation_input_tokens")
    merge_usage_counts(totals, usage.get("completion_tokens_details"), "reasoning_tokens")
    cached = totals.get("prompt_cache_hit_tokens") or totals.get("cached_tokens", 0)
    prompt = totals.get("prompt_tokens", 0)
    split_prompt = "prompt_cache_hit_tokens" in totals and "prompt_cache_miss_tokens" in totals
    if not prompt and split_prompt:
        prompt = totals["prompt_cache_hit_tokens"] + totals["prompt_cache_miss_tokens"]
    return StreamChunk(
        kind="usage", prompt_tokens=prompt, cached_tokens=min(prompt, cached),
        completion_tokens=totals.get("completion_tokens", 0),
        cache_write_tokens=totals.get("cache_write_tokens") or totals.get("cache_creation_input_tokens", 0),
        reasoning_tokens=totals.get("reasoning_tokens", 0),
        usage_incomplete=("prompt_tokens" not in totals and not split_prompt) or "completion_tokens" not in totals,
    )


class OpenAICompatAdapter(LLMAdapter):
    """标准 OpenAI Chat Completions SSE 适配器。"""

    capabilities = AdapterCapabilities(protocol="openai_compat")

    async def _stream_chat(
        self, profile: ConnectionProfile, api_key: str, messages: List[Dict[str, Any]], params: GenerationParams,
    ) -> AsyncIterator[StreamChunk | StreamLifecycle]:
        resolved = adapter_generation(profile, params, self.capabilities.protocol)
        url = resolve_endpoint("openai_compat", profile.base_url, "chat", vendor=profile.vendor, model_id=profile.model_id)
        headers = {
            "Content-Type": "application/json", "Accept": "text/event-stream",
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
            **resolved.extra_headers,
        }
        payload = {
            **({"stream_options": {"include_usage": True}} if profile.supports_stream_usage else {}),
            **{k: v for k, v in resolved.extra_body.items() if k not in ("max_tokens", "max_completion_tokens")},
            **resolved.vendor_body,
            "model": resolved.model_id,
            "messages": sanitize_messages_for_openai(messages, strip_reasoning=profile.strip_history_reasoning),
            "stream": True,
            resolved.output_length_field: resolved.max_output_tokens,
        }
        for key in ("temperature", "top_p", "presence_penalty", "frequency_penalty"):
            value = getattr(resolved, key)
            if value is not None:
                payload[key] = value
        if resolved.stop:
            payload["stop"] = list(resolved.stop)

        try:
            async with open_sse_stream(build_async_client, profile, url, headers, payload,
                                       retry_stream_options=True) as resp:
                yield StreamLifecycle("headers_received", status_code=resp.status_code)
                async for chunk in self._consume_sse(resp, resolved.soft_content_char_limit):
                    yield chunk
        except Exception as exc:
            yield stream_error(exc)

    async def _consume_sse(self, resp: httpx.Response, soft_limit: int) -> AsyncIterator[StreamChunk | StreamLifecycle]:
        tags = TagThoughtSplitter()
        budget = SSEReadBudget()
        finish = ""
        emitted_chars = 0
        totals: dict[str, int] = {}
        pending_usage = None
        reported = False
        try:
            async for event, obj in iter_sse_events(resp, budget=budget):
                if event == "[DONE]":
                    finish = finish or "stop"
                    break
                if event == "ping":
                    yield StreamLifecycle("heartbeat")
                    continue
                if event == "error" or obj.get("error") is not None:
                    yield stream_error(obj.get("error") or obj)
                    return

                choice = (obj.get("choices") or [{}])[0]
                reason = choice.get("finish_reason")
                delta = choice.get("delta") or {}
                if delta.get("refusal"):
                    reason = "refusal"
                if reason and reason not in ("stop", "length"):
                    yield stream_error(reason, finish_reason=reason)
                    return
                if isinstance(obj.get("usage"), dict):
                    pending_usage = _usage(totals, obj["usage"])
                    if finish and not pending_usage.usage_incomplete:
                        yield pending_usage
                        pending_usage = None
                        reported = True
                if finish:
                    continue

                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    yield StreamChunk(kind="thought_delta", text=reasoning)

                content = delta.get("content")
                soft_stop = False
                if isinstance(content, str):
                    for kind, text in tags.feed(content):
                        if kind == "content_delta":
                            emitted_chars += len(text)
                            if 0 < soft_limit <= emitted_chars and any(p in text for p in "。！？!?"):
                                soft_stop = True
                        yield StreamChunk(kind=kind, text=text)
                if not reason and not soft_stop:
                    continue
                for kind, text in tags.flush():
                    yield StreamChunk(kind=kind, text=text)
                # Only final usage is authoritative. A running counter from before
                # the cut must not make a stalled soft-limit drain look complete.
                finish = reason or "soft_limit"
                if finish == "soft_limit":
                    budget.events_left, budget.bytes_left = 32, 32 * 1024
                    # Keep input/cache totals if the final frame only reports output.
                    totals.pop("completion_tokens", None)
                    pending_usage = None
                elif pending_usage is not None and not pending_usage.usage_incomplete:
                    yield pending_usage
                    pending_usage = None
                    reported = True
                yield StreamLifecycle("tail_grace", grace_s=1.5 if finish == "soft_limit" else 2.5,
                                      pending_finish_reason=finish)
        except (httpx.ReadTimeout, TimeoutError):
            # A socket read deadline after a finish marker can only cost us final usage.
            # SSE error frames return above and never enter this path.
            if not finish:
                raise
        except httpx.TransportError:
            if finish != "soft_limit":
                raise
            # A lost connection after a local cut can only cost usage. Parse failures still fail.
        for kind, text in tags.flush():
            yield StreamChunk(kind=kind, text=text)
        if pending_usage is not None and totals:
            # A bare [DONE] may be the provider's only finish signal.
            yield pending_usage
            reported = not pending_usage.usage_incomplete
        if finish:
            yield StreamChunk(kind="done", finish_reason=finish, usage_incomplete=not reported)
