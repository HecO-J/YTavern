# -*- coding: utf-8 -*-
"""异步事件胶囊总结器：单飞保护 + 附件文本感知 + 长对话 Map-Reduce + 分支快照校验。"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from backend.attachments.registry import hydrate_message_attachments
from backend.core.config_manager import DEFAULT_SUMMARIZER_PROMPT
from backend.core.logging_setup import get_logger
from backend.core.security import get_profile_api_key, is_local_model_url
from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.registry import create_llm_adapter
from backend.memory.manager import MemoryManager

_LOGGER = get_logger("memory.summarizer")


def _parse_summary_json(raw: str) -> tuple[str, List[str]]:
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    summary_txt = ""
    kws: List[str] = []
    if m:
        try:
            obj = json.loads(m.group(0))
            summary_txt = str(obj.get("summary") or "").strip()
            kws = [str(x).strip() for x in (obj.get("keywords") or []) if str(x).strip()][:6]
        except json.JSONDecodeError:
            pass
    if not summary_txt:
        summary_txt = re.sub(r"\s+", " ", raw).strip()[:140]
    return summary_txt, kws


async def summarize_block_async(
    mm: MemoryManager,
    profile_dict: Dict[str, Any],
    session_id: str,
    branch_id: str,
    msgs_block: List[Dict[str, Any]],
    custom_prompt: Optional[str] = None,
) -> Optional[str]:
    if not msgs_block:
        return None
    if not mm.try_acquire_summarize(branch_id):
        return None
    try:
        start_seq = int(msgs_block[0]["seq"])
        end_seq = int(msgs_block[-1]["seq"])
        leaf_id = str(msgs_block[-1]["id"])

        # 总结阶段关闭图片二进制注入，将文档/图片描述作为纯文本喂给摘要模型，避免错过附件上下文
        hydrated = hydrate_message_attachments(msgs_block, attach_images_for_recent=0, supports_vision=False, max_text_chars=800)
        lines: List[str] = []
        for m in hydrated:
            role_label = "用户" if m["role"] == "user" else "角色"
            txt = str(m.get("raw_content") or m.get("display_text") or "").strip()
            if txt:
                lines.append(f"{role_label}：{txt}")
        if not lines:
            return None

        prof = ConnectionProfile(
            id=str(profile_dict["id"]),
            name=str(profile_dict["name"]),
            provider_type=profile_dict.get("provider_type", "openai_compat"),
            base_url=profile_dict["base_url"],
            model_id=profile_dict["model_id"],
            thinking_mode="native_off",
        )
        api_key = get_profile_api_key(prof.id, base_url=prof.base_url)
        if not api_key and not is_local_model_url(prof.base_url):
            _LOGGER.warning("跳过自动记忆总结：渠道 [%s] 未配置 API Key", prof.id)
            return None

        adapter = create_llm_adapter(prof.provider_type)
        sys_prompt = (custom_prompt or "").strip() or DEFAULT_SUMMARIZER_PROMPT

        # 长段落 Map-Reduce 分段归并，不再直接丢弃较早对话行
        if len(lines) > 32:
            partials: List[str] = []
            chunk_size = 24
            for i in range(0, len(lines), chunk_size):
                chunk_lines = lines[i : i + chunk_size]
                res_part = await adapter.complete_once(
                    prof,
                    api_key,
                    [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": "\n".join(chunk_lines)},
                    ],
                    GenerationParams(temperature=0.2, max_tokens=360),
                )
                part_sum, part_kws = _parse_summary_json(res_part.get("content", ""))
                if part_sum:
                    kw_s = ("[" + ",".join(part_kws) + "]") if part_kws else ""
                    partials.append(f"- {part_sum} {kw_s}".strip())
            reduce_input = "\n".join(partials) if partials else "\n".join(lines[-32:])
        else:
            reduce_input = "\n".join(lines)

        res = await adapter.complete_once(
            prof,
            api_key,
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": reduce_input},
            ],
            GenerationParams(temperature=0.2, max_tokens=420),
        )
        summary_txt, kws = _parse_summary_json(res.get("content", ""))
        if summary_txt:
            return mm.commit_capsule_if_snapshot_valid(
                session_id, branch_id, leaf_id, start_seq, end_seq, summary_txt, kws, source_messages=msgs_block,
            )
        return None
    except Exception as exc:
        _LOGGER.error("事件胶囊异步总结失败 (session=%s, branch=%s): %s", session_id, branch_id, exc)
        return None
    finally:
        mm.release_summarize(branch_id)
