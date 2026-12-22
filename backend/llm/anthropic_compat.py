# -*- coding: utf-8 -*-
"""Anthropic Messages 原生流式适配器（支持 Ephemeral 缓存断点、top_p/stop_sequences 与共享标签兜底）。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Dict, List

from backend.llm.failures import model_failure
from backend.llm.base import AdapterCapabilities, ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.transport import (
    TagThoughtSplitter, apply_generation_options, build_async_client, format_http_error, iter_sse_data_lines, read_error_prefix,
    merge_usage_counts, split_system_context,
)


def _to_anthropic_blocks(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, str):
        s = content.strip()
        return [{"type": "text", "text": s}] if s else []
    if isinstance(content, list):
        blocks: List[Dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text":
                t = str(item.get("text") or "").strip()
                if t:
                    blocks.append({"type": "text", "text": t})
            elif itype == "image_url":
                url = str((item.get("image_url") or {}).get("url") or "")
                if url.startswith("data:") and ";base64," in url:
                    head, b64 = url.split(";base64,", 1)
                    mime = head.removeprefix("data:") or "image/png"
                    blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
        return blocks
    return []


class AnthropicAdapter(LLMAdapter):
    """标准 Anthropic /v1/messages SSE 流式适配器。"""

    capabilities = AdapterCapabilities(
        protocol="anthropic",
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
        base = profile.base_url.strip().rstrip("/")
        url = base if base.endswith("/v1/messages") else (f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages")

        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            **profile.extra_headers,
        }

        sys_texts, turns = split_system_context(messages)
        chat_msgs: List[Dict[str, Any]] = []
        for m in turns:
            role = str(m.get("role", "user"))
            raw_content = m.get("content", "")
            blocks = _to_anthropic_blocks(raw_content)
            if not blocks:
                continue
            r = "assistant" if role == "assistant" else "user"
            if chat_msgs and chat_msgs[-1]["role"] == r:
                prev_c = chat_msgs[-1]["content"]
                prev_blocks = [{"type": "text", "text": prev_c}] if isinstance(prev_c, str) else list(prev_c)
                prev_blocks.extend(blocks)
                chat_msgs[-1]["content"] = prev_blocks
            else:
                if len(blocks) == 1 and blocks[0]["type"] == "text":
                    chat_msgs.append({"role": r, "content": blocks[0]["text"]})
                else:
                    chat_msgs.append({"role": r, "content": blocks})

        if not chat_msgs or chat_msgs[0]["role"] != "user":
            chat_msgs.insert(0, {"role": "user", "content": "（开始对话）"})

        payload: Dict[str, Any] = {
            "model": profile.model_id,
            "max_tokens": int(params.max_tokens),
            "messages": chat_msgs,
            "stream": True,
            "temperature": float(params.temperature),
        }
        if params.top_p is not None:
            payload["top_p"] = float(params.top_p)
        if params.stop:
            payload["stop_sequences"] = list(params.stop)
        if sys_texts:
            joined_sys = "\n\n".join(sys_texts)
            payload["system"] = [{"type": "text", "text": joined_sys, "cache_control": {"type": "ephemeral"}}]

        if profile.thinking_mode == "native_on":
            payload["thinking"] = {"type": "enabled", "budget_tokens": 1024}
            payload["temperature"] = 1.0  # Anthropic thinking 要求 temperature=1
            payload.pop("top_p", None)

        apply_generation_options(payload, {**profile.extra_body, **params.extra_params}, messages, {"messages", "system"})

        usage: dict[str, int] = {}
        stopped = False
        finish_reason = "stop"
        tag_mode = TagThoughtSplitter()

        try:
            async with await asyncio.to_thread(build_async_client, profile.timeout_s, profile.proxy_url) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 300:
                        raw_err = await read_error_prefix(resp)
                        yield StreamChunk(kind="error", error_message=format_http_error(resp.status_code, raw_err, api_key))
                        return

                    async for data_str in iter_sse_data_lines(resp):
                        if data_str == "[DONE]":
                            break
                        if data_str.strip().lower() in ("", "ping", "keepalive"):
                            continue
                        ev = json.loads(data_str)

                        ev_type = ev.get("type", "")
                        if ev_type in ("message_start", "message_delta"):
                            source = ev.get("message") if ev_type == "message_start" else ev
                            merge_usage_counts(usage, (source or {}).get("usage"), "input_tokens",
                                               "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
                            if ev_type == "message_delta":
                                finish_reason = (ev.get("delta") or {}).get("stop_reason") or finish_reason
                        elif ev_type == "content_block_delta":
                            delta = ev.get("delta") or {}
                            dt = delta.get("type", "")
                            if dt == "thinking_delta" and delta.get("thinking"):
                                tag_mode.saw_native_reasoning = True
                                yield StreamChunk(kind="thought_delta", text=str(delta["thinking"]))
                            elif dt == "text_delta" and delta.get("text"):
                                for skind, stxt in tag_mode.feed(str(delta["text"])):
                                    if stxt:
                                        yield StreamChunk(kind=skind, text=stxt)
                        elif ev_type == "message_stop":
                            stopped = True
                            break
                        elif ev_type == "error":
                            yield StreamChunk(kind="error", error_message=model_failure(ev.get("error")).detail)
                            return

            for tail_kind, tail_txt in tag_mode.flush():
                if tail_txt:
                    yield StreamChunk(kind=tail_kind, text=tail_txt)
            if usage:
                # input_tokens excludes both cache reads and cache writes on this protocol.
                reads = usage.get("cache_read_input_tokens", 0)
                total = usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0) + reads
                yield StreamChunk(kind="usage", prompt_tokens=total, cached_tokens=reads,
                                  completion_tokens=usage.get("output_tokens", 0))
            if stopped:
                yield StreamChunk(kind="done", finish_reason=finish_reason)
        except Exception as e:
            yield StreamChunk(kind="error", error_message=model_failure(e).detail)
