# -*- coding: utf-8 -*-
"""LLM 公共 HTTPX 传输客户端、SSE 帧解析、共享思考标签拆分器与密钥脱敏。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from io import StringIO
import json
from pathlib import Path
import re
import ssl
import threading
from typing import AsyncIterator, Callable, List, Optional, Tuple

import certifi
import httpx

from backend.llm.base import ConnectionProfile, GenerationParams, StreamChunk
from backend.llm.contracts import ResolvedGeneration
from backend.llm.failures import model_failure, safe_finish_reason
from backend.llm.generation import resolve_generation

_MAX_EVENT_CHARS = 2 * 1024 * 1024
_PING = ("ping", "keepalive", "keep-alive", "heartbeat")
_LINE_END = re.compile(r"(\r\n|\r|\n)")
_TLS_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _verified_context(cafile: str, modified_ns: int, size: int) -> ssl.SSLContext:
    # Same trust root as httpx with trust_env=False. Cache only certificate
    # verification, never cookies, headers, proxies or loop-bound connections.
    return ssl.create_default_context(cafile=cafile)


def verified_model_tls() -> ssl.SSLContext:
    with _TLS_LOCK:
        cafile = certifi.where()
        stat = Path(cafile).stat()
        return _verified_context(cafile, stat.st_mtime_ns, stat.st_size)


def apply_generation_options(payload, options, messages, conversation_fields, *, unpack_extra_body=False):
    """Provider options never replace the filtered conversation, even without a tail."""
    reserved = conversation_fields
    for key, value in options.items():
        if key == "extra_body":
            if unpack_extra_body and isinstance(value, dict):
                payload.update((k, v) for k, v in value.items() if k not in reserved)
        elif key not in reserved:
            payload[key] = value


def merge_usage_counts(totals: dict[str, int], frame, *fields: str) -> set[str]:
    """Merge cumulative usage and identify valid counters supplied by this frame."""
    supplied = set()
    if not isinstance(frame, dict):
        return supplied
    for field in fields:
        value = frame.get(field)
        if isinstance(value, str) and value.isdecimal() and len(value) <= 18:
            value = int(value)
        if type(value) is int and 0 <= value < 10**18:
            totals[field] = max(totals.get(field, 0), value)
            supplied.add(field)
    return supplied


def split_system_context(messages: list[dict]) -> tuple[list[str], list[dict]]:
    """Separate the native system header and attach later notes to their user turn."""
    prefix, turns, pending = [], [], []
    in_prefix = True
    last_user = None

    def attach(turn, *, prepend):
        note = "\n\n".join(pending)
        content = turn.get("content", "")
        if isinstance(content, list):
            block = {"type": "text", "text": note}
            turn["content"] = [block, *content] if prepend else [*content, block]
        else:
            parts = (note, content) if prepend else (content, note)
            turn["content"] = "\n\n".join(p for p in parts if p)
        pending.clear()

    for message in messages:
        role = message.get("role", "user")
        if role == "system":
            content = message.get("content", "")
            text = content if isinstance(content, str) else "\n".join(
                str(p.get("text", "")) for p in (content or []) if isinstance(p, dict) and p.get("type") == "text")
            in_prefix = in_prefix and not message.get("_ephemeral_tail")
            if text.strip():
                if in_prefix:
                    prefix.append(text.strip())
                else:
                    pending.append(f"<context_note>\n{text.strip()}\n</context_note>")
            continue
        in_prefix = False
        turn = dict(message)
        turns.append(turn)
        if role == "user":
            last_user = turn
            if pending:
                attach(turn, prepend=True)
    if pending:
        if last_user is None:
            last_user = {"role": "user", "content": ""}
            turns.append(last_user)
        attach(last_user, prepend=False)
    return prefix, turns


def build_async_client(
    timeout_s: float = 90.0,
    proxy_url: Optional[str] = None,
) -> httpx.AsyncClient:
    """构建绕过宿主环境变量代理劫持的安全 AsyncClient。"""
    kwargs = {
        "timeout": httpx.Timeout(connect=15.0, read=timeout_s, write=20.0, pool=10.0),
        "trust_env": False,
        "verify": verified_model_tls(),
    }
    if proxy_url:
        kwargs["proxy"] = proxy_url
    return httpx.AsyncClient(**kwargs)


def adapter_generation(profile: ConnectionProfile, params: GenerationParams, protocol: str) -> ResolvedGeneration:
    if params.resolved is not None:
        return params.resolved
    # Older callers instantiate a native adapter with a default ConnectionProfile.
    if profile.provider_type != protocol:
        profile = replace(profile, provider_type=protocol)
    return resolve_generation(profile, params)


def stream_error(error: object, *, finish_reason: str = "") -> StreamChunk:
    failure = model_failure(error)
    return StreamChunk(kind="error", error_code=failure.code, error_message=failure.detail,
                       finish_reason=safe_finish_reason(finish_reason))


@asynccontextmanager
async def open_sse_stream(
    build_client: Callable, profile: ConnectionProfile, url: str, headers: dict, payload: dict, *,
    retry_stream_options: bool = False,
) -> AsyncIterator[httpx.Response]:
    """Keep response ownership with the adapter, including on early cancellation."""
    async with await asyncio.to_thread(build_client, profile.timeout_s, profile.proxy_url) as client:
        while True:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                if 200 <= resp.status_code < 300:
                    yield resp
                    return
                raw = await read_error_prefix(resp)
                if (retry_stream_options and resp.status_code == 400 and "stream_options" in payload
                        and b"stream_options" in raw[:500].lower()):
                    payload.pop("stream_options")
                    continue
                raise RuntimeError(format_http_error(resp.status_code, raw, ""))


@dataclass
class SSEReadBudget:
    """A caller can bound the remaining stream after a local stop, even mid-chunk."""
    bytes_left: int | None = None
    events_left: int | None = None


async def _sse_records(
    resp: httpx.Response, budget: SSEReadBudget | None = None,
) -> AsyncIterator[tuple[str, str | None]]:
    """None denotes a comment or a named event without a data field."""
    async def lines() -> AsyncIterator[str]:
        pending = StringIO()
        after_cr = False
        first = True
        async for chunk in resp.aiter_text():
            if not chunk:
                continue
            if first:
                chunk = chunk.removeprefix("\ufeff")
                first = False
            if after_cr and chunk.startswith("\n"):
                if budget is not None and budget.bytes_left is not None:
                    budget.bytes_left -= 1
                chunk = chunk[1:]
            after_cr = chunk.endswith("\r")
            # Keep separators so a CRLF consumes two bytes of the drain budget.
            parts = _LINE_END.split(chunk)
            last = len(parts) - 1
            for index in range(0, len(parts), 2):
                part = parts[index]
                if budget is not None and budget.bytes_left is not None:
                    budget.bytes_left -= len(part.encode("utf-8"))
                    if index < last:
                        budget.bytes_left -= len(parts[index + 1])
                    if budget.bytes_left < 0:
                        return
                if pending.tell() + len(part) > _MAX_EVENT_CHARS:
                    raise ValueError("模型单行响应过大。")
                pending.write(part)
                if index < last:
                    yield pending.getvalue()
                    pending.seek(0)
                    pending.truncate(0)
                if budget is not None and budget.bytes_left == 0:
                    return
        if pending.tell():
            yield pending.getvalue()

    data = []
    size = 0
    event = ""
    async for line in lines():
        if line == "":
            if data:
                yield event, "\n".join(data)
                data.clear()
                size = 0
            elif event == "error":
                yield "error", None
            elif event.lower() in _PING:
                yield "ping", None
            event = ""
        elif line.startswith(":"):
            yield "ping", None
        elif line == "event" or line.startswith("event:"):
            event = line[6:].removeprefix(" ")
            if event.strip().lower() == "error":
                event = "error"
        elif line == "data" or line.startswith("data:"):
            size += len(line) + 1
            if size > _MAX_EVENT_CHARS:
                raise ValueError("模型单条响应过大。")
            data.append(line[5:].removeprefix(" "))
    if event == "error":
        # Even a drain cut short by its byte limit has already seen the error marker.
        yield "error", "\n".join(data) if data else None
    elif data and (budget is None or budget.bytes_left is None or budget.bytes_left > 0):
        yield event, "\n".join(data)


async def iter_sse_data_lines(resp: httpx.Response) -> AsyncIterator[str]:
    """Preserve the original data-only interface, including empty/multiline data."""
    async for _, data in _sse_records(resp):
        if data is not None:
            yield data


async def iter_sse_events(
    resp: httpx.Response, *, on_heartbeat: Callable[[], None] | None = None, budget: SSEReadBudget | None = None,
) -> AsyncIterator[tuple[str, dict]]:
    """Decode model SSE, retaining a named event even when its JSON omits 'type'."""
    async for event, data in _sse_records(resp, budget):
        value = (data or "").strip()
        if event == "error":
            # The event name is authoritative even for empty, non-JSON or sentinel data.
            try:
                obj = json.loads(value)
            except ValueError:
                obj = value
            if not isinstance(obj, dict):
                obj = {"code": obj} if re.fullmatch(r"[45][0-9]{2}", str(obj)) else {"error": obj}
        elif event.lower() in _PING or not value or (value[0] not in "{[" and value.lower() in _PING):
            event, obj = "ping", {}
        elif value == "[DONE]":
            event, obj = value, {}
        else:
            obj = json.loads(value)
            if not isinstance(obj, dict):
                raise ValueError("format")
            if event in ("", "message"):
                event = obj.get("type") or event
            if not isinstance(event, str):
                raise ValueError("format")
        if event.lower() in _PING:
            if on_heartbeat is not None:
                on_heartbeat()
            event = "ping"
        if budget is not None and budget.events_left is not None:
            budget.events_left -= 1
        yield event, obj
        if budget is not None and budget.events_left == 0:
            return


async def read_error_prefix(response: httpx.Response) -> bytes:
    """Enough for provider compatibility hints, without buffering an error page."""
    if response.status_code not in (400, 422, 429):
        return b""
    prefix = bytearray()
    async for chunk in response.aiter_bytes():
        prefix.extend(chunk[:4096 - len(prefix)])
        if len(prefix) >= 4096:
            break
    return bytes(prefix)


def format_http_error(status_code: int, raw_body: bytes, api_key: str) -> str:
    return model_failure(raw_body[:4096].decode("utf-8", errors="replace"), status_code).detail


class TagThoughtSplitter:
    """三端共享流式思考标签剥离器：即使模型跨块或靠后吐出 <thought>/<think>，也能精准分流绝不泄露给语音。"""

    _TAG = re.compile(r"<(/?)(?:thought|think)>", re.IGNORECASE | re.ASCII)
    _PREFIXES = frozenset(tag[:i] for tag in ("<thought>", "<think>", "</thought>", "</think>")
                          for i in range(1, len(tag)))

    def __init__(self) -> None:
        self.saw_native_reasoning = False
        self._buf = ""
        self._depth = 0
        self._after_close = False

    def feed(self, text: str) -> List[Tuple[str, str]]:
        text = self._buf + text
        self._buf = ""
        # Only a proper prefix can cross a chunk boundary. Match on the original
        # string so Unicode case conversion never moves the slice offsets.
        start = text.rfind("<", -len("</thought>"))
        if start >= 0 and text[start:].lower() in self._PREFIXES:
            self._buf, text = text[start:], text[:start]
        out = []

        def emit(part):
            if self._after_close:
                part = part.lstrip("\r\n")
            if part:
                self._after_close = False
                out.append(("thought_delta" if self._depth else "content_delta", part))

        cursor = 0
        for tag in self._TAG.finditer(text):
            emit(text[cursor:tag.start()])
            if not tag[1]:
                self._depth += 1
                self._after_close = False
            elif self._depth:
                self._depth -= 1
                self._after_close = self._depth == 0
            cursor = tag.end()
        emit(text[cursor:])
        return out

    def flush(self) -> List[Tuple[str, str]]:
        remaining, self._buf = self._buf, ""
        return [("thought_delta" if self._depth else "content_delta", remaining)] if remaining else []
