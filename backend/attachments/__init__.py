# -*- coding: utf-8 -*-
"""可插拔附件解析注册表与轻量文档（文本/图片/零依赖 .docx）提取。"""
from __future__ import annotations

from backend.attachments.base import AttachmentCapability, BaseAttachmentParser, ParsedAttachment
from backend.attachments.registry import (
    AttachmentParserRegistry,
    get_attachment_registry,
    hydrate_message_attachments,
)

__all__ = [
    "AttachmentCapability",
    "AttachmentParserRegistry",
    "BaseAttachmentParser",
    "ParsedAttachment",
    "get_attachment_registry",
    "hydrate_message_attachments",
]
