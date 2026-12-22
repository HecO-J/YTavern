"""Local, host-rendered plugin management API."""
from contextlib import asynccontextmanager
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from backend.core.security import read_bounded_body, redact_text

router = APIRouter(prefix="/api/plugins", tags=["plugins"])


@asynccontextmanager
async def operation(request):
    manager = request.app.state.plugin_manager
    async with manager.lock:
        try:
            yield manager
        except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError) as exc:
            raise HTTPException(400, redact_text(str(exc))[:1000]) from exc


@router.get("")
async def list_plugins(request: Request):
    async with operation(request) as manager:
        return await manager.refresh(request)


@router.post("/import")
async def import_bundle(request: Request):
    from backend.plugins.packager import MAX_BYTES
    raw = await read_bounded_body(request, MAX_BYTES)
    async with operation(request) as manager:
        return await manager.import_bundle(raw, request=request)


class Export(BaseModel):
    include_data: bool = True


@router.post("/{plugin_id}/export")
async def export_bundle(plugin_id: str, request: Request, body: Export):
    async with operation(request) as manager:
        name, raw = await manager.export_bundle(plugin_id, body.include_data, request=request)
        return Response(raw, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.delete("/{plugin_id}")
async def uninstall(plugin_id: str, request: Request, purge_data: bool = False):
    if purge_data and (request.scope.get("tavern_remote_listener") or request.scope.get("tavern_remote_device")):
        raise HTTPException(403, "请在本机卸载并清除角色数据")
    async with operation(request) as manager:
        return await manager.uninstall_plugin(plugin_id, purge_data=purge_data, request=request)


@router.post("/disable_all")
async def disable_all(request: Request):
    async with operation(request) as manager:
        return await manager.disable_all(request=request)


class Enable(BaseModel):
    approve_permissions: bool = False
    expected_fingerprint: str | None = None
    auto_switch: bool | None = None


@router.post("/{plugin_id}/enable")
async def enable(plugin_id: str, request: Request, body: Enable):
    async with operation(request) as manager:
        return await manager.enable_plugin(plugin_id, **body.model_dump(), request=request)


@router.post("/{plugin_id}/disable")
async def disable(plugin_id: str, request: Request):
    async with operation(request) as manager:
        return await manager.disable_plugin(plugin_id, request=request)


@router.put("/{plugin_id}/settings")
async def settings(plugin_id: str, request: Request, body: dict):
    async with operation(request) as manager:
        return await manager.update_settings(plugin_id, body, request=request)


@router.post("/{plugin_id}/actions/{action_id}")
async def action(plugin_id: str, action_id: str, request: Request, body: dict = Body(default_factory=dict)):
    async with operation(request) as manager:
        return await manager.handle_action(plugin_id, action_id, body, request=request)


@router.post("/{plugin_id}/assets/{slot_id}")
async def replace_asset(plugin_id: str, slot_id: str, request: Request, filename: str, ref_text: str = ""):
    raw = await read_bounded_body(request, 25 * 1024**2)
    async with operation(request) as manager:
        return await manager.replace_asset_slot(plugin_id, slot_id, filename, raw, {"ref_text": ref_text}, request=request)


@router.get("/{plugin_id}/images/{kind}")
def image(plugin_id: str, kind: str, request: Request):
    state = request.app.state
    return FileResponse(state.plugin_manager.image_file(state.rt.active_pack, plugin_id, kind),
                        headers={"X-Content-Type-Options": "nosniff"})
