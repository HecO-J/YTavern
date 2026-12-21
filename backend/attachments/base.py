# -*- coding: utf-8 -*-
"""附件解析器开放抽象基类与能力描述符。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Tuple


@dataclass(frozen=True)
class AttachmentCapability:
    parser_id: str
    kind: str
    label: str
    extensions: Tuple[str, ...]
    mime_types: Tuple[str, ...]


@dataclass(frozen=True)
class ParsedAttachment:
    parser_id: str
    kind: str
    suffix: str
    mime: str
    preview_text: str = ""
    extracted_text: str = ""


class BaseAttachmentParser(ABC):
    """开放附件解析插槽基类：新增格式只需注册子类，零侵入主对话路由。"""

    parser_id: str = "base"
    kind: str = "text"
    label: str = "文件"
    supported_extensions: Tuple[str, ...] = ()
    mime_types: Tuple[str, ...] = ()

    def capability(self) -> AttachmentCapability:
        return AttachmentCapability(
            parser_id=self.parser_id,
            kind=self.kind,
            label=self.label,
            extensions=self.supported_extensions,
            mime_types=self.mime_types,
        )

    def can_parse(self, suffix: str, magic_bytes: bytes) -> bool:
        return suffix.lower() in self.supported_extensions

    @abstractmethod
    def parse_bytes(self, raw: bytes, filename: str) -> ParsedAttachment:
        """校验格式与安全性，并提取用于预览与 Prompt 组装的结构化结果。"""

    def to_prompt_text(self, extracted_text: str, filename: str, max_chars: int = 16000) -> str:
        name = Path(filename).name or "attachment"
        if not extracted_text:
            return f"[附带文件 · {name}]"
        clipped = extracted_text[:max_chars]
        if len(extracted_text) > max_chars:
            clipped += "\n...[文件过长已截断]..."
        return f"[附带文件内容 · {name}]\n{clipped}\n[/附带文件]"

    def to_descriptor(self, att_id: str, filename: str, stored_name: str, parsed: ParsedAttachment, size: int) -> Dict[str, Any]:
        return {
            "id": att_id,
            "parser_id": parsed.parser_id,
            "kind": parsed.kind,
            "name": Path(filename).name,
            "stored_name": stored_name,
            "mime": parsed.mime,
            "size": size,
            "url": f"/api/uploads/{stored_name}",
            "preview_text": parsed.preview_text,
        }
