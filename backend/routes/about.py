"""Project information and local-only update commands."""
from __future__ import annotations

import platform

from fastapi import APIRouter, HTTPException, Request

from backend.core.character_pack import list_character_packs
from backend.services.update_package import PackageError, repository
from backend.services.updates import UpdateConflict, read_object

router = APIRouter(prefix="/api/about", tags=["about"])

_SOURCES = {"builtin": "内置", "user": "用户安装", "plugin": "插件"}
_CREDITS = [
    "Preact · 网页界面，MIT 许可证。",
    "FastAPI · 本地服务，MIT 许可证。",
    "BGE · 记忆向量检索，模型权重遵循对应模型的许可。",
    "psd2live · 2D 舞台运行时，MIT 许可证。",
    "UniVRM / MToon · 3D 模型加载与材质渲染，遵循各组件随附的许可。",
]


def _local(request: Request) -> bool:
    return (not request.scope.get("tavern_remote_listener")
            and request.scope.get("tavern_remote_device") is None
            and request.client is not None and request.client.host in ("127.0.0.1", "::1", "localhost", "testclient"))


def _manager(request: Request):
    if not _local(request):
        raise HTTPException(403, "只能在电脑本机管理更新。")
    return request.app.state.updates


def _metadata(pack):
    path = pack.pack_root / "pack.json"
    return read_object(path) if path.resolve() == path else {}


@router.get("")
def about(request: Request):
    manager = request.app.state.updates
    pack = manager.rt.active_pack
    meta = _metadata(pack)
    local = _local(request)
    # External publishers are informational only. Never contact repositories from character packs.
    external = []
    if local:
        for item in list_character_packs(manager.root, pack.user_data_dir):
            fields = _metadata(item)
            repo = repository(fields.get("update_repo"))
            if repo:
                external.append({"id": item.id, "version": str(fields.get("version") or ""),
                                 "update_repo": repo, "read_only": True})
    return {
        "name": "YTavern", "version": manager.current, "api_version": request.app.version,
        "frontend_version": read_object(manager.root / "frontend/package.json").get("version", "未知"),
        "python_version": platform.python_version(), "license": "PolyForm Noncommercial 1.0.0", "credits": _CREDITS,
        "repository": f"https://github.com/{manager.repo}" if manager.repo else "",
        "character": {"name": str(meta.get("display_name") or pack.display_name or pack.id),
                      "id": pack.id, "source": _SOURCES.get(pack.source, pack.source)},
        "pack_updates": external, "local": local, "update_settings": manager.settings,
        "status": manager.status(),
    }


@router.post("/check-update")
async def check_update(request: Request):
    try:
        return await _manager(request).check()
    except (PackageError, OSError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, PackageError) else "更新目录不可写，请检查权限。") from exc


@router.post("/apply-update")
async def apply_update(request: Request):
    try:
        return await _manager(request).apply(request.app.state)
    except (PackageError, UpdateConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(409, "无法访问更新文件，请检查磁盘空间和权限。") from exc
