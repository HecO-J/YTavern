# -*- coding: utf-8 -*-
"""内置轻量附件解析器：图片（魔数修正 MIME）、纯文本/代码（零字节防误传）与零依赖 .docx。"""
from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

from backend.attachments.base import BaseAttachmentParser, ParsedAttachment
from backend.attachments.image_privacy import display_image, verify_image


def detect_image_magic(raw: bytes) -> Optional[Tuple[str, str]]:
    """根据真实文件头魔数识别图片扩展名与精确 MIME，防止伪装后缀导致视觉接口 400。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    return None


class ImageAttachmentParser(BaseAttachmentParser):
    parser_id = "image"
    kind = "image"
    label = "图片"
    supported_extensions = (".png", ".jpg", ".jpeg", ".webp", ".gif")
    mime_types = ("image/png", "image/jpeg", "image/webp", "image/gif")

    def can_parse(self, suffix: str, magic_bytes: bytes) -> bool:
        return suffix.lower() in self.supported_extensions or detect_image_magic(magic_bytes) is not None

    def parse_bytes(self, raw: bytes, filename: str) -> ParsedAttachment:
        magic = detect_image_magic(raw[:64])
        if magic is None:
            raise ValueError("无法识别的图片格式或文件已损坏")
        # Verify the container without expanding the bitmap or re-encoding the original.
        suffix, mime = magic
        verify_image(raw, mime)
        display_image(raw, mime)
        if suffix == ".jpg" and Path(filename).suffix.lower() == ".jpeg":
            suffix = ".jpeg"
        return ParsedAttachment(parser_id=self.parser_id, kind="image", suffix=suffix, mime=mime)


class TextCodeAttachmentParser(BaseAttachmentParser):
    parser_id = "text_code"
    kind = "text"
    label = "文本与代码"
    supported_extensions = (
        ".txt", ".md", ".json", ".csv", ".py", ".js", ".ts", ".tsx",
        ".yaml", ".yml", ".log", ".srt", ".xml", ".html",
    )
    mime_types = ("text/plain", "text/markdown", "application/json", "text/csv")

    @staticmethod
    def _decode_text(raw: bytes) -> str:
        sample = raw[:8192]
        if b"\x00" in sample:
            raise ValueError("检测到二进制空字节，不支持作为纯文本读取（请确认文件未损坏或未混淆扩展名）")
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        raise ValueError("文本编码无法识别")

    def parse_bytes(self, raw: bytes, filename: str) -> ParsedAttachment:
        suffix = Path(filename).suffix.lower() or ".txt"
        text = self._decode_text(raw)
        return ParsedAttachment(
            parser_id=self.parser_id,
            kind="text",
            suffix=suffix,
            mime="text/plain; charset=utf-8",
            preview_text=text[:200],
            extracted_text=text,
        )


class DocxXmlAttachmentParser(BaseAttachmentParser):
    """零第三方重依赖的 .docx 解析器（仅使用 Python 标准库 zipfile + ElementTree 解析段落与表格）。"""

    parser_id = "docx_xml"
    kind = "text"
    label = "Word 文档 (.docx)"
    supported_extensions = (".docx",)
    mime_types = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",)

    _MAX_XML_BYTES = 12 * 1024 * 1024

    def can_parse(self, suffix: str, magic_bytes: bytes) -> bool:
        return suffix.lower() == ".docx"

    @classmethod
    def _extract_docx_text(cls, raw: bytes) -> str:
        if not raw.startswith(b"PK"):
            raise ValueError("无效的 .docx 文件头（如为旧版 .doc 二进制格式请先另存为 .docx 或 .txt）")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                if "word/document.xml" not in zf.namelist():
                    raise ValueError(".docx 缺少 word/document.xml（可能已加密或损坏）")
                info = zf.getinfo("word/document.xml")
                if info.file_size > cls._MAX_XML_BYTES:
                    raise ValueError("Word 文档正文 XML 体积过大，超出安全限制")
                with zf.open(info, "r") as member:
                    xml_bytes = member.read(cls._MAX_XML_BYTES + 1)
                if len(xml_bytes) > cls._MAX_XML_BYTES:
                    raise ValueError("Word 文档正文 XML 体积过大，超出安全限制")
        except zipfile.BadZipFile as exc:
            raise ValueError("损坏的 .docx 压缩包或受密码保护的文档") from exc

        root = ET.fromstring(xml_bytes)
        lines: List[str] = []
        # 提取正文段落；同时按表格行拼接单元格，避免表格内容黏连
        body = root.find("{*}body") or root
        for child in list(body):
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                txt = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t") or t.tag == "t")
                clean = txt.strip()
                if clean:
                    lines.append(clean)
            elif tag == "tbl":
                for row in child.findall(".//{*}tr"):
                    cells: List[str] = []
                    for tc in row.findall("./{*}tc"):
                        cell_parts = [
                            "".join(t.text or "" for t in p.iter() if t.tag.endswith("}t") or t.tag == "t").strip()
                            for p in tc.findall(".//{*}p")
                        ]
                        cells.append(" ".join(x for x in cell_parts if x))
                    if any(cells):
                        lines.append(" | ".join(cells))
            else:
                txt = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t") or t.tag == "t")
                if txt.strip():
                    lines.append(txt.strip())

        return "\n".join(lines).strip()

    def parse_bytes(self, raw: bytes, filename: str) -> ParsedAttachment:
        text = self._extract_docx_text(raw)
        return ParsedAttachment(
            parser_id=self.parser_id,
            kind="text",
            suffix=".docx",
            mime=self.mime_types[0],
            preview_text=text[:200],
            extracted_text=text,
        )

    def to_prompt_text(self, extracted_text: str, filename: str, max_chars: int = 16000) -> str:
        name = Path(filename).name or "document.docx"
        if not extracted_text:
            return f"[附带 Word 文档 · {name}（正文为空）]"
        clipped = extracted_text[:max_chars]
        if len(extracted_text) > max_chars:
            clipped += "\n...[文档内容过长已截断]..."
        return f"[附带 Word 文档 · {name}]\n{clipped}\n[/附带 Word 文档]"
