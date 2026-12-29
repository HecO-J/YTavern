"""Translate upstream failures to a small, non-reflective set of diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3

import httpx

from backend.core.local_data import LocalDataError
from backend.core.model_selection import ModelSelectionError
from backend.prompt.regex_pipeline import RuleLimitError
from backend.prompt.context_budget import ContextBudgetError


@dataclass(frozen=True)
class ModelFailure:
    code: str
    notice: str
    status: int = 0

    @property
    def detail(self) -> str:
        return f"HTTP {self.status}: {self.notice}" if self.status else self.notice


_MESSAGES = {
    "selection": ModelSelectionError.notice,
    "key_missing": "尚未填写当前模型的密钥，请在模型设置中保存。",
    "credential": "模型服务拒绝了访问，请检查密钥和模型权限。",
    "billing": "模型服务余额或额度不足，请检查账户或换个模型。",
    "model": "找不到模型或接口，请检查服务地址和模型名称。",
    "limit": "模型服务正忙，请稍后重试。",
    "timeout": "等待模型回复超时，请稍后重试。",
    "reasoning_timeout": "模型持续思考，等待正文超时。请降低思考强度或换个模型。",
    "reasoning_limit": "模型思考内容过长，已停止生成。请降低思考强度后重试。",
    "connection": "连不上模型服务，请检查网络和服务地址。",
    "interrupted": "回复中途断开，请重试。",
    "empty": "模型没有返回正文，请重试或换个模型。",
    "format": "无法读懂模型返回的内容，请检查接口类型。",
    "catalog_size": "模型列表过大，请手动添加需要的模型。",
    "blocked": "模型服务未能回答这条消息，试试换个说法。",
    "unsupported_tool": "模型请求调用当前对话不支持的工具，请换个模型或调整设置。",
    "context": "发给模型的内容过长，请缩短消息或减少附件。",
    "request": "模型拒收了这次请求，请检查模型和接口设置。",
    "storage_busy": "对话库正在忙，请稍后重试。",
    "memory_updated": "记忆已更新，请重新发送。",
    "storage": "对话未能保存，请检查磁盘空间和写入权限。",
    "vision": "本轮视觉请求失败，请检查模型配置后重试。",
    "preset_rule": str(RuleLimitError("preset_rule")),
    "world_rule": str(RuleLimitError("world_rule")),
    "unknown": "回复中断，请重试。",
}


def reply_failure_notice(code: str) -> str:
    """Map only known, stored failure categories to user-visible text."""
    return _MESSAGES.get(code, _MESSAGES["unknown"])


_HTTP_CODES = {400: "request", 401: "credential", 402: "billing", 403: "credential", 404: "model",
               408: "timeout", 413: "context", 422: "request", 429: "limit", 504: "timeout", 529: "limit"}

_STOP_NOTICES = {
    "insufficient_system_resource": ("limit", "服务器算力资源不足，请稍后重试或切换模型。"),
    "aborted": ("interrupted", "模型生成被上游中断，请重试。"),
}
_STOP_FAILURES = {
    **_STOP_NOTICES,
    "error": ("interrupted", _MESSAGES["interrupted"]),
    **{name: ("blocked", _MESSAGES["blocked"]) for name in (
        "content_filter", "refusal", "safety", "recitation", "prohibited_content", "blocklist", "spii",
        "image_safety", "image_prohibited_content", "image_recitation",
    )},
    **{name: ("unsupported_tool", _MESSAGES["unsupported_tool"]) for name in (
        "tool_calls", "function_call", "tool_use", "malformed_function_call", "unexpected_tool_call",
    )},
}


def safe_finish_reason(reason: object) -> str:
    """Only protocol constants may cross the event/log boundary."""
    name = reason.lower() if isinstance(reason, str) else ""
    if name in _STOP_FAILURES or name in (
        "stop", "length", "max_tokens", "max_output_tokens", "soft_limit", "end_turn", "stop_sequence",
        "pause_turn", "completed", "model_context_window_exceeded",
    ):
        return name
    return ""


def model_failure(error: object, status: int = 0) -> ModelFailure:
    """Never reflect the provider's error text. It can include prompts, images and headers."""
    if isinstance(error, LocalDataError):
        return ModelFailure("storage", str(error))
    if isinstance(error, ContextBudgetError):
        return ModelFailure("context", str(error))
    if isinstance(error, RuleLimitError):
        return ModelFailure(error.code, str(error))
    # A streaming provider can report an HTTP-style code in an SSE error
    # after the response headers have already announced success.
    if not status and isinstance(error, dict):
        raw_code = error.get("code")
        if isinstance(raw_code, (int, str)) and re.fullmatch(r"[45][0-9]{2}", str(raw_code)):
            status = int(raw_code)
        elif isinstance(raw_code, str) and raw_code.lower() in _STOP_FAILURES and raw_code.lower() != "error":
            return ModelFailure(*_STOP_FAILURES[raw_code.lower()])
    text = str(error)[:4096]
    if not status and (match := re.match(r"HTTP (\d{3})\b", text)):
        status = int(match[1])
    lower = text.casefold()
    if isinstance(error, sqlite3.Error):
        code = "storage_busy" if "locked" in lower or "busy" in lower else "storage"
    elif isinstance(error, (TimeoutError, httpx.TimeoutException)):
        code = "timeout"
    elif isinstance(error, (httpx.ConnectError, httpx.InvalidURL, httpx.ProxyError, httpx.UnsupportedProtocol)):
        code = "connection"
    elif isinstance(error, httpx.TransportError):
        code = "interrupted"
    elif isinstance(error, (json.JSONDecodeError, UnicodeError)):
        code = "format"
    elif text in _MESSAGES:
        code = text
    elif matched := next((key for key, notice in _MESSAGES.items() if text.endswith(notice)), None):
        code = matched
    elif status in (401, 402, 403, 404, 408, 413, 504):
        code = _HTTP_CODES[status]
    elif lower in _STOP_FAILURES:
        return ModelFailure(*_STOP_FAILURES[lower], status)
    elif any(phrase in lower for phrase in ("context_length", "context length", "too many tokens", "prompt is too long", "上下文长度")):
        code = "context"
    elif any(phrase in lower for phrase in ("insufficient_quota", "insufficient balance", "余额不足")):
        code = "billing"
    elif matched := next((pair for name, pair in _STOP_NOTICES.items() if name in lower or text.endswith(pair[1])), None):
        return ModelFailure(*matched, status)
    elif any(phrase in lower for phrase in ("content_filter", "safety", "blocked", "content_policy_violation",
                                             "refusal", "recitation", "prohibited_content")):
        code = "blocked"
    elif "rate_limit" in lower or "rate limit" in lower or "overloaded" in lower:
        code = "limit"
    elif "模型拒收" in text:
        code = "request"
    elif "未收到生成结束事件" in text:
        code = "interrupted"
    elif "没有返回回复正文" in text:
        code = "empty"
    elif "超时" in text or "timed out" in lower:
        code = "timeout"
    else:
        code = _HTTP_CODES.get(status, "limit" if 500 <= status < 600 else "unknown")
    return ModelFailure(code, _MESSAGES[code], status)
