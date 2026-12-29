# -*- coding: utf-8 -*-
"""Google Gemini 原生 REST SSE 适配器（x-goog-api-key 请求头传密、systemInstruction 与思维链分流）。"""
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


def _to_gemini_parts(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, str):
        s = content.strip()
        return [{"text": s}] if s else []
    if isinstance(content, list):
        parts: List[Dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text":
                t = str(item.get("text") or "").strip()
                if t:
                    parts.append({"text": t})
            elif itype == "image_url":
                url = str((item.get("image_url") or {}).get("url") or "")
                if url.startswith("data:") and ";base64," in url:
                    head, b64 = url.split(";base64,", 1)
                    mime = head.removeprefix("data:") or "image/png"
                    parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        return parts
    return []


def _usage(totals: dict[str, int], final_output_confirmed: bool) -> StreamChunk:
    # The prompt includes cached content. Thought tokens are separate from candidates.
    prompt = totals.get("promptTokenCount", 0)
    input_tokens = prompt + totals.get("toolUsePromptTokenCount", 0)
    thoughts = totals.get("thoughtsTokenCount", 0)
    output_tokens = totals.get("candidatesTokenCount", 0) + thoughts
    cached = totals.get("cachedContentTokenCount", 0)
    if "promptTokenCount" in totals:
        cached = min(prompt, cached)
        output_tokens = max(output_tokens, totals.get("totalTokenCount", 0) - input_tokens)
    return StreamChunk(
        kind="usage", prompt_tokens=input_tokens, cached_tokens=cached,
        completion_tokens=output_tokens, reasoning_tokens=thoughts,
        usage_incomplete="promptTokenCount" not in totals or not final_output_confirmed,
    )


class GeminiAdapter(LLMAdapter):
    capabilities = AdapterCapabilities(protocol="gemini")

    async def _stream_chat(
        self, profile: ConnectionProfile, api_key: str, messages: List[Dict[str, Any]], params: GenerationParams,
    ) -> AsyncIterator[StreamChunk | StreamLifecycle]:
        resolved = adapter_generation(profile, params, self.capabilities.protocol)
        url = resolve_endpoint("gemini", profile.base_url, "chat", vendor=profile.vendor, model_id=resolved.model_id)
        headers = {
            "Content-Type": "application/json", "Accept": "text/event-stream",
            "x-goog-api-key": api_key, **resolved.extra_headers,
        }
        sys_parts, turns = split_system_context(messages)
        contents: List[Dict[str, Any]] = []
        for turn in turns:
            parts = _to_gemini_parts(turn.get("content"))
            if not parts:
                continue
            role = "model" if turn.get("role") == "assistant" else "user"
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})

        payload = {
            **resolved.extra_body,
            "contents": contents or [{"role": "user", "parts": [{"text": "你好"}]}],
            "generationConfig": resolved.vendor_body["generationConfig"],
        }
        if sys_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}

        tags = TagThoughtSplitter()
        finish = ""
        totals: dict[str, int] = {}
        usage = None
        final_output_confirmed = False
        try:
            async with open_sse_stream(build_async_client, profile, url, headers, payload) as resp:
                yield StreamLifecycle("headers_received", status_code=resp.status_code)
                async for event, obj in iter_sse_events(resp):
                    if event == "[DONE]":
                        break
                    if event == "ping":
                        yield StreamLifecycle("heartbeat")
                        continue
                    if event == "error" or obj.get("error") is not None:
                        yield stream_error(obj.get("error") or obj)
                        return
                    blocked = (obj.get("promptFeedback") or {}).get("blockReason")
                    if blocked:
                        yield stream_error("blocked", finish_reason=blocked)
                        return
                    candidate = (obj.get("candidates") or [{}])[0]
                    reason = candidate.get("finishReason")
                    if reason and reason not in ("STOP", "MAX_TOKENS"):
                        yield stream_error(reason, finish_reason=reason)
                        return
                    parts = () if finish else (candidate.get("content") or {}).get("parts") or ()
                    has_output = False
                    for part in parts:
                        if "functionCall" in part:
                            yield stream_error("function_call", finish_reason="function_call")
                            return
                        text = part.get("text")
                        if not isinstance(text, str) or not text:
                            continue
                        has_output = True
                        final_output_confirmed = False
                        if part.get("thought") is True:
                            yield StreamChunk(kind="thought_delta", text=text)
                        else:
                            for kind, piece in tags.feed(text):
                                yield StreamChunk(kind=kind, text=piece)
                    metadata = obj.get("usageMetadata")
                    if metadata:
                        supplied = merge_usage_counts(totals, metadata, "promptTokenCount", "cachedContentTokenCount",
                                                      "toolUsePromptTokenCount", "candidatesTokenCount",
                                                      "thoughtsTokenCount", "totalTokenCount")
                        if "candidatesTokenCount" in supplied:
                            final_output_confirmed = bool(reason or not has_output)
                    # Publish invalidation before tail grace, which can end without a done chunk.
                    if metadata or (has_output and usage is not None and not usage.usage_incomplete):
                        usage = _usage(totals, final_output_confirmed)
                        yield usage
                    if reason and not finish:
                        finish = reason.lower()
                        for kind, text in tags.flush():
                            yield StreamChunk(kind=kind, text=text)
                        yield StreamLifecycle("tail_grace", pending_finish_reason=finish)
            if finish:
                yield StreamChunk(kind="done", finish_reason=finish,
                                  usage_incomplete=usage is None or usage.usage_incomplete)
        except (httpx.ReadTimeout, TimeoutError) as exc:
            if not finish:
                yield stream_error(exc)
        except Exception as exc:
            yield stream_error(exc)
