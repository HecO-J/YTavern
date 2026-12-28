"""QOI frame I/O with optional native decoding and a literal RGBA encoding."""

from __future__ import annotations

import struct

from PIL import Image

try:
    import qoi as _native_qoi
except ImportError:  # pragma: no cover - optional C acceleration
    _native_qoi = None

_MAX_QOI_PIXELS = 16_000_000


def decode_qoi_rgba(data: bytes) -> Image.Image:
    """Decode a QOI RGBA binary frame into a Pillow RGBA Image (native C when available)."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 22 or bytes(data[:4]) != b"qoif":
        raise ValueError("Invalid QOI header")
    w = int.from_bytes(data[4:8], "big")
    h = int.from_bytes(data[8:12], "big")
    channels = data[12]
    if w <= 0 or h <= 0 or w * h > _MAX_QOI_PIXELS or channels not in (3, 4):
        raise ValueError(f"Unsupported QOI dimensions/channels: {w}x{h}x{channels}")

    if _native_qoi is not None:
        try:
            arr = _native_qoi.decode(bytes(data))
            if arr.ndim == 3 and arr.shape[0] == h and arr.shape[1] == w:
                if arr.shape[2] == 4:
                    return Image.fromarray(arr, mode="RGBA")
                if arr.shape[2] == 3:
                    return Image.fromarray(arr, mode="RGB").convert("RGBA")
        except Exception:
            pass

    total = w * h
    out = bytearray(total * 4)
    index = [[0, 0, 0, 0] for _ in range(64)]
    r = g = b = 0
    a = 255
    pos = 14
    end = len(data) - 8
    px = 0

    while px < total and pos < end:
        b1 = data[pos]
        pos += 1
        if b1 == 0xFE:
            if pos + 3 > end:
                break
            r, g, b = data[pos], data[pos + 1], data[pos + 2]
            pos += 3
        elif b1 == 0xFF:
            if pos + 4 > end:
                break
            r, g, b, a = data[pos], data[pos + 1], data[pos + 2], data[pos + 3]
            pos += 4
        else:
            tag = b1 & 0xC0
            if tag == 0x00:
                r, g, b, a = index[b1 & 0x3F]
            elif tag == 0x40:
                r = (r + ((b1 >> 4) & 0x03) - 2) & 0xFF
                g = (g + ((b1 >> 2) & 0x03) - 2) & 0xFF
                b = (b + (b1 & 0x03) - 2) & 0xFF
            elif tag == 0x80:
                if pos >= end:
                    break
                vg = (b1 & 0x3F) - 32
                b2 = data[pos]
                pos += 1
                r = (r + vg - 8 + ((b2 >> 4) & 0x0F)) & 0xFF
                g = (g + vg) & 0xFF
                b = (b + vg - 8 + (b2 & 0x0F)) & 0xFF
            else:
                run = (b1 & 0x3F) + 1
                for _ in range(run):
                    if px >= total:
                        break
                    off = px * 4
                    out[off] = r
                    out[off + 1] = g
                    out[off + 2] = b
                    out[off + 3] = a
                    px += 1
                continue

        idx = (r * 3 + g * 5 + b * 7 + a * 11) & 63
        index[idx] = [r, g, b, a]
        off = px * 4
        out[off] = r
        out[off + 1] = g
        out[off + 2] = b
        out[off + 3] = a
        px += 1

    return Image.frombytes("RGBA", (w, h), bytes(out))


def encode_qoi_rgba(img: Image.Image) -> bytes:
    """Write literal RGBA chunks without requiring the optional native codec."""
    w, h = img.size
    if w <= 0 or h <= 0 or w * h > _MAX_QOI_PIXELS:
        raise ValueError(f"Unsupported QOI dimensions: {w}x{h}")

    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    raw = rgba.tobytes()
    # Every literal is 0xff followed by four channel bytes. Fill columns in bulk.
    out = bytearray(14 + w * h * 5 + 8)
    struct.pack_into(">4sIIBB", out, 0, b"qoif", w, h, 4, 0)
    out[14:-8:5] = b"\xff" * (w * h)
    for channel in range(4):
        out[15 + channel:-8:5] = raw[channel::4]
    out[-1] = 1
    return bytes(out)
