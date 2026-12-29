"""Resolve resources relative to the configured API path, preserving gateway prefixes."""
from __future__ import annotations

import re
from typing import Literal
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

from backend.core.security import url_origin, validate_public_settings


_VERSION = re.compile(r"/v\d+(?:\.\d+)?(?:alpha|beta)?\d*$", re.I)
_RESOURCE = re.compile(r"/(?:chat/completions|messages|responses|models|(?:models/)?[^/]+:streamGenerateContent)$")


def resolve_endpoint(
    protocol: str, base_url: str, operation: Literal["chat", "models", "responses"],
    *, vendor: str = "", model_id: str = "",
) -> str:
    if not url_origin(base_url)[0]:
        raise ValueError("模型服务地址必须是有效的 HTTP 或 HTTPS 地址。")
    validate_public_settings({"base_url": base_url})
    parts = urlsplit(base_url.strip())
    path = parts.path.rstrip("/")
    query = parts.query
    resource = _RESOURCE.search(path)
    gemini_stream = resource and resource[0].endswith(":streamGenerateContent")
    if resource:
        path = path[:resource.start()]
    elif protocol == "anthropic" and not _VERSION.search(path):
        path += "/v1"
    elif protocol != "gemini" and not path and operation != "models":
        path = "/v1"

    if gemini_stream or (protocol == "gemini" and operation == "chat"):
        # Keep gateway parameters verbatim, including repeated names and their encoding.
        query = "&".join(pair for pair in query.split("&") if unquote_plus(pair.partition("=")[0]) != "alt")
    if operation == "models":
        path += "/models"
    elif operation == "responses" or protocol == "openai_responses":
        path += "/responses"
    elif protocol == "gemini":
        mid = model_id.strip().removeprefix("models/")
        if mid:
            prefix = "/" if gemini_stream and not resource[0].startswith("/models/") else "/models/"
            path += f"{prefix}{quote(mid, safe='-._~')}:streamGenerateContent"
        elif gemini_stream:
            path += resource[0]
        else:
            raise ValueError("Gemini 请求缺少模型标识。")
        query = f"{query}&alt=sse" if query else "alt=sse"
    else:
        path += "/messages" if protocol == "anthropic" else "/chat/completions"
    return urlunsplit(parts._replace(path=path, query=query))


def models_endpoint_candidates(protocol: str, base_url: str, *, vendor: str = "") -> list[str]:
    primary = resolve_endpoint(protocol, base_url, "models", vendor=vendor)
    parts = urlsplit(base_url.strip())
    path = parts.path.rstrip("/")
    if protocol in ("anthropic", "gemini") or _VERSION.search(path) or _RESOURCE.search(path):
        return [primary]
    # Retry only on a 404 from an unversioned OpenAI-compatible gateway.
    return [primary, urlunsplit(parts._replace(path=path + "/v1/models"))]
