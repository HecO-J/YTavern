# -*- coding: utf-8 -*-
"""Google Gemini 原生 REST SSE 适配器（x-goog-api-key 请求头传密、systemInstruction 与思维链分流）。"""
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


class GeminiAdapter(LLMAdapter):
    """标准 Google Gemini generateContent?alt=sse 适配器。"""

    capabilities = AdapterCapabilities(
        protocol="gemini",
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
        model_id = profile.model_id.removeprefix("models/")
        # 密钥一律走 x-goog-api-key 请求头，绝不拼接在 URL 中
        url = f"{base}/models/{model_id}:streamGenerateContent?alt=sse"
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            **profile.extra_headers,
        }

        sys_parts, turns = split_system_context(messages)
        contents: List[Dict[str, Any]] = []
        for m in turns:
            role = str(m.get("role", "user"))
            raw_content = m.get("content", "")
            parts = _to_gemini_parts(raw_content)
            if not parts:
                continue
            g_role = "model" if role == "assistant" else "user"
            if contents and contents[-1]["role"] == g_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": g_role, "parts": parts})

        gen_cfg: Dict[str, Any] = {
            "temperature": float(params.temperature),
            "topP": float(params.top_p),
            "maxOutputTokens": int(params.max_tokens),
        }
        if params.stop:
            gen_cfg["stopSequences"] = list(params.stop)
        if profile.thinking_mode == "native_on":
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 1024}
        elif profile.thinking_mode == "native_off":
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

        payload: Dict[str, Any] = {
            "contents": contents or [{"role": "user", "parts": [{"text": "你好"}]}],
            "generationConfig": gen_cfg,
        }
        if sys_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}

        # Partial overrides must not drop the output budget used when fitting the input.
        for options in (profile.extra_body, params.extra_params):
            overrides = options.get("generationConfig")
            if isinstance(overrides, dict):
                gen_cfg.update((key, value) for key, value in overrides.items() if value is not None)
            apply_generation_options(payload, options, messages, {"contents", "systemInstruction", "generationConfig"})

        tag_mode = TagThoughtSplitter()
        finish_reason = ""
        usage: dict[str, int] = {}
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
                        obj = json.loads(data_str)

                        error = obj.get("error")
                        blocked = (obj.get("promptFeedback") or {}).get("blockReason")
                        if error is not None or blocked:
                            yield StreamChunk(kind="error", error_message=model_failure(error or "blocked").detail)
                            return
                        if obj.get("usageMetadata"):
                            merge_usage_counts(usage, obj["usageMetadata"], "promptTokenCount", "cachedContentTokenCount",
                                               "toolUsePromptTokenCount", "candidatesTokenCount", "thoughtsTokenCount",
                                               "totalTokenCount")
                            # The prompt already includes cached content. Thinking is separate from candidates.
                            prompt = usage.get("promptTokenCount", 0)
                            input_tokens = prompt + usage.get("toolUsePromptTokenCount", 0)
                            output_tokens = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
                            if prompt:
                                output_tokens = max(output_tokens, usage.get("totalTokenCount", 0) - input_tokens)
                            yield StreamChunk(
                                kind="usage",
                                prompt_tokens=input_tokens,
                                cached_tokens=min(prompt, usage.get("cachedContentTokenCount", 0)),
                                completion_tokens=output_tokens,
                            )

                        cands = obj.get("candidates") or []
                        if not cands:
                            continue
                        reason = cands[0].get("finishReason")
                        if reason:
                            if reason not in ("STOP", "MAX_TOKENS"):
                                yield StreamChunk(kind="error", error_message=model_failure(reason).detail)
                                return
                            finish_reason = reason.lower()
                        parts = ((cands[0].get("content") or {}).get("parts")) or []
                        for part in parts:
                            txt = part.get("text")
                            if not isinstance(txt, str) or not txt:
                                continue
                            if part.get("thought") is True:
                                tag_mode.saw_native_reasoning = True
                                yield StreamChunk(kind="thought_delta", text=txt)
                            else:
                                for skind, stxt in tag_mode.feed(txt):
                                    if stxt:
                                        yield StreamChunk(kind=skind, text=stxt)

            for tail_kind, tail_txt in tag_mode.flush():
                if tail_txt:
                    yield StreamChunk(kind=tail_kind, text=tail_txt)
            if finish_reason:
                yield StreamChunk(kind="done", finish_reason=finish_reason)
        except Exception as e:
            yield StreamChunk(kind="error", error_message=model_failure(e).detail)
