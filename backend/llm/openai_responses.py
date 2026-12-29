"""Stateless OpenAI Responses requests and their typed SSE events."""
from __future__ import annotations

from typing import AsyncIterator

from backend.llm.base import AdapterCapabilities, ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.contracts import StreamLifecycle
from backend.llm.endpoints import resolve_endpoint
from backend.llm.generation import RESPONSES_STATE_FIELDS
from backend.llm.transport import (
    TagThoughtSplitter, adapter_generation, build_async_client, iter_sse_events, merge_usage_counts,
    open_sse_stream, stream_error,
)

_NON_EXTRA_FIELDS = {
    "instructions", "reasoning", "messages", "stream_options", "max_tokens", "max_completion_tokens",
    "reasoning_effort", "extra_body", *RESPONSES_STATE_FIELDS,
}


def _input(messages: list[dict]) -> tuple[str, list[dict]]:
    instructions, items = [], []
    prefix = True
    for message in messages:
        role = message.get("role", "user")
        content = message.get("content", "")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        parts = []
        for part in content or ():
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("text", "input_text") and part.get("text"):
                parts.append({"type": "input_text", "text": part["text"]})
            elif part.get("type") in ("image_url", "input_image"):
                url = part.get("image_url")
                if isinstance(url, dict):
                    url = url.get("url")
                if isinstance(url, str) and url:
                    parts.append({"type": "input_image", "image_url": url})
        prefix = (prefix and role == "system" and not message.get("_ephemeral_tail")
                  and all(p["type"] == "input_text" for p in parts))
        if prefix:
            instructions.extend(p["text"] for p in parts)
        elif parts:
            # A late system note keeps its position and role, even next to an image.
            items.append({"role": role, "content": parts})
    return "\n\n".join(instructions), items


def _usage(raw: dict) -> StreamChunk:
    totals: dict[str, int] = {}
    merge_usage_counts(totals, raw, "input_tokens", "output_tokens")
    merge_usage_counts(totals, raw.get("input_tokens_details"), "cached_tokens")
    merge_usage_counts(totals, raw.get("output_tokens_details"), "reasoning_tokens")
    prompt = totals.get("input_tokens", 0)
    return StreamChunk(
        kind="usage", prompt_tokens=prompt, cached_tokens=min(prompt, totals.get("cached_tokens", 0)),
        completion_tokens=totals.get("output_tokens", 0), reasoning_tokens=totals.get("reasoning_tokens", 0),
        usage_incomplete="input_tokens" not in totals or "output_tokens" not in totals,
    )


def _refused(item: dict) -> bool:
    return item.get("type") == "refusal" or any(
        isinstance(part, dict) and part.get("type") == "refusal" for part in item.get("content") or ()
    )


class OpenAIResponsesAdapter(LLMAdapter):
    capabilities = AdapterCapabilities(protocol="openai_responses")

    async def _stream_chat(
        self, profile: ConnectionProfile, api_key: str, messages: list[dict], params: GenerationParams,
    ) -> AsyncIterator[StreamChunk | StreamLifecycle]:
        resolved = adapter_generation(profile, params, self.capabilities.protocol)
        url = resolve_endpoint("openai_responses", profile.base_url, "responses",
                               vendor=profile.vendor, model_id=profile.model_id)
        headers = {
            "Content-Type": "application/json", "Accept": "text/event-stream",
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
            **resolved.extra_headers,
        }
        instructions, items = _input(messages)
        payload = {
            **{k: v for k, v in resolved.extra_body.items() if k not in _NON_EXTRA_FIELDS},
            "model": resolved.model_id, "input": items,
            "max_output_tokens": resolved.max_output_tokens, "stream": True, "store": False,
        }
        if instructions:
            payload["instructions"] = instructions
        for key in ("temperature", "top_p"):
            value = getattr(resolved, key)
            if value is not None:
                payload[key] = value
        if resolved.reasoning_effort == "none":
            payload["reasoning"] = {"effort": "none"}
        elif resolved.thinking_enabled and resolved.reasoning_effort:
            payload["reasoning"] = {"effort": resolved.reasoning_effort, "summary": "auto"}

        tags = TagThoughtSplitter()
        has_tool_call = False
        visible = False
        try:
            async with open_sse_stream(build_async_client, profile, url, headers, payload) as resp:
                yield StreamLifecycle("headers_received", status_code=resp.status_code)
                async for event, obj in iter_sse_events(resp):
                    if event in ("ping", "response.created", "response.in_progress", "response.queued"):
                        yield StreamLifecycle("heartbeat")
                    elif event == "[DONE]":
                        break  # Responses requires a terminal response event.
                    elif event in ("response.failed", "error") or obj.get("error") is not None:
                        yield stream_error((obj.get("response") or {}).get("error") or obj.get("error") or obj)
                        return
                    elif event in ("response.refusal.delta", "response.refusal.done", "response.refusal"):
                        yield stream_error("refusal", finish_reason="refusal")
                        return
                    elif event == "response.output_text.delta":
                        for kind, text in tags.feed(obj.get("delta") or ""):
                            visible |= kind == "content_delta" and bool(text.strip())
                            yield StreamChunk(kind=kind, text=text)
                    elif event == "response.reasoning_summary_text.delta" and obj.get("delta"):
                        yield StreamChunk(kind="thought_delta", text=obj["delta"])
                    elif event in ("response.output_item.added", "response.output_item.done",
                                   "response.content_part.added", "response.content_part.done"):
                        item = obj.get("item") or obj.get("part") or {}
                        if _refused(item):
                            yield stream_error("refusal", finish_reason="refusal")
                            return
                        has_tool_call |= item.get("type", "").endswith("_call")
                    elif event in ("response.completed", "response.incomplete"):
                        response = obj.get("response") or {}
                        output = response.get("output") or ()
                        if any(_refused(item) for item in output):
                            yield stream_error("refusal", finish_reason="refusal")
                            return
                        if event == "response.incomplete":
                            reason = (response.get("incomplete_details") or {}).get("reason")
                            if reason != "max_output_tokens":
                                yield stream_error(reason or "interrupted", finish_reason=reason)
                                return
                        for kind, text in tags.flush():
                            visible |= kind == "content_delta" and bool(text.strip())
                            yield StreamChunk(kind=kind, text=text)
                        if not visible and (has_tool_call or any(i.get("type", "").endswith("_call") for i in output)):
                            yield stream_error("tool_calls", finish_reason="tool_calls")
                            return
                        usage = _usage(response["usage"]) if isinstance(response.get("usage"), dict) else None
                        if usage is not None:
                            yield usage
                        yield StreamChunk(kind="done", finish_reason="length" if event == "response.incomplete" else "stop",
                                          usage_incomplete=usage is None or usage.usage_incomplete)
                        return
            yield stream_error("interrupted")
        except Exception as exc:
            yield stream_error(exc)
