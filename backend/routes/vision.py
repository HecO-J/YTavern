"""Windows screen frames are produced only for a request from the local tavern page."""
import base64
import binascii
import ipaddress
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from backend.services import vision_service


def _local(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def require_local_page(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if request.scope.get("tavern_remote_listener") or request.scope.get("tavern_remote_device") is not None:
        raise HTTPException(403, "为保护电脑隐私，远程设备不可查看电脑屏幕")
    origin = request.headers.get("origin")
    if (not request.client or not _local(request.client.host) or not _local(request.url.hostname)
            or request.headers.get("x-tavern-vision") != "1"
            or (origin and origin != f"{request.url.scheme}://{request.url.netloc}")
            or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")):
        raise HTTPException(403, "请在本机酒馆窗口中选择要看的画面")


router = APIRouter(prefix="/api/vision", tags=["vision"], dependencies=[Depends(require_local_page)])


class TargetRequest(BaseModel):
    target: str = Field(max_length=64)


class ChangeRequest(TargetRequest):
    previous_gray: str | None = Field(default=None, max_length=1368)
    threshold: float = Field(default=.12, ge=0, le=1)


@router.get("/targets")
def targets():
    try:
        return {"targets": vision_service.list_capture_targets()}
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/frame")
def frame(body: TargetRequest):
    try:
        return asdict(vision_service.capture_screen_frame(body.target))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/check_screen_change")
def check_screen_change(body: ChangeRequest):
    try:
        prev = base64.b64decode(body.previous_gray, validate=True) if body.previous_gray is not None else None
        if prev is not None and len(prev) != 1024:
            raise ValueError("上次画面的缩略图无效")
        ratio, gray, current = vision_service.check_screen_change(body.target, prev, body.threshold)
        return {"changed": current is not None, "diff_ratio": ratio, "gray": base64.b64encode(gray).decode("ascii"),
                "frame": asdict(current) if current else None}
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(400, str(exc)) from exc
