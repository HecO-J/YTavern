"""Loopback-only diagnostics for the settings drawer."""
from datetime import datetime
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from backend.core import log_diagnostics as diagnostics
from backend.core.performance import PerformanceMonitor
from backend.routes.stage import _require_loopback_http


def _local(request: Request):
    if request.scope.get("tavern_remote_listener"):
        device = request.scope.get("tavern_remote_device")
        if device is None or getattr(device, "permission", None) != "full_control":
            raise HTTPException(status_code=403, detail="该操作需在电脑端开启「允许完整管理」后才可用")
        return
    _require_loopback_http(request, require_peer=True)


router = APIRouter(prefix="/api/logs", tags=["logs"], dependencies=[Depends(_local)])
_BODY_LIMIT = 8 * 1024
_monitor = PerformanceMonitor()


@router.get("/performance")
def performance(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return _monitor.sample()


@router.get("/sources")
def sources(request: Request, response: Response, history: bool = False):
    response.headers["Cache-Control"] = "no-store"
    return {"sources": diagnostics.list_log_sources(history=history), "services": diagnostics.service_summary(request.app),
            "run_started_at": diagnostics.RUN_STARTED_AT}


@router.get("/entries")
def entries(response: Response, source: str = "all", level: str = "INFO", q: str = Query("", max_length=256),
            keyword: str = Query("", max_length=256), limit: int = Query(200, ge=1, le=500),
            offset: int = Query(0, ge=0, le=5000), history: bool = False):
    response.headers["Cache-Control"] = "no-store"
    try:
        rows = diagnostics.query_log_entries(source, level, q or keyword, limit, offset, history=history)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"entries": rows}


@router.post("/client")
async def report_client(request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "只接受 JSON 日志")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _BODY_LIMIT:
            raise HTTPException(413, "单条上报最多 8 KiB")
        data.extend(chunk)
    try:
        entry = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(422, "日志 JSON 无效") from None
    try:
        await run_in_threadpool(diagnostics.append_client_log, entry)
    except diagnostics.ClientRateLimit as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "60"}) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True}


@router.get("/export")
@router.post("/export")
def export(request: Request, history: bool = False):
    filename = datetime.now().strftime("ytavern-diagnostics-%Y%m%d-%H%M%S.zip")
    return Response(diagnostics.build_diagnostics_zip(request.app, history=history), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})
