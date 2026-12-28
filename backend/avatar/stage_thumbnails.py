"""Embedded thumbnail cropping and first-frame capture for user outfits."""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image

from backend.avatar.qoi_codec import decode_qoi_rgba

LOGGER = logging.getLogger(__name__)
_MAX_THUMB_SOURCE_PIXELS = 64_000_000


def crop_thumbnail_rgba_256(
    rgba_img: Image.Image,
    size: int = 256,
    top_pad_ratio: float = 0.08,
) -> Image.Image:
    """Crop an opaque embedded thumbnail or transparent QOI capture into a 256x256 RGBA image."""
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")

    rgba = rgba_img if rgba_img.mode == "RGBA" else rgba_img.convert("RGBA")
    w, h = rgba.size
    if w <= 0 or h <= 0:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    alpha_min, alpha_max = rgba.getchannel("A").getextrema()
    if alpha_max <= 16:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    # Opaque embedded VRM thumbnails: center-crop to square and resize without adding transparent borders.
    if alpha_min > 16:
        side = min(w, h)
        left = (w - side) // 2
        upper = (h - side) // 2
        square = rgba if (w == h) else rgba.crop((left, upper, left + side, upper + side))
        if square.size != (size, size):
            return square.resize((size, size), Image.Resampling.LANCZOS)
        return square.copy()

    # Transparent stage capture: head-and-shoulders framing using alpha > 16 foreground bounds.
    bbox = rgba.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if bbox is None:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    x0, y0, x1, y1 = bbox
    cx = (x0 + x1) / 2.0
    raw_side = max((x1 - x0) * 1.18, (y1 - y0) * 0.62)
    min_dim = float(min(w, h))
    side_f = max(min(240.0, min_dim), min(raw_side, min_dim))
    top = y0 - side_f * top_pad_ratio

    side_px = max(1, int(round(side_f)))
    left = int(round(cx - side_f / 2.0))
    upper = int(round(top))
    right = left + side_px
    lower = upper + side_px

    canvas = Image.new("RGBA", (side_px, side_px), (0, 0, 0, 0))
    ix0, iy0 = max(0, left), max(0, upper)
    ix1, iy1 = min(w, right), min(h, lower)
    if ix1 > ix0 and iy1 > iy0:
        patch = rgba.crop((ix0, iy0, ix1, iy1))
        canvas.paste(patch, (ix0 - left, iy0 - upper))

    if side_px == size:
        return canvas
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def extract_cropped_thumbnail_png(image_bytes: bytes, size: int = 256) -> Optional[bytes]:
    """Decode embedded thumbnail image bytes and encode a cropped 256x256 RGBA PNG."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            if img.width <= 0 or img.height <= 0 or img.width * img.height > _MAX_THUMB_SOURCE_PIXELS:
                return None
            cropped = crop_thumbnail_rgba_256(img, size=size)
        out = io.BytesIO()
        cropped.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return None


class StageThumbnails:
    """Track pending and completed captures independently for each player."""

    def __init__(self) -> None:
        self._closed = False
        self._lock = threading.Lock()
        self._inflight: set[str] = set()
        self._present: set[str] = set()
        self._threads: list[threading.Thread] = []

    def clear_thumb_cache(self, outfit_id: str) -> None:
        cleaned = str(outfit_id or "").strip()
        if cleaned:
            with self._lock:
                self._present.discard(cleaned)

    def _capture_thumb_worker(self, oid: str, outfit_dir: Path, qoi_bytes: bytes) -> None:
        """Decode one live QOI frame off-thread and atomically save 256x256 thumb.png."""
        tmp_path: Optional[Path] = None
        try:
            thumb_path = outfit_dir / "thumb.png"
            if self._closed or not outfit_dir.is_dir():
                return
            if thumb_path.is_file():
                with self._lock:
                    self._present.add(oid)
                return

            rgba_img = decode_qoi_rgba(qoi_bytes)
            thumb = crop_thumbnail_rgba_256(rgba_img, size=256, top_pad_ratio=0.08)
            if thumb.getchannel("A").getextrema()[1] <= 16:
                return

            buf = io.BytesIO()
            thumb.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            if self._closed or not outfit_dir.is_dir():
                return

            tmp_path = outfit_dir / f"thumb.png.{secrets.token_hex(4)}.tmp"
            tmp_path.write_bytes(png_bytes)
            tmp_path.replace(thumb_path)
            with self._lock:
                self._present.add(oid)
        except Exception as exc:
            LOGGER.warning("First-frame thumb capture failed for %s (%s)", oid, type(exc).__name__)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            with self._lock:
                self._inflight.discard(oid)

    def capture_if_missing(
        self, oid: str, qoi_bytes: bytes, list_outfits: Callable[[], list[dict[str, Any]]],
    ) -> None:
        """Trigger a single background thumb capture if active user outfit has no thumb.png."""
        if self._closed or not oid:
            return

        with self._lock:
            if oid in self._present or oid in self._inflight:
                return
            outfit = next((o for o in list_outfits() if o["id"] == oid), None)
            if outfit is None or outfit.get("source") != "user":
                self._present.add(oid)
                return
            outfit_dir = Path(outfit["outfit_dir"])
            if (outfit_dir / "thumb.png").is_file():
                self._present.add(oid)
                return
            self._inflight.add(oid)
            self._threads = [t for t in self._threads if t.is_alive()]
            worker = threading.Thread(
                target=self._capture_thumb_worker,
                args=(oid, outfit_dir, qoi_bytes),
                name=f"ytavern-thumb-{oid}",
                daemon=True,
            )
            self._threads.append(worker)
            worker.start()

    def request_shutdown(self) -> None:
        self._closed = True

    async def join_workers(self) -> None:
        with self._lock:
            thumb_threads = [t for t in self._threads if t.is_alive()]
            self._threads.clear()
        for t in thumb_threads:
            await asyncio.to_thread(t.join, 2.0)
