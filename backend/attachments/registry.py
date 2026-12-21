# -*- coding: utf-8 -*-
"""附件解析器注册中心与历史消息多模态/文本注入调度。"""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.attachments.base import BaseAttachmentParser, ParsedAttachment
from backend.attachments.image_privacy import display_image
from backend.attachments.parsers import (
    DocxXmlAttachmentParser,
    ImageAttachmentParser,
    TextCodeAttachmentParser,
    detect_image_magic,
)
from backend.core.paths import UPLOADS_DIR


class AttachmentParserRegistry:
    def __init__(self) -> None:
        self._parsers: List[BaseAttachmentParser] = []
        self._by_id: Dict[str, BaseAttachmentParser] = {}

    def register(self, parser: BaseAttachmentParser) -> BaseAttachmentParser:
        if parser.parser_id not in self._by_id:
            self._parsers.append(parser)
        else:
            self._parsers = [p for p in self._parsers if p.parser_id != parser.parser_id] + [parser]
        self._by_id[parser.parser_id] = parser
        return parser

    def get(self, parser_id: str) -> Optional[BaseAttachmentParser]:
        return self._by_id.get(parser_id)

    def resolve(self, filename: str, raw: bytes) -> Optional[BaseAttachmentParser]:
        suffix = Path(filename).suffix.lower()
        # 优先精确扩展名匹配
        for p in self._parsers:
            if suffix and suffix in p.supported_extensions:
                return p
        # 无后缀时基于魔数嗅探
        if not suffix:
            for p in self._parsers:
                if p.can_parse(suffix, raw[:64]):
                    return p
        return None

    def parse_upload(self, filename: str, raw: bytes) -> Tuple[BaseAttachmentParser, ParsedAttachment]:
        parser = self.resolve(filename, raw)
        if parser is None:
            suffix = Path(filename).suffix.lower() or "(未知)"
            exts = " ".join(self.all_extensions())
            raise ValueError(f"暂不支持的文件类型 {suffix}（支持：{exts}）")
        parsed = parser.parse_bytes(raw, filename)
        return parser, parsed

    def extract_text_from_file(self, fpath: Path, filename: str, parser_hint: str = "") -> str:
        raw = fpath.read_bytes()
        parser = self._by_id.get(parser_hint) or self.resolve(filename or fpath.name, raw)
        if isinstance(parser, TextCodeAttachmentParser) or isinstance(parser, DocxXmlAttachmentParser):
            parsed = parser.parse_bytes(raw, filename or fpath.name)
            return parser.to_prompt_text(parsed.extracted_text, filename or fpath.name)
        fallback = TextCodeAttachmentParser()
        parsed = fallback.parse_bytes(raw, filename or fpath.name)
        return fallback.to_prompt_text(parsed.extracted_text, filename or fpath.name)

    def all_extensions(self) -> List[str]:
        seen: List[str] = []
        for p in self._parsers:
            for ext in p.supported_extensions:
                if ext not in seen:
                    seen.append(ext)
        return seen

    def get_capabilities(self) -> Dict[str, Any]:
        items = []
        for p in self._parsers:
            cap = p.capability()
            items.append(
                {
                    "parser_id": cap.parser_id,
                    "kind": cap.kind,
                    "label": cap.label,
                    "extensions": list(cap.extensions),
                    "mime_types": list(cap.mime_types),
                }
            )
        return {
            "max_size_mb": 15,
            "accept": ",".join(self.all_extensions()),
            "extensions": self.all_extensions(),
            "parsers": items,
        }


_DEFAULT_REGISTRY: Optional[AttachmentParserRegistry] = None


def get_attachment_registry() -> AttachmentParserRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        reg = AttachmentParserRegistry()
        reg.register(ImageAttachmentParser())
        reg.register(DocxXmlAttachmentParser())
        reg.register(TextCodeAttachmentParser())
        _DEFAULT_REGISTRY = reg
    return _DEFAULT_REGISTRY


def hydrate_message_attachments(
    history_msgs: List[Dict[str, Any]],
    attach_images_for_recent: int = 2,
    supports_vision: bool = True,
    max_text_chars: int = 16000,
    *,
    load_image_data: bool = True,
) -> List[Dict[str, Any]]:
    """将对话历史中的文本/文档附件内容与近期图片注入消息体；非视觉模型自动降级图片为文字占位。"""
    reg = get_attachment_registry()
    uploads_root = UPLOADS_DIR.resolve()
    hydrated: List[Dict[str, Any]] = []
    total = len(history_msgs)

    for idx, hm in enumerate(history_msgs):
        item = dict(hm)
        raw_att = item.get("attachments")
        if raw_att is None and item.get("attachments_json"):
            try:
                raw_att = json.loads(str(item["attachments_json"]) or "[]")
            except Exception:
                raw_att = []
        att_list = raw_att if isinstance(raw_att, list) else []
        if not att_list:
            hydrated.append(item)
            continue

        is_recent_img_window = (total - idx) <= attach_images_for_recent
        text_additions: List[str] = []
        image_blocks: List[Dict[str, str]] = []

        for att in att_list:
            if not isinstance(att, dict):
                continue
            kind = str(att.get("kind") or "")
            parser_hint = str(att.get("parser_id") or "")
            name = str(att.get("name") or att.get("stored_name") or "file")
            stored_name = Path(str(att.get("stored_name") or "")).name
            fpath = (uploads_root / stored_name).resolve() if stored_name else None
            valid_file = bool(fpath and fpath.parent == uploads_root and fpath.is_file())

            if kind == "image":
                if supports_vision and is_recent_img_window and valid_file and fpath is not None:
                    if not load_image_data:
                        continue
                    try:
                        raw_bytes = fpath.read_bytes()
                        magic = detect_image_magic(raw_bytes[:64])
                        if not magic:
                            raise ValueError
                        mime = magic[1]
                        pixels = display_image(raw_bytes, mime)
                    except (OSError, ValueError):
                        text_additions.append(f"[图片无法读取 · {name}]")
                        continue
                    b64 = base64.b64encode(pixels).decode("ascii")
                    image_blocks.append({"name": name, "mime": mime, "data_uri": f"data:{mime};base64,{b64}"})
                elif not supports_vision:
                    text_additions.append(f"[附带图片 · {name}（当前模型不支持视觉多模态）]")
                else:
                    text_additions.append(f"[曾发送图片 · {name}]")
            else:
                # 文本、代码与 .docx 等文档统一由插件注册表提取正文
                content_block = ""
                if valid_file and fpath is not None:
                    try:
                        raw_bytes = fpath.read_bytes()
                        parser = reg.get(parser_hint) or reg.resolve(name, raw_bytes[:64])
                        if parser is not None:
                            parsed = parser.parse_bytes(raw_bytes, name)
                            content_block = parser.to_prompt_text(parsed.extracted_text, name, max_chars=max_text_chars)
                        else:
                            fallback = TextCodeAttachmentParser()
                            extracted = fallback.parse_bytes(raw_bytes, name).extracted_text
                            content_block = fallback.to_prompt_text(extracted, name, max_chars=max_text_chars)
                    except Exception:
                        content_block = ""
                if not content_block and att.get("preview_text"):
                    preview = str(att["preview_text"])[:max_text_chars]
                    content_block = f"[附带文件内容 · {name}]\n{preview}\n[/附带文件]"
                text_additions.append(content_block or f"[附带文件 · {name}]")

        if text_additions:
            base_txt = str(item.get("raw_content") or item.get("display_text") or "").strip()
            combined = (base_txt + "\n\n" + "\n\n".join(text_additions)).strip()
            item["raw_content"] = combined
            if not item.get("display_text"):
                item["display_text"] = base_txt
        if image_blocks:
            item["image_blocks"] = image_blocks
        hydrated.append(item)
    return hydrated
