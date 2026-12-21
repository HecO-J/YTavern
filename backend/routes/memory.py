# -*- coding: utf-8 -*-
"""记忆胶囊 CRUD、混合检索状态监测与手工即时浓缩路由（0 SQL）。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.core.config_manager import DEFAULT_SUMMARIZER_PROMPT, load_user_config
from backend.core.security import get_profile_api_key, is_local_model_url
from backend.memory.retriever import embed_texts, pack_vector_blob
from backend.memory.summarizer import summarize_block_async
from backend.routes.sessions import branch_write_errors
from backend.routes.memory_v2 import router as memory_v2_router
from backend.services.connection_resolver import resolve_connection_from_config
from backend.services.prompt_service import session_allows_memory
from backend.services.runtime import AppRuntime
from backend.storage.repositories.session_repo import require_writable_branch

router = APIRouter(prefix="/api", tags=["memory"])
router.include_router(memory_v2_router)


def _rt(request: Request) -> AppRuntime:
    return request.app.state.rt


class CapsuleCreateReq(BaseModel):
    branch_id: str
    summary_text: str
    keywords: List[str] = []
    is_pinned: bool = True


class CapsulePatchReq(BaseModel):
    summary_text: Optional[str] = None
    keywords: Optional[List[str]] = None
    is_pinned: Optional[bool] = None


class GlobalImpressionCreateReq(BaseModel):
    summary_text: str
    keywords: List[str] = []
    character_id: str = ""


class GlobalImpressionPatchReq(BaseModel):
    summary_text: Optional[str] = None
    keywords: Optional[List[str]] = None


@router.get("/capsules/{session_id}")
def list_capsules(request: Request, session_id: str, branch_id: Optional[str] = None) -> Dict[str, Any]:
    rt = _rt(request)
    target_br = branch_id
    if not target_br:
        sess = rt.sessions.get_session(session_id)
        target_br = str(sess["active_branch_id"]) if sess else ""
    return {"capsules": rt.memory_repo.list_capsules(session_id, target_br)}


@router.post("/capsules/{session_id}")
def create_capsule(request: Request, session_id: str, body: CapsuleCreateReq) -> Dict[str, Any]:
    rt = _rt(request)
    blob = None
    dim = 0
    emb_model = "manual"
    if rt.memory.embedder.is_ready():
        vecs = embed_texts(rt.memory.embedder, [f"{body.summary_text.strip()} {' '.join(body.keywords)}".strip()])
        if vecs and vecs[0]:
            blob = pack_vector_blob(vecs[0])
            dim = len(vecs[0])
            emb_model = rt.memory.embedder.model_name
    with branch_write_errors():
        cap = rt.memory_repo.create_capsule(
            session_id=session_id,
            branch_id=body.branch_id,
            summary_text=body.summary_text,
            keywords=body.keywords,
            is_pinned=body.is_pinned,
            origin="manual",
            embedding_blob=blob,
            embedding_dim=dim,
            embedding_model=emb_model,
        )
    rt.memory.invalidate_sticky_cache(session_id, body.branch_id)
    return {"capsule": cap}


@router.patch("/capsules/{capsule_id}")
def patch_capsule(request: Request, capsule_id: str, body: CapsulePatchReq) -> Dict[str, Any]:
    rt = _rt(request)
    revision = rt.db.maintenance.restore_revision
    with branch_write_errors():
        updated = rt.memory_repo.patch_capsule(
            capsule_id,
            summary_text=body.summary_text,
            keywords=body.keywords,
            is_pinned=body.is_pinned,
        )
    if not updated:
        raise HTTPException(status_code=404, detail="记忆胶囊不存在")
    rt.memory.invalidate_sticky_cache(str(updated["session_id"]), str(updated["branch_id"]))
    if ((body.summary_text is not None or body.keywords is not None)
            and not updated["has_embedding"] and rt.memory.embedder.is_ready()):
        # Use the complete saved text, including any fields omitted by this PATCH.
        rt.memory.prepare_embeddings([updated], revision)
        updated = rt.memory_repo.get_capsule_by_id(capsule_id)
        if not updated:
            raise HTTPException(status_code=404, detail="这条记忆已删除")
    return {"capsule": updated}


@router.delete("/capsules/{capsule_id}")
def delete_capsule(request: Request, capsule_id: str) -> Dict[str, Any]:
    rt = _rt(request)
    with branch_write_errors():
        rt.memory_repo.delete_capsule(capsule_id)
    rt.memory.invalidate_sticky_cache()
    return {"ok": True}


@router.post("/capsules/{capsule_id}/promote_global")
def promote_capsule_to_global(request: Request, capsule_id: str) -> Dict[str, Any]:
    """将单条正式对话胶囊升格为跨对话全局核心印象（拒绝来自测试对话的胶囊）。"""
    rt = _rt(request)
    try:
        imp = rt.memory_repo.promote_capsule_to_global(capsule_id, rt.active_pack.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not imp:
        raise HTTPException(status_code=404, detail="记忆胶囊不存在")
    return {"impression": imp}


@router.get("/global_impressions")
def list_global_impressions(request: Request, character_id: str = "") -> Dict[str, Any]:
    rt = _rt(request)
    return {"impressions": rt.memory_repo.list_global_impressions(character_id or rt.active_pack.id)}


@router.post("/global_impressions")
def create_global_impression(request: Request, body: GlobalImpressionCreateReq) -> Dict[str, Any]:
    if not body.summary_text.strip():
        raise HTTPException(status_code=400, detail="核心印象内容不能为空")
    imp = _rt(request).memory_repo.create_global_impression(
        summary_text=body.summary_text,
        keywords=body.keywords,
        character_id=body.character_id or _rt(request).active_pack.id,
    )
    return {"impression": imp}


@router.patch("/global_impressions/{imp_id}")
def patch_global_impression(request: Request, imp_id: str, body: GlobalImpressionPatchReq) -> Dict[str, Any]:
    updated = _rt(request).memory_repo.patch_global_impression(
        imp_id, summary_text=body.summary_text, keywords=body.keywords
    )
    if not updated:
        raise HTTPException(status_code=404, detail="全局核心印象不存在")
    return {"impression": updated}


@router.delete("/global_impressions/{imp_id}")
def delete_global_impression(request: Request, imp_id: str) -> Dict[str, Any]:
    if not _rt(request).memory_repo.delete_global_impression(imp_id):
        raise HTTPException(status_code=404, detail="全局核心印象不存在")
    return {"ok": True}


@router.get("/memory/status/{session_id}")
def get_memory_status(request: Request, session_id: str, branch_id: Optional[str] = None) -> Dict[str, Any]:
    rt = _rt(request)
    cfg = load_user_config()
    mem_cfg = cfg.get("memory_settings", {})
    sess = rt.sessions.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="会话不存在")
    target_br = branch_id or str(sess["active_branch_id"])
    st = rt.memory.get_memory_status(
        session_id=session_id,
        branch_id=target_br,
        min_keep_turns=int(mem_cfg.get("min_keep_turns", 8)),
        max_keep_turns=int(mem_cfg.get("max_keep_turns", 24)),
    )
    st["default_summarizer_prompt"] = DEFAULT_SUMMARIZER_PROMPT
    st["recall_mode"] = str(mem_cfg.get("recall_mode") or "hybrid")
    st["rag_token_budget"] = int(mem_cfg.get("rag_token_budget", 900))
    return st


@router.post("/memory/summarize_now/{session_id}")
async def summarize_memory_now(request: Request, session_id: str, branch_id: Optional[str] = None) -> Dict[str, Any]:
    rt = _rt(request)
    cfg = load_user_config()
    mem_cfg = cfg.get("memory_settings", {})
    sess = rt.sessions.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not session_allows_memory(rt, session_id):
        return {"ok": False, "created": False, "detail": "当前预设关闭了近期对话或长期记忆，未向摘要模型发送记录。"}
    target_br = branch_id or str(sess["active_branch_id"])
    with branch_write_errors(), rt.db.connect() as conn:
        require_writable_branch(conn, session_id, target_br)
    all_msgs = rt.memory.get_active_branch_messages(session_id, target_br)
    block = rt.memory.get_manual_compress_block(
        all_msgs,
        min_keep_turns=int(mem_cfg.get("min_keep_turns", 8)),
    )
    if not block:
        return {"ok": False, "created": False, "detail": f"当前未归档消息未超过最小保留窗口（{mem_cfg.get('min_keep_turns', 8)} 轮），暂无可压缩内容。"}

    sum_prof_dict, _ = resolve_connection_from_config(
        cfg,
        provider_id=cfg.get("summarizer_provider_id") or cfg.get("active_provider_id") or "deepseek",
        model_id=cfg.get("summarizer_model_id") or cfg.get("active_model_id") or "deepseek-flash",
    )
    api_key = get_profile_api_key(str(sum_prof_dict["id"]), base_url=str(sum_prof_dict["base_url"]))
    if not api_key and not is_local_model_url(str(sum_prof_dict["base_url"])):
        return {"ok": False, "created": False, "detail": f"摘要模型所在渠道 [{sum_prof_dict['name']}] 尚未配置 API Key。"}

    cap_id = await summarize_block_async(
        rt.memory,
        sum_prof_dict,
        session_id,
        target_br,
        block,
        custom_prompt=mem_cfg.get("summarizer_prompt"),
    )
    if not cap_id:
        return {"ok": False, "created": False, "detail": "总结任务可能正在进行中，或对话快照已变动。"}
    return {"ok": True, "created": True, "capsule_id": cap_id}
