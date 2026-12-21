# -*- coding: utf-8 -*-
"""历史兼容性门面模块：统一重导出拆分解耦后的 services 各专职子模块，确保既有调用零中断。"""
from __future__ import annotations

from backend.attachments.registry import hydrate_message_attachments as _hydrate_message_attachments
from backend.services.connection_resolver import (
    build_connection_profile,
    get_llm_adapter,
    resolve_connection_from_config,
)
from backend.services.prompt_service import (
    compile_session_prompt,
    create_session_with_greeting,
    load_session_bundle,
    strip_director_tags_for_display,
)
from backend.services.runtime import AppRuntime
from backend.services.turn_runner import run_chat_turn_task
from backend.services.voice_service import enqueue_swipe_synthesis

__all__ = [
    "AppRuntime",
    "_hydrate_message_attachments",
    "build_connection_profile",
    "compile_session_prompt",
    "create_session_with_greeting",
    "enqueue_swipe_synthesis",
    "get_llm_adapter",
    "load_session_bundle",
    "resolve_connection_from_config",
    "run_chat_turn_task",
    "strip_director_tags_for_display",
]
