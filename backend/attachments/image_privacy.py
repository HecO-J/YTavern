"""Lossless copies for vision requests and previews. Original files remain local.

Keep compressed pixels, colour profiles, orientation and animation controls.
Do not send camera tags, text chunks, attached cards or a trailing payload.
"""
from __future__ import annotations

import io
import re
import struct
import zlib
from functools import lru_cache
from pathlib import Path
from threading import Lock

from PIL import Image, ImageOps


_preview_lock = Lock()


def image_preview(path: Path, size: str | None) -> bytes | None:
    """Optional display copies only. Never change the source or card export."""
    if size not in ("128", "1152") or path.suffix.lower() not in (".png", ".webp", ".jpg", ".jpeg"):
        return None
    try:
        stat = path.stat()
        # Limit peak decoded memory when several views open together.
        with _preview_lock:
            return _preview(path, int(size), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except (OSError, ValueError, KeyError, SyntaxError, Image.DecompressionBombError):
        return None


@lru_cache(maxsize=12)
def _preview(path: Path, size: int, modified: int, length: int, inode: int) -> bytes | None:
    with Image.open(path, formats=("PNG", "WEBP", "JPEG")) as image:
        if (getattr(image, "is_animated", False) or max(image.size) <= size
                or image.width * image.height > 24_000_000):
            return None
        image.thumbnail((size, size), Image.Resampling.LANCZOS, reducing_gap=2)
        scaled = ImageOps.exif_transpose(image)
        output = io.BytesIO()
        scaled.save(output, "WEBP", quality=90, method=3)
        return output.getvalue() if output.tell() < length or size == 128 else None


def verify_image(data: bytes, mime: str) -> None:
    """Verify the container and declared dimensions without expanding pixels."""
    try:
        fmt = mime.split("/", 1)[-1].upper()
        with Image.open(io.BytesIO(data), formats=(fmt,)) as image:
            image.verify()
    except Image.DecompressionBombError:
        raise ValueError("图片分辨率过高，请缩小后再上传。") from None
    except (OSError, ValueError, SyntaxError, EOFError, IndexError, KeyError, struct.error, zlib.error, OverflowError):
        raise ValueError("图片无法读取，请检查是否损坏。") from None


class _Copy:
    """Copy only if a segment actually needs replacing."""

    def __init__(self, data: bytes):
        self.data = data
        self.out = bytearray()
        self.pos = 0

    def replace(self, start: int, end: int, value: bytes = b""):
        self.out.extend(memoryview(self.data)[self.pos:start])
        self.out.extend(value)
        self.pos = end

    def finish(self, end: int) -> bytes:
        if not self.pos:
            return self.data[:end]
        self.out.extend(memoryview(self.data)[self.pos:end])
        return bytes(self.out)


def _orientation(data: bytes) -> bytes:
    """Return a minimal TIFF block, with no GPS, serial number or thumbnail."""
    try:
        tags = Image.Exif()
        tags.load(data)
        value = tags.get(274)
        if isinstance(value, int) and 2 <= value <= 8:
            clean = Image.Exif()
            clean[274] = value
            return clean.tobytes()[6:]  # omit the JPEG-specific Exif prefix
    except (OSError, ValueError, TypeError, IndexError, KeyError, struct.error, OverflowError):
        pass
    return b""


def _png(data: bytes) -> bytes:
    copy = _Copy(data)
    pos = 8
    while pos + 12 <= len(data):
        size, name = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + size
        if end > len(data):
            break
        if name == b"IEND" and not size:
            return copy.finish(end)
        if name in (b"tEXt", b"zTXt", b"iTXt", b"tIME"):
            copy.replace(pos, end)
        elif name == b"eXIf":
            meta = _orientation(data[pos + 8:end - 4])
            chunk = struct.pack(">I", len(meta)) + name + meta + struct.pack(">I", zlib.crc32(name + meta))
            copy.replace(pos, end, chunk if meta else b"")
        pos = end
    raise ValueError("PNG 缺少完整的结束块")


# Skip byte-stuffed FF00 and restart markers in entropy-coded data. Keep
# scanning past each SOS, since progressive files can have multiple scans.
_MARKER = re.compile(rb"\xff[\x01-\xcf\xd8-\xfe]")


def _jpeg(data: bytes) -> bytes:
    copy = _Copy(data)
    pos = 2
    while marker := _MARKER.search(data, pos):
        start, pos = marker.span()
        tag = data[start + 1]
        if tag == 0xd9:
            return copy.finish(pos)
        if tag == 1:
            continue
        size = int.from_bytes(data[pos:pos + 2], "big")
        end = pos + size
        if size < 2 or end > len(data):
            break
        if 0xe0 <= tag <= 0xef or tag == 0xfe:
            value = data[pos + 2:end]
            if tag == 0xe2 and value.startswith(b"ICC_PROFILE\0"):
                pos = end
                continue
            keep = b""
            if tag == 0xe0 and value.startswith(b"JFIF\0") and len(value) >= 14:
                keep = value[:12] + b"\0\0"  # remove embedded thumbnail
            elif tag == 0xee and value.startswith(b"Adobe"):
                keep = value[:12]  # colour transform
            elif tag == 0xe1 and value.startswith(b"Exif\0\0"):
                if meta := _orientation(value):
                    keep = b"Exif\0\0" + meta
            if keep != value or not keep:
                segment = data[start:pos] + struct.pack(">H", len(keep) + 2) + keep
                copy.replace(start, end, segment if keep else b"")
        pos = end
    raise ValueError("JPEG 缺少完整的结束标记")


def _webp(data: bytes) -> bytes:
    copy = _Copy(data)
    pos = 12
    limit = 8 + int.from_bytes(data[4:8], "little")
    if limit < 20 or limit > len(data):
        raise ValueError("WebP 文件不完整")
    oriented = False
    while pos < limit:
        name, size = struct.unpack_from("<4sI", data, pos)
        end = pos + 8 + size + (size & 1)
        if end > limit:
            raise ValueError("WebP 数据块不完整")
        if name == b"XMP ":
            copy.replace(pos, end)
        elif name == b"EXIF":
            meta = _orientation(data[pos + 8:pos + 8 + size])
            oriented = oriented or bool(meta)
            chunk = name + struct.pack("<I", len(meta)) + meta + bytes(len(meta) & 1)
            copy.replace(pos, end, chunk if meta else b"")
        pos = end
    if not copy.pos:
        return data[:limit]
    copy.out.extend(memoryview(data)[copy.pos:limit])
    struct.pack_into("<I", copy.out, 4, len(copy.out) - 8)
    if copy.out[12:16] == b"VP8X":
        copy.out[20] &= ~(0x04 if oriented else 0x0c)  # XMP, EXIF
    return bytes(copy.out)


def _gif(data: bytes) -> bytes:
    def palette_size(flags: int):
        return 6 << (flags & 7) if flags & 0x80 else 0

    copy = _Copy(data)
    pos = 13 + palette_size(data[10])
    while pos < len(data):
        start = pos
        kind = data[pos]
        discard = False
        if kind == 0x3b:
            return copy.finish(pos + 1)
        if kind == 0x2c:
            pos += 11 + palette_size(data[pos + 9])  # descriptor, table, LZW code size
        elif kind == 0x21:
            label = data[pos + 1]
            pos += 2
            discard = label not in (0xf9, 0x01)  # graphic control or displayed plain text
            if label == 0xff:
                discard = data[pos + 1:pos + 12] not in (b"NETSCAPE2.0", b"ANIMEXTS1.0", b"ICCRGBG1012")
        else:
            break
        while data[pos]:
            pos += data[pos] + 1
        pos += 1
        if discard:
            copy.replace(start, pos)
    raise ValueError("GIF 缺少完整的结束标记")


def display_image(data: bytes, mime: str) -> bytes:
    try:
        convert = {"image/png": _png, "image/jpeg": _jpeg, "image/webp": _webp, "image/gif": _gif}[mime]
        return convert(data)
    except (KeyError, IndexError, struct.error, ValueError, OverflowError):
        raise ValueError("图片数据不完整，请检查原文件。") from None
