"""Content-based offline token estimates. No message or attachment data is retained."""
from __future__ import annotations

from collections import OrderedDict
from hashlib import sha256
import json
import re
from threading import Lock
from typing import Any, Mapping, Optional, Tuple


ESTIMATOR_VERSION = 1
_SUPPLEMENTARY = re.compile(r"[\U00010000-\U0010ffff]")
_STATS_CHUNK = 16384
_Stats = Tuple[int, int, int, int, float]


def _measure(text: str) -> _Stats:
    """Count ASCII word characters, not words. Supplementary characters also count as other."""
    from backend.prompt.preset_manager import ASCII_RE, CJK_RE

    cjk = ascii_chars = supp = 0
    # Bound temporary findall lists even for a single million-character document.
    for start in range(0, len(text), _STATS_CHUNK):
        end = start + _STATS_CHUNK
        ascii_chars += len(ASCII_RE.findall(text, start, end))
        if not text.isascii():
            cjk += len(CJK_RE.findall(text, start, end))
            supp += len(_SUPPLEMENTARY.findall(text, start, end))
    other = len(text) - cjk - ascii_chars
    raw = cjk * 0.92 + ascii_chars * 0.28 + other * 0.55
    return cjk, ascii_chars, other, supp, raw


def _digest(text: str) -> bytes:
    return sha256(text.encode("utf-8", "surrogatepass")).digest()[:16]


class TokenCostCache:
    """An edit can reuse both message and swipe IDs. Only content identifies an estimate."""

    def __init__(self, max_entries: int = 8192) -> None:
        self.max_entries = max(0, max_entries)
        self._entries: OrderedDict[tuple[int, bytes, bytes], _Stats] = OrderedDict()
        self._lock = Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self, text: str, *, attachment_text: str = "", images: int = 0) -> _Stats:
        # Only the projection used for costing matters. Never hash or retain image data.
        attachment_digest = _digest(f"{images}\n{attachment_text}") if attachment_text or images else b""
        key = (ESTIMATOR_VERSION, _digest(text), attachment_digest)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                return cached

        # A cold scan of one large document must not block hits for other turns.
        if attachment_text:
            text = f"{text}\n\n{attachment_text}" if text else attachment_text
        measured = _measure(text)
        with self._lock:
            result = self._entries.setdefault(key, measured)
            self._entries.move_to_end(key)
            if len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return result


DEFAULT_TOKEN_COST_CACHE = TokenCostCache()


def clear_token_cost_cache() -> None:
    DEFAULT_TOKEN_COST_CACHE.clear()


def text_token_stats(text: str, *, cache: Optional[TokenCostCache] = None) -> _Stats:
    """Return CJK, ASCII, other, supplementary and uncalibrated token counts."""
    return (DEFAULT_TOKEN_COST_CACHE if cache is None else cache).stats(text)


def estimate_text_tokens(text: str, *, ema_ratio: float = 1.0, cache: Optional[TokenCostCache] = None) -> int:
    """Apply calibration after the legacy weighted sum and before rounding."""
    if not text:
        return 0
    return max(1, int(round(text_token_stats(text, cache=cache)[4] * ema_ratio)))


def _attachments(row: Mapping[str, Any]) -> list:
    items = row.get("attachments")
    if items is None:
        stored = row.get("attachments_json")
        if not stored or stored == "[]":
            return []
        try:
            items = json.loads(stored)
        except (TypeError, ValueError):
            return []
    return items if isinstance(items, list) else []


def read_with_attachment_costs(read_snapshot):
    """Retry a projection only when it encounters uploads needing verification.

    The callback returns (and closes its SQLite snapshot) before any file is
    inspected. A retry can encounter another old upload if its boundary moves.
    """
    from backend.attachments.registry import legacy_text_metadata

    known = {}
    missing = set()

    def lookup(*key):
        if key not in known:
            missing.add(key)
        return known.get(key)

    while True:
        result = read_snapshot(lookup)
        if not missing:
            return result
        del result  # Avoid retaining two copies of a long history during the next pass.
        for key in missing:
            known[key] = legacy_text_metadata(*key)
        missing.clear()


def _expanded_cost(item, name, lookup):
    stored = item.get("stored_name")
    if not stored:
        return None
    # Every expanded_* field can be copied from a different upload, even with
    # an identical filename and preview. Only the registry can identify the file.
    if lookup is None:
        from backend.attachments.registry import legacy_text_metadata as lookup
    metadata = lookup(str(stored), str(name), str(item.get("parser_id") or ""))
    return metadata["expanded_token_stats"] if metadata else None


def estimate_row_cost(row: Mapping[str, Any], *, image_tokens: int = 1024, preview_only: bool = False,
                      preview_images: bool = False, legacy_lookup=None, cache: Optional[TokenCostCache] = None) -> int:
    """History expands all documents. Only sleep extraction uses short text previews."""
    text = str(row.get("raw_content") or row.get("display_text") or "").strip()
    additions = []
    documents = doc_supp = 0
    doc_raw = 0.0
    images = 0
    for item in _attachments(row):
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("stored_name") or "file"
        if item.get("kind") == "image":
            if preview_only or preview_images:
                additions.append(f"[曾发送图片 · {name}]")
            else:
                images += 1
        else:
            preview = item.get("preview_text")
            if not preview_only:
                parts = _expanded_cost(item, name, legacy_lookup)
                if parts is not None:
                    documents += 1
                    doc_raw += parts[0]
                    doc_supp += parts[1]
                    continue
                preview = item.get("extracted_text") or preview
            if preview:
                excerpt = str(preview)[:800 if preview_only else 16000]
                additions.append(f"[附带文件内容 · {name}]\n{excerpt}\n[/附带文件]")
            else:
                additions.append(f"[附带文件 · {name}]")
    if not preview_only and row.get("image_blocks"):
        images = len(row["image_blocks"])
    estimator = DEFAULT_TOKEN_COST_CACHE if cache is None else cache
    _, _, _, supp, raw = estimator.stats(text, attachment_text="\n\n".join(additions), images=images)
    if documents:
        # Hydration separates each additional text block with two newlines.
        raw += doc_raw + (documents - int(not text and not additions)) * 1.1
        supp += doc_supp
    # Match the request envelope's role/separator charge and supplementary guard.
    return 5 + (max(1, round(raw)) if raw else 0) + round(1.5 * supp) + images * max(0, image_tokens)


def adaptive_safety_margin(window_tokens: int, *, calibration_samples: int = 0, ema_ratio: float = 1.0) -> int:
    """Preserve established small windows. Allow one extra percent for substantial drift."""
    if window_tokens <= 131072:
        return min(2048, max(64, window_tokens // 20))
    ratio = 0.03 if calibration_samples < 5 else 0.02
    if not 0.85 <= ema_ratio <= 1.15:
        ratio += 0.01
    return max(2048, min(32768, int(window_tokens * ratio)))
