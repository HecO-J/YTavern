"""Public vendor registry."""
from .specs import (
    SUPPORTED_DIALECTS, VENDOR_SPECS, VendorSpec, get_vendor_spec, list_vendor_templates,
    resolve_dialect_id, resolve_vendor_id,
)

__all__ = [
    "SUPPORTED_DIALECTS", "VENDOR_SPECS", "VendorSpec", "get_vendor_spec", "list_vendor_templates",
    "resolve_dialect_id", "resolve_vendor_id",
]
