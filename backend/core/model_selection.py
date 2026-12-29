"""Resolve model destinations without ever substituting a different service."""
from __future__ import annotations

from collections.abc import Iterable
import re
from urllib.parse import unquote

from backend.core.security import redact_text


_AUTH_OR_URL = re.compile(r"[\\/]{2}|authorization|bearer\b|x-(?:goog-)?api-key\b", re.I)


class ModelLabelFilter:
    """Reject unsafe identifiers intact. Rewriting a model id could select another model."""

    def __init__(self, keys: Iterable[str]):
        # Build once per catalogue/view. Also catch partial and whitespace-split echoes.
        self._short = set()
        self._fragments = set()
        for value in keys:
            key = "".join(value.split()).casefold()
            if 0 < len(key) < 8:
                self._short.add(key)
            self._fragments.update(key[i:i + 8] for i in range(len(key) - 7))

    def allows(self, value: object) -> bool:
        if not isinstance(value, str) or not self._safe_text(value):
            return False
        # A key can contain literal percent escapes. Check before and after decoding.
        decoded = unquote(value)
        return decoded == value or self._safe_text(decoded)

    def _safe_text(self, text: str) -> bool:
        if not text.isprintable() or _AUTH_OR_URL.search(text) or redact_text(text) != text:
            return False
        compact = "".join(text.split()).casefold()
        if not compact or any(key in compact for key in self._short):
            return False
        return not self._fragments or not any(
            compact[i:i + 8] in self._fragments for i in range(len(compact) - 7)
        )


class ModelSelectionError(ValueError):
    notice = "所选模型已不可用，请到设置中重新选择模型。"

    def __init__(self):
        super().__init__(self.notice)


def select_provider_model(cfg: dict, provider_id: str | None = None, model_id: str | None = None) -> tuple[dict, dict]:
    active = cfg.get("active_provider_id") or "deepseek"
    pid = provider_id or active
    if pid == "deepseek-official":
        pid = "deepseek"
    provider = next((p for p in cfg.get("providers") or [] if p.get("id") == pid), None)
    if not provider or provider.get("enabled") is False:
        raise ModelSelectionError()

    models = provider.get("models") or []
    if not model_id and (not provider_id or pid == active):
        model_id = cfg.get("active_model_id")
    if not model_id and provider_id and models:
        # A connection test with no model specified uses that provider's catalogue.
        model_id = models[0]["id"]
    if not model_id:
        raise ModelSelectionError()
    if not models:
        if provider.get("catalog_emptied") is True:
            raise ModelSelectionError()
        # Services with no catalogue can still accept an explicit model id.
        return provider, {"id": model_id, "name": model_id, "thinking_mode": "auto"}
    model = next((m for m in models if m.get("id") == model_id), None)
    if not model or model.get("enabled") is False:
        raise ModelSelectionError()
    return provider, model
