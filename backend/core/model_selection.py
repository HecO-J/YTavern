"""Resolve model destinations without ever substituting a different service."""
from __future__ import annotations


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
    if not provider:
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
        # Services with no catalogue can still accept an explicit model id.
        return provider, {"id": model_id, "name": model_id, "thinking_mode": "auto"}
    model = next((m for m in models if m.get("id") == model_id), None)
    if not model:
        raise ModelSelectionError()
    return provider, model
