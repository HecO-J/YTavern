# -*- coding: utf-8 -*-
"""Anthropic Messages 原生流式适配器（支持 Ephemeral 缓存断点、top_p/stop_sequences 与共享标签兜底）。"""
from __future__ import annotations

from typing import Any, AsyncIterator, Dict, List

import httpx

from backend.llm.base import AdapterCapabilities, ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.contracts import StreamLifecycle
from backend.llm.endpoints import resolve_endpoint
from backend.llm.transport import (
    TagThoughtSplitter, adapter_generation, build_async_client, iter_sse_events, merge_usage_counts, open_sse_stream,
    split_system_context, stream_error,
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


def _conversation(messages: list[dict]) -> dict:
    system, turns = split_system_context(messages)
    current = max((i for i, turn in enumerate(turns) if turn.get("role") == "user"), default=0)
    # Cache keys include every preceding block. Never put the breakpoint past
    # an ephemeral note, even though split_system_context folds it into a user.
    stable = 0
    for message in messages:
        if message.get("_ephemeral_tail") or message.get("vision_blocks") or message.get("_ephemeral_vision"):
            break
        if message.get("role") != "system":
            stable += 1

    chat: list[dict] = []
    history_end = None
    for index, turn in enumerate(turns):
        blocks = _to_anthropic_blocks(turn.get("content"))
        if not blocks:
            continue
        role = "assistant" if turn.get("role") == "assistant" else "user"
        if (role == "assistant" and index < min(current, stable)
                and turn.get("reply_status") in (None, "", "complete", "completed")
                and all(block["type"] == "text" for block in blocks)):
            history_end = blocks[-1]
        if chat and chat[-1]["role"] == role:
            chat[-1]["content"].extend(blocks)
        else:
            chat.append({"role": role, "content": blocks})
    if history_end is not None:
        history_end["cache_control"] = {"type": "ephemeral"}
    for turn in chat:
        blocks = turn["content"]
        if len(blocks) == 1 and blocks[0]["type"] == "text" and "cache_control" not in blocks[0]:
            turn["content"] = blocks[0]["text"]
    if not chat or chat[0]["role"] != "user":
        chat.insert(0, {"role": "user", "content": "（开始对话）"})
    result = {"messages": chat}
    if system:
        result["system"] = [{"type": "text", "text": "\n\n".join(system), "cache_control": {"type": "ephemeral"}}]
    return result


def _usage(totals: dict[str, int], final_output_confirmed: bool) -> StreamChunk:
    # Anthropic excludes both cache reads and writes from input_tokens.
    reads = totals.get("cache_read_input_tokens", 0)
    writes = totals.get("cache_creation_input_tokens", 0)
    return StreamChunk(
        kind="usage", prompt_tokens=totals.get("input_tokens", 0) + reads + writes,
        cached_tokens=reads, cache_write_tokens=writes, completion_tokens=totals.get("output_tokens", 0),
        usage_incomplete="input_tokens" not in totals or not final_output_confirmed,
    )


class AnthropicAdapter(LLMAdapter):
    capabilities = AdapterCapabilities(protocol="anthropic")

    async def _stream_chat(
        self, profile: ConnectionProfile, api_key: str, messages: List[Dict[str, Any]], params: GenerationParams,
    ) -> AsyncIterator[StreamChunk | StreamLifecycle]:
        resolved = adapter_generation(profile, params, self.capabilities.protocol)
        url = resolve_endpoint("anthropic", profile.base_url, "chat", vendor=profile.vendor, model_id=profile.model_id)
        headers = {
            "Content-Type": "application/json", "Accept": "text/event-stream",
            "x-api-key": api_key, "anthropic-version": "2023-06-01", **resolved.extra_headers,
        }
        if resolved.long_context_beta:
            betas = []
            for name in list(headers):
                if name.lower() == "anthropic-beta":
                    betas.extend(s.strip() for s in headers.pop(name).split(",") if s.strip())
            headers["anthropic-beta"] = ",".join(dict.fromkeys([*betas, resolved.long_context_beta]))

        payload = {
            **resolved.extra_body, **resolved.vendor_body, **_conversation(messages),
            "model": resolved.model_id, "max_tokens": resolved.max_output_tokens, "stream": True,
        }
        # Reserve two of the four explicit breakpoints for system and history.
        # Automatic caching at the request level would also cover the live user.
        payload.pop("cache_control", None)
        if isinstance(payload.get("tools"), list):
            remaining = 2
            tools = []
            for tool in payload["tools"]:
                if isinstance(tool, dict) and "cache_control" in tool:
                    if remaining:
                        remaining -= 1
                    else:
                        tool = {k: v for k, v in tool.items() if k != "cache_control"}
                tools.append(tool)
            payload["tools"] = tools
        payload.pop("top_p", None)
        payload.pop("temperature", None)
        if resolved.thinking_enabled:
            payload["temperature"] = 1.0
        elif resolved.temperature is not None:
            payload["temperature"] = resolved.temperature
        elif resolved.top_p is not None:
            payload["top_p"] = resolved.top_p
        if resolved.stop:
            payload["stop_sequences"] = list(resolved.stop)

        totals: dict[str, int] = {}
        final_output_confirmed = False
        finish = ""
        tags = TagThoughtSplitter()
        try:
            async with open_sse_stream(build_async_client, profile, url, headers, payload) as resp:
                yield StreamLifecycle("headers_received", status_code=resp.status_code)
                async for event, obj in iter_sse_events(resp):
                    if event == "ping":
                        yield StreamLifecycle("heartbeat")
                    elif event == "error" or obj.get("error") is not None:
                        yield stream_error(obj.get("error") or obj)
                        return
                    elif event in ("message_start", "message_delta", "message_stop"):
                        source = obj.get("message") if event == "message_start" else obj
                        usage = (source or {}).get("usage")
                        supplied = merge_usage_counts(totals, usage, "input_tokens", "cache_creation_input_tokens",
                                                      "cache_read_input_tokens", "output_tokens")
                        if "output_tokens" in supplied:
                            final_output_confirmed = event != "message_start"
                        if event == "message_stop":
                            if (not finish or usage) and totals:
                                yield _usage(totals, final_output_confirmed)
                            finish = finish or "stop"
                            break
                        reason = (obj.get("delta") or {}).get("stop_reason")
                        if reason and reason not in ("end_turn", "stop_sequence", "max_tokens", "stop",
                                                     "model_context_window_exceeded"):
                            yield stream_error(reason, finish_reason=reason)
                            return
                        if reason and not finish:
                            finish = reason
                            for kind, text in tags.flush():
                                yield StreamChunk(kind=kind, text=text)
                            if totals:
                                yield _usage(totals, final_output_confirmed)
                            yield StreamLifecycle("tail_grace", pending_finish_reason=finish)
                        elif finish and usage:
                            yield _usage(totals, final_output_confirmed)
                    elif event == "content_block_delta" and not finish:
                        delta = obj.get("delta") or {}
                        if delta.get("type") == "thinking_delta" and delta.get("thinking"):
                            final_output_confirmed = False
                            yield StreamChunk(kind="thought_delta", text=str(delta["thinking"]))
                        elif delta.get("type") == "text_delta" and delta.get("text"):
                            final_output_confirmed = False
                            for kind, text in tags.feed(str(delta["text"])):
                                yield StreamChunk(kind=kind, text=text)
                    elif event == "[DONE]":
                        break
            for kind, text in tags.flush():
                yield StreamChunk(kind=kind, text=text)
            if finish:
                yield StreamChunk(kind="done", finish_reason=finish,
                                  usage_incomplete=_usage(totals, final_output_confirmed).usage_incomplete)
        except (httpx.ReadTimeout, TimeoutError) as exc:
            if not finish:
                yield stream_error(exc)
        except Exception as exc:
            yield stream_error(exc)
