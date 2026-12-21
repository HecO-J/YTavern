# -*- coding: utf-8 -*-
"""Sub-second LookDev inspection and runtime hot-tuning CLI for YousaStage.exe."""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Optional, Sequence
import urllib.error
import urllib.request

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import websockets

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.avatar.stage_protocol import decode_qoi_rgba, load_merged_outfits  # noqa: E402
from backend.core.character_pack import resolve_active_character_pack, resolve_pack_stage_outfits_dir
from backend.core.config_manager import load_user_config
from backend.core.paths import BUILTIN_STAGE_DIR, USER_STAGE_DIR, USER_STAGE_OUTFITS_DIR

EXE_PATH = ROOT / ".runtime" / "stage_player" / "YousaStage.exe"
SESSION_FILE = ROOT / ".runtime" / "stage" / "lookdev_session.json"
BRIDGE_LOG = ROOT / ".runtime" / "stage" / "lookdev_bridge.log"
UNITY_LOG = ROOT / ".runtime" / "stage" / "lookdev_unity.log"
DEFAULT_BG_RGB: tuple[int, int, int] = (236, 214, 200)


def alloc_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    res = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("INFO:"):
            continue
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) >= 2 and parts[1].isdigit() and int(parts[1]) == pid:
            return True
    return False


def load_session_info(session_file: Path = SESSION_FILE) -> Optional[dict[str, Any]]:
    if not session_file.is_file():
        return None
    try:
        data = json.loads(session_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_session_info(data: dict[str, Any], session_file: Path = SESSION_FILE) -> None:
    session_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = session_file.with_name(f"{session_file.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(session_file)


def remove_session_info(session_file: Path = SESSION_FILE) -> None:
    if session_file.exists():
        session_file.unlink(missing_ok=True)


def parse_rgb_color(spec: str) -> tuple[int, int, int]:
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) != 3:
        raise ValueError(f"Expected 'R,G,B' color, got {spec!r}")
    vals = [max(0, min(255, int(round(float(p))))) for p in parts]
    return (vals[0], vals[1], vals[2])


def parse_crop_box(spec: str) -> tuple[float, float, float, float]:
    parts = [float(p.strip()) for p in spec.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Expected 'x0,y0,x1,y1' crop ratios, got {spec!r}")
    x0, y0, x1, y1 = parts
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError(f"Invalid normalized crop box {parts!r}")
    return (x0, y0, x1, y1)


def load_patch_payload(patch_file: Optional[Path] = None, patch_json: Optional[str] = None) -> dict[str, Any]:
    if patch_file is not None and patch_json is not None:
        raise ValueError("Specify at most one of --patch-file or --patch-json.")
    if patch_file is not None:
        raw = json.loads(patch_file.read_text(encoding="utf-8-sig"))
    elif patch_json is not None:
        raw = json.loads(patch_json)
    else:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("LookDev patch payload must be a JSON object.")
    return raw


def _standalone_outfit(outfits_dir: Path, outfit_id: str) -> dict[str, Any] | None:
    """An explicit artist library can use minimal manifests and arbitrary folder names."""
    selected = None
    for path in sorted(outfits_dir.resolve().glob("*/outfit.json")):
        if not path.is_file() or path.resolve() != path:
            continue
        try:
            manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            if path.parent.name == outfit_id:
                raise
            continue
        if not isinstance(manifest, dict) or not manifest.get("id"):
            continue
        if not outfit_id or manifest["id"] == outfit_id:
            selected = path.parent, manifest
            break
        if path.parent.name == outfit_id:
            selected = path.parent, manifest
    if selected is None:
        return None
    outfit_dir, manifest = selected
    asset_path = (outfit_dir / manifest["asset_file"]).resolve()
    if not asset_path.is_relative_to(outfit_dir):
        raise ValueError("Outfit asset must be inside its own directory")
    if not asset_path.is_file():
        raise FileNotFoundError(f"Outfit asset missing: {asset_path}")

    return {**manifest, "asset_path": str(asset_path)}


def build_load_outfit_cmd(outfit_id: str, outfits_dir: Path | None = None) -> dict[str, Any]:
    if outfits_dir is not None:
        outfit = _standalone_outfit(outfits_dir, outfit_id)
    else:
        pack = resolve_active_character_pack(load_user_config())
        outfits = load_merged_outfits(
            resolve_pack_stage_outfits_dir(pack), USER_STAGE_OUTFITS_DIR / pack.id,
            USER_STAGE_DIR / pack.id / "outfit_overrides.json",
            legacy_user_dir=USER_STAGE_OUTFITS_DIR if pack.legacy_data_fallback else None,
            legacy_overrides=USER_STAGE_DIR / "outfit_overrides.json" if pack.legacy_data_fallback else None,
            preferred_id=pack.default_stage_outfit_id, reference_id=pack.reference_stage_outfit_id,
        )
        if outfit_id:
            outfit = next((item for item in outfits if item["id"] == outfit_id), None)
        else:
            outfit = next((item for item in outfits if item["recommended"]), None)
    if outfit is None:
        raise FileNotFoundError(f"Outfit '{outfit_id}' not installed. Choose --outfit or --outfits-root.")
    return {
        "type": "load_outfit",
        "outfit_id": outfit["id"],
        "format": outfit["format"],
        "path": outfit["asset_path"],
        "body_type": outfit.get("body_type", "standard"),
        "default_stance": outfit.get("default_stance", "seated"),
        "arm_scale": float(outfit.get("arm_scale", 1.0)),
        "morph_map": outfit.get("morph_map", {}),
        "outfit_tuning": outfit.get("tuning", {}),
    }


def composite_bg(rgba: Image.Image, bg_rgb: tuple[int, int, int] = DEFAULT_BG_RGB) -> Image.Image:
    src = rgba.convert("RGBA")
    bg = Image.new("RGBA", src.size, (*bg_rgb, 255))
    return Image.alpha_composite(bg, src).convert("RGB")


def crop_reference_character(
    ref_img: Image.Image,
    crop_ratios: Optional[tuple[float, float, float, float]] = None,
) -> Image.Image:
    rgb = ref_img.convert("RGB")
    w, h = rgb.size
    if crop_ratios is None:
        if w > 0 and h > 0 and (w / h) >= 1.45:
            crop_ratios = (0.50, 0.03, 0.96, 0.99)
        else:
            return rgb
    x0 = max(0, min(w - 1, int(round(w * crop_ratios[0]))))
    y0 = max(0, min(h - 1, int(round(h * crop_ratios[1]))))
    x1 = max(x0 + 1, min(w, int(round(w * crop_ratios[2]))))
    y1 = max(y0 + 1, min(h, int(round(h * crop_ratios[3]))))
    return rgb.crop((x0, y0, x1, y1))


def crop_foreground_framed(
    rgba: Image.Image,
    bg_rgb: tuple[int, int, int] = DEFAULT_BG_RGB,
    target_aspect: float = 0.85,
) -> Image.Image:
    rgba_img = rgba.convert("RGBA")
    bbox = rgba_img.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    rgb_full = composite_bg(rgba_img, bg_rgb)
    if bbox is None:
        return rgb_full

    bx0, by0, bx1, by1 = bbox
    bw = max(1, bx1 - bx0)
    bh = max(1, by1 - by0)
    cx = (bx0 + bx1) / 2.0
    pad_top = bh * 0.06
    pad_bot = bh * 0.03
    crop_h = max(16.0, bh + pad_top + pad_bot)
    crop_w = max(bw * 1.16, crop_h * max(0.35, min(2.0, target_aspect)))

    left = int(round(cx - crop_w / 2.0))
    top = int(round(by0 - pad_top))
    cw = max(16, int(round(crop_w)))
    ch = max(16, int(round(crop_h)))

    canvas = Image.new("RGB", (cw, ch), bg_rgb)
    ix0 = max(0, left)
    iy0 = max(0, top)
    ix1 = min(rgb_full.width, left + cw)
    iy1 = min(rgb_full.height, top + ch)
    if ix1 > ix0 and iy1 > iy0:
        canvas.paste(rgb_full.crop((ix0, iy0, ix1, iy1)), (ix0 - left, iy0 - top))
    return canvas


def compute_image_roi_stats(
    img: Image.Image,
    alpha_mask: Optional[Image.Image] = None,
) -> dict[str, Any]:
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    h, w, _ = arr.shape
    luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]

    if alpha_mask is not None:
        mask_arr = np.asarray(alpha_mask.convert("L"), dtype=np.uint8)
        fg = mask_arr > 24
    else:
        fg = np.ones((h, w), dtype=bool)

    def _summarize(sel: np.ndarray) -> Optional[dict[str, Any]]:
        cnt = int(np.count_nonzero(sel))
        if cnt == 0:
            return None
        px = arr[sel]
        lm = luma[sel]
        return {
            "pixels": cnt,
            "mean_rgb": [round(float(px[:, c].mean()), 1) for c in range(3)],
            "mean_luma": round(float(lm.mean()), 1),
            "p90_luma": round(float(np.percentile(lm, 90)), 1),
        }

    yy, xx = np.mgrid[0:h, 0:w]
    hair_band = fg & (yy >= int(h * 0.14)) & (yy <= int(h * 0.44)) & (luma < 120.0)
    face_band = (
        fg
        & (yy >= int(h * 0.28))
        & (yy <= int(h * 0.56))
        & (xx >= int(w * 0.28))
        & (xx <= int(w * 0.72))
        & (arr[:, :, 0] > 175.0)
        & (arr[:, :, 1] > 140.0)
    )

    return {
        "overall": _summarize(fg),
        "hair_dark_band": _summarize(hair_band),
        "face_bright_band": _summarize(face_band),
    }


_LABEL_FONT_CACHE: Optional[ImageFont.FreeTypeFont | ImageFont.ImageFont] = None


def _get_label_font() -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    global _LABEL_FONT_CACHE
    if _LABEL_FONT_CACHE is not None:
        return _LABEL_FONT_CACHE
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if sys_root:
        fonts_dir = Path(sys_root) / "Fonts"
        for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc", "arial.ttf"):
            fp = fonts_dir / name
            if fp.is_file():
                try:
                    _LABEL_FONT_CACHE = ImageFont.truetype(str(fp), 16)
                    return _LABEL_FONT_CACHE
                except Exception:
                    continue
    _LABEL_FONT_CACHE = ImageFont.load_default()
    return _LABEL_FONT_CACHE


def _draw_label(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    fill: tuple[int, int, int] = (244, 244, 248),
) -> None:
    font = _get_label_font()
    try:
        draw.text(xy, text, fill=fill, font=font)
    except UnicodeEncodeError:
        safe_text = text.encode("ascii", "replace").decode("ascii")
        draw.text(xy, safe_text, fill=fill)


def build_comparison_image(
    render_img: Image.Image,
    ref_crop: Optional[Image.Image] = None,
    label_left: str = "Render",
    label_right: str = "Reference",
    panel_height: int = 720,
) -> Image.Image:
    left_rgb = render_img.convert("RGB")
    lw = max(64, int(round(left_rgb.width * (panel_height / max(1, left_rgb.height)))))
    left_resized = left_rgb.resize((lw, panel_height), Image.Resampling.LANCZOS)

    panels: list[tuple[str, Image.Image]] = [(label_left, left_resized)]
    if ref_crop is not None:
        right_rgb = ref_crop.convert("RGB")
        rw = max(64, int(round(right_rgb.width * (panel_height / max(1, right_rgb.height)))))
        right_resized = right_rgb.resize((rw, panel_height), Image.Resampling.LANCZOS)
        panels.append((label_right, right_resized))

    header_h = 30
    gutter = 8
    total_w = sum(p.width for _, p in panels) + gutter * (len(panels) + 1)
    total_h = header_h + panel_height + gutter * 2

    canvas = Image.new("RGB", (total_w, total_h), (28, 26, 34))
    draw = ImageDraw.Draw(canvas)
    cursor_x = gutter
    for title, panel in panels:
        draw.rectangle([cursor_x, gutter, cursor_x + panel.width - 1, gutter + header_h - 1], fill=(18, 17, 23))
        _draw_label(draw, (cursor_x + 8, gutter + 6), title, fill=(244, 244, 248))
        canvas.paste(panel, (cursor_x, gutter + header_h))
        cursor_x += panel.width + gutter
    return canvas


def build_sweep_contact_sheet(
    tiles: Sequence[tuple[str, Image.Image]],
    cols: int = 3,
    tile_w: int = 420,
) -> Image.Image:
    if not tiles:
        raise ValueError("Cannot build sweep sheet from zero tiles.")
    cols = max(1, cols)
    first_w, first_h = tiles[0][1].size
    aspect = first_h / max(1, first_w)
    tile_h = max(120, int(round(tile_w * aspect)))
    header_h = 28
    gutter = 8
    rows = (len(tiles) + cols - 1) // cols
    sheet_w = cols * tile_w + (cols + 1) * gutter
    sheet_h = rows * (header_h + tile_h) + (rows + 1) * gutter

    sheet = Image.new("RGB", (sheet_w, sheet_h), (28, 26, 34))
    draw = ImageDraw.Draw(sheet)
    for idx, (label, im) in enumerate(tiles):
        c = idx % cols
        r = idx // cols
        x = gutter + c * (tile_w + gutter)
        y = gutter + r * (header_h + tile_h + gutter)
        draw.rectangle([x, y, x + tile_w - 1, y + header_h - 1], fill=(18, 17, 23))
        _draw_label(draw, (x + 6, y + 5), label[:52], fill=(244, 244, 248))
        resized = im.convert("RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        sheet.paste(resized, (x, y + header_h))
    return sheet


class _LookDevBridge:
    """Async WS owner + thread-safe bridge to persistent YousaStage.exe instance."""

    def __init__(
        self,
        initial_outfit: str,
        width: int,
        height: int,
        fps: int,
        exe: Path = EXE_PATH,
        outfits_dir: Path | None = None,
    ) -> None:
        self.initial_outfit = initial_outfit
        self.width = width
        self.height = height
        self.fps = fps
        self.exe = exe.resolve()
        self.outfits_dir = outfits_dir
        self.ws_port = alloc_port()
        self.token = secrets.token_hex(16)
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.ws: Any = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._startup_error: Optional[str] = None
        self._stop_requested = False

        self._ws_send_lock: Optional[asyncio.Lock] = None
        self._waiters: deque[tuple[set[str], asyncio.Future[dict[str, Any]]]] = deque()
        self._frame_cond = threading.Condition()
        self._frame_seq = 0
        self._latest_qoi: Optional[bytes] = None
        self._active_outfit_id = ""
        self._ws_dead = False

    def start(self) -> None:
        if not self.exe.is_file():
            raise FileNotFoundError(f"Missing Unity executable: {self.exe}")

        self._thread = threading.Thread(target=self._run_loop, name="lookdev-ws-bridge", daemon=True)
        self._thread.start()
        if not self._ready_event.wait(timeout=35.0):
            raise TimeoutError("Timed out starting YousaStage LookDev bridge")
        if self._startup_error:
            raise RuntimeError(self._startup_error)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        try:
            loop.run_until_complete(self._async_main())
        except Exception as exc:
            self._startup_error = str(exc)
            self._ready_event.set()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _async_main(self) -> None:
        self._ws_send_lock = asyncio.Lock()
        UNITY_LOG.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.exe),
            "--port", str(self.ws_port),
            "--token", self.token,
            "--parent-pid", str(os.getpid()),
            "--width", str(self.width),
            "--height", str(self.height),
            "--fps", str(self.fps),
            "--builtin-stage", str(BUILTIN_STAGE_DIR),
            "--user-stage", str(USER_STAGE_DIR),
            "-logFile", str(UNITY_LOG),
        ]
        reader = None
        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(self.exe.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            ws_url = f"ws://127.0.0.1:{self.ws_port}/stage"
            for _ in range(50):
                if self.proc.poll() is not None:
                    raise RuntimeError(f"YousaStage.exe exited early with code {self.proc.returncode}")
                try:
                    self.ws = await websockets.connect(ws_url, max_size=16 * 1024 * 1024)
                    break
                except Exception:
                    await asyncio.sleep(0.2)
            if self.ws is None:
                raise RuntimeError("Timed out connecting WS to YousaStage.exe")

            await self.ws.send(json.dumps({"type": "hello_auth", "token": self.token}))
            ready = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=10.0))
            if ready.get("type") != "ready":
                raise RuntimeError(f"Unexpected ready payload: {ready}")

            reader = asyncio.create_task(self._reader_loop())
            await self._load_outfit_async(self.initial_outfit)
            await self._send_ws({"type": "window_mode", "mode": "embedded", "spout_enabled": False})
            # Wait for at least one rendered QOI frame so subsequent hot tunes start hot.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self.wait_for_frame, 1, 15.0)
            self._ready_event.set()
            await reader
        finally:
            if reader is not None:
                reader.cancel()
            if self.ws is not None:
                try:
                    await self.ws.close()
                except Exception:
                    pass
                self.ws = None
            self._terminate_unity()

    async def _reader_loop(self) -> None:
        try:
            async for pkt in self.ws:
                if isinstance(pkt, bytes):
                    with self._frame_cond:
                        self._frame_seq += 1
                        self._latest_qoi = pkt
                        self._frame_cond.notify_all()
                elif isinstance(pkt, str):
                    try:
                        ev = json.loads(pkt)
                    except Exception:
                        continue
                    etype = str(ev.get("type", ""))
                    if etype == "stats":
                        continue
                    for idx, (wanted, fut) in enumerate(list(self._waiters)):
                        if not fut.done() and (etype in wanted or etype == "error"):
                            self._waiters.remove((wanted, fut))
                            fut.set_result(ev)
                            break
        except Exception as exc:
            if not self._stop_requested:
                self._startup_error = f"WS closed: {exc}"
        finally:
            self._ws_dead = True
            with self._frame_cond:
                self._frame_cond.notify_all()
            while self._waiters:
                _, fut = self._waiters.popleft()
                if not fut.done():
                    fut.set_exception(RuntimeError("Unity WebSocket connection closed"))

    async def _send_ws(self, obj: dict[str, Any]) -> None:
        if self.ws is None or self._ws_dead:
            raise RuntimeError("Unity WebSocket is not connected")
        assert self._ws_send_lock is not None
        async with self._ws_send_lock:
            await self.ws.send(json.dumps(obj, ensure_ascii=False))

    async def _send_and_wait(self, obj: dict[str, Any], expect_types: set[str], timeout_s: float = 20.0) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        entry = (expect_types, fut)
        self._waiters.append(entry)
        try:
            await self._send_ws(obj)
            ev = await asyncio.wait_for(fut, timeout=timeout_s)
        except Exception:
            try:
                self._waiters.remove(entry)
            except ValueError:
                pass
            raise
        if ev.get("type") == "error":
            raise RuntimeError(f"Unity error: {ev.get('message', ev)}")
        return ev

    async def _load_outfit_async(self, outfit_id: str) -> dict[str, Any]:
        cmd = build_load_outfit_cmd(outfit_id, self.outfits_dir)
        ev = await self._send_and_wait(cmd, {"outfit_loaded"}, timeout_s=30.0)
        self._active_outfit_id = cmd["outfit_id"]
        return ev

    async def _tune_async(self, payload: dict[str, Any], skip_frames: int) -> dict[str, Any]:
        t0 = time.perf_counter()
        if isinstance(payload.get("pose_frame"), dict):
            pf = dict(payload["pose_frame"])
            pf["type"] = "pose_frame"
            await self._send_ws(pf)

        tune_cmd: dict[str, Any] = {"type": "lookdev_tune"}
        for key in ("tuning", "materials", "reset_materials", "reset_lighting"):
            if key in payload:
                tune_cmd[key] = payload[key]

        ev = await self._send_and_wait(tune_cmd, {"lookdev_applied"}, timeout_s=15.0)
        with self._frame_cond:
            target_seq = self._frame_seq + max(1, int(skip_frames))

        loop = asyncio.get_running_loop()
        qoi_bytes = await loop.run_in_executor(None, self.wait_for_frame, target_seq, 10.0)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "outfit_id": ev.get("outfit_id", self._active_outfit_id),
            "elapsed_ms": elapsed_ms,
            "material_result": ev.get("material_result", {}),
            "qoi_b64": base64.b64encode(qoi_bytes).decode("ascii"),
        }

    def wait_for_frame(self, target_seq: int, timeout_s: float) -> bytes:
        deadline = time.monotonic() + timeout_s
        with self._frame_cond:
            while self._frame_seq < target_seq:
                if self._ws_dead or self._stop_requested:
                    raise RuntimeError("Unity stream ended while waiting for rendered frame")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for frame seq {target_seq} (current {self._frame_seq})")
                self._frame_cond.wait(timeout=remaining)
            assert self._latest_qoi is not None
            return self._latest_qoi

    def call_async(self, coro: Any, timeout_s: float = 35.0) -> Any:
        if self.loop is None or self.loop.is_closed():
            raise RuntimeError("Bridge event loop is closed")
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout=timeout_s)

    def _terminate_unity(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=4)

    def request_stop(self) -> None:
        self._stop_requested = True
        if self.loop is not None and not self.loop.is_closed() and self.ws is not None:
            try:
                asyncio.run_coroutine_threadsafe(self.ws.close(), self.loop).result(timeout=2.0)
            except Exception:
                pass
        self._terminate_unity()


def _serve_command(args: argparse.Namespace) -> int:
    bridge = _LookDevBridge(args.outfit, args.width, args.height, args.fps, args.exe, args.outfits_root)
    bridge.start()
    http_holder: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *msg_args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            try:
                if self.path == "/health":
                    running = bridge.proc is not None and bridge.proc.poll() is None and not bridge._ws_dead
                    self._send_json(200, {
                        "ok": running,
                        "http_port": args.http_port,
                        "bridge_pid": os.getpid(),
                        "unity_pid": bridge.proc.pid if bridge.proc else None,
                        "active_outfit_id": bridge._active_outfit_id,
                    })
                elif self.path == "/inspect":
                    ev = bridge.call_async(bridge._send_and_wait({"type": "inspect_lookdev"}, {"lookdev_info"}))
                    self._send_json(200, ev)
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json()
                if self.path == "/load":
                    outfit_id = str(body["outfit_id"])
                    ev = bridge.call_async(bridge._load_outfit_async(outfit_id))
                    self._send_json(200, {"ok": True, "event": ev})
                elif self.path == "/tune":
                    skip_frames = int(body.get("skip_frames", 2))
                    res = bridge.call_async(bridge._tune_async(body, skip_frames=skip_frames))
                    self._send_json(200, res)
                elif self.path == "/reset":
                    ev = bridge.call_async(bridge._send_and_wait({"type": "reset_lookdev"}, {"lookdev_reset"}))
                    self._send_json(200, {"ok": True, "event": ev})
                elif self.path == "/stop":
                    self._send_json(200, {"ok": True})
                    threading.Thread(target=lambda: (time.sleep(0.05), http_holder["srv"].shutdown()), daemon=True).start()
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    server = ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler)
    http_holder["srv"] = server
    save_session_info({
        "http_port": args.http_port,
        "ws_port": bridge.ws_port,
        "bridge_pid": os.getpid(),
        "unity_pid": bridge.proc.pid if bridge.proc else None,
        "active_outfit_id": args.outfit,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    try:
        server.serve_forever()
    finally:
        bridge.request_stop()
        remove_session_info()
    return 0


def _http_call(http_port: int, method: str, path: str, payload: Optional[dict[str, Any]] = None, timeout: float = 35.0) -> dict[str, Any]:
    url = f"http://127.0.0.1:{http_port}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Bridge HTTP {exc.code} on {path}: {raw}") from exc


def _require_session() -> dict[str, Any]:
    sess = load_session_info()
    if not sess or not sess.get("http_port"):
        raise RuntimeError("No active LookDev session. Run `start --outfit <id>` first.")
    return sess


def _stop_existing_session() -> dict[str, Any]:
    sess = load_session_info()
    if not sess:
        return {"ok": True, "stopped": False}
    port = int(sess.get("http_port", 0))
    b_pid = int(sess.get("bridge_pid") or 0)
    u_pid = int(sess.get("unity_pid") or 0)
    try:
        health = _http_call(port, "GET", "/health", timeout=2.0) if port > 0 else {}
    except (OSError, RuntimeError, ValueError) as exc:
        if is_pid_running(b_pid) and is_pid_running(u_pid):
            raise RuntimeError("The recorded LookDev processes are still running. Retry when the bridge responds.") from exc
        health = {}
    # A saved PID can belong to a different program after Windows reuses it.
    if b_pid <= 0 or u_pid <= 0 or (health.get("bridge_pid"), health.get("unity_pid")) != (b_pid, u_pid):
        remove_session_info()
        return {"ok": True, "stopped": False, "stale": True}
    _http_call(port, "POST", "/stop", {}, timeout=5.0)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not is_pid_running(b_pid) and not is_pid_running(u_pid):
            remove_session_info()
            return {"ok": True, "stopped": True, "bridge_pid": b_pid, "unity_pid": u_pid}
        time.sleep(0.1)
    raise TimeoutError("LookDev did not finish stopping its bridge and player")


def _start_session(outfit: str, width: int, height: int, fps: int,
                   exe: Path = EXE_PATH, outfits_dir: Path | None = None) -> dict[str, Any]:
    exe = exe.resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"Missing Unity executable: {exe}")
    outfit = build_load_outfit_cmd(outfit, outfits_dir)["outfit_id"]
    _stop_existing_session()
    http_port = alloc_port()
    BRIDGE_LOG.parent.mkdir(parents=True, exist_ok=True)

    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    with open(BRIDGE_LOG, "wb") as log_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_serve",
                "--http-port", str(http_port),
                "--outfit", outfit,
                "--width", str(width),
                "--height", str(height),
                "--fps", str(fps),
                "--exe", str(exe),
                *(["--outfits-root", str(outfits_dir.resolve())] if outfits_dir is not None else []),
            ],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
            close_fds=True,
        )

    deadline = time.monotonic() + 40.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_tail = BRIDGE_LOG.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise RuntimeError(f"LookDev bridge exited prematurely ({proc.returncode}):\n{log_tail}")
        try:
            st = _http_call(http_port, "GET", "/health", timeout=2.0)
            if st.get("ok"):
                return st
        except Exception:
            pass
        time.sleep(0.2)
    # Terminate our own child by its process handle. Unity also observes --parent-pid.
    proc.terminate()
    proc.wait(timeout=5)
    raise TimeoutError("Timed out waiting for LookDev bridge /health")


def _execute_tune(
    http_port: int,
    payload: dict[str, Any],
    *,
    bg_rgb: tuple[int, int, int],
    skip_frames: int,
    out_path: Optional[Path] = None,
    rgba_out_path: Optional[Path] = None,
    ref_path: Optional[Path] = None,
    ref_crop_box: Optional[tuple[float, float, float, float]] = None,
    compare_path: Optional[Path] = None,
) -> dict[str, Any]:
    req_body = dict(payload)
    req_body["skip_frames"] = skip_frames
    res = _http_call(http_port, "POST", "/tune", req_body, timeout=30.0)
    qoi_bytes = base64.b64decode(res.pop("qoi_b64"))
    rgba = decode_qoi_rgba(qoi_bytes)
    rgb = composite_bg(rgba, bg_rgb)

    if rgba_out_path is not None:
        rgba_out_path.parent.mkdir(parents=True, exist_ok=True)
        rgba.save(rgba_out_path, format="PNG")
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rgb.save(out_path, format="PNG")

    alpha = rgba.getchannel("A")
    fg_px = sum(alpha.histogram()[17:])
    bbox = alpha.point(lambda a: 255 if a > 16 else 0).getbbox()

    framed_rgb = crop_foreground_framed(rgba, bg_rgb)
    render_stats = compute_image_roi_stats(rgb, alpha_mask=alpha)

    ref_stats: Optional[dict[str, Any]] = None
    if ref_path is not None:
        with Image.open(ref_path) as raw_ref:
            ref_crop = crop_reference_character(raw_ref, ref_crop_box)
        ref_aspect = ref_crop.width / max(1, ref_crop.height)
        framed_rgb = crop_foreground_framed(rgba, bg_rgb, target_aspect=ref_aspect)
        ref_stats = compute_image_roi_stats(ref_crop)
        cmp_out = compare_path or (out_path.with_name(out_path.stem + "_compare.png") if out_path else None)
        if cmp_out is not None:
            cmp_out.parent.mkdir(parents=True, exist_ok=True)
            cmp_img = build_comparison_image(
                framed_rgb,
                ref_crop,
                label_left=f"{res.get('outfit_id', 'render')} ({res.get('elapsed_ms', 0)}ms)",
                label_right=ref_path.name,
            )
            cmp_img.save(cmp_out, format="PNG")
            res["compare_path"] = str(cmp_out)
    elif compare_path is not None:
        compare_path.parent.mkdir(parents=True, exist_ok=True)
        build_comparison_image(framed_rgb, None, label_left=res.get("outfit_id", "render")).save(compare_path, format="PNG")
        res["compare_path"] = str(compare_path)

    res["fg_px"] = fg_px
    res["bbox"] = list(bbox) if bbox is not None else None
    res["render_stats"] = render_stats
    if ref_stats is not None:
        res["ref_stats"] = ref_stats
    if out_path is not None:
        res["out_path"] = str(out_path)
    if rgba_out_path is not None:
        res["rgba_out_path"] = str(rgba_out_path)
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, default=EXE_PATH, help="Unity stage player executable")
    parser.add_argument("--outfits-root", type=Path, help="Use this outfit library instead of the active character's library")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("_serve")
    p_serve.add_argument("--http-port", type=int, required=True)
    p_serve.add_argument("--outfit", required=True)
    p_serve.add_argument("--width", type=int, default=1280)
    p_serve.add_argument("--height", type=int, default=720)
    p_serve.add_argument("--fps", type=int, default=30)

    p_start = sub.add_parser("start", help="Launch persistent YousaStage.exe LookDev session.")
    p_start.add_argument("--outfit", default="", help="Defaults to the active character's starting outfit")
    p_start.add_argument("--width", type=int, default=1280)
    p_start.add_argument("--height", type=int, default=720)
    p_start.add_argument("--fps", type=int, default=30)

    sub.add_parser("status", help="Show active LookDev session status.")

    p_load = sub.add_parser("load", help="Hot-switch outfit in running session.")
    p_load.add_argument("--outfit", required=True)

    p_inspect = sub.add_parser("inspect", help="Inspect current outfit materials and camera/lights/PostFX.")
    p_inspect.add_argument("--out", type=Path, default=None)
    p_inspect.add_argument("--summary", action="store_true")

    p_tune = sub.add_parser("tune", help="Apply live tuning + material patches and capture a frame in <1s.")
    p_tune.add_argument("--patch-file", type=Path, default=None)
    p_tune.add_argument("--patch-json", default=None)
    p_tune.add_argument("--pose-file", type=Path, default=None)
    p_tune.add_argument("--out", type=Path, default=None)
    p_tune.add_argument("--rgba-out", type=Path, default=None)
    p_tune.add_argument("--ref", type=Path, default=None)
    p_tune.add_argument("--ref-crop", default=None, help="Optional normalized x0,y0,x1,y1 reference crop.")
    p_tune.add_argument("--compare", type=Path, default=None)
    p_tune.add_argument("--bg", default="236,214,200")
    p_tune.add_argument("--skip-frames", type=int, default=2)

    p_sweep = sub.add_parser("sweep", help="Batch-render an array of labeled patches into a contact sheet.")
    p_sweep.add_argument("--sweep-file", type=Path, required=True)
    p_sweep.add_argument("--ref", type=Path, default=None)
    p_sweep.add_argument("--ref-crop", default=None)
    p_sweep.add_argument("--out-sheet", type=Path, required=True)
    p_sweep.add_argument("--out-dir", type=Path, default=None)
    p_sweep.add_argument("--bg", default="236,214,200")
    p_sweep.add_argument("--cols", type=int, default=3)
    p_sweep.add_argument("--skip-frames", type=int, default=2)

    sub.add_parser("reset", help="Reset materials, lighting, camera, and pose to loaded outfit defaults.")
    sub.add_parser("stop", help="Stop LookDev bridge and YousaStage.exe.")

    p_one = sub.add_parser("oneshot", help="Start ephemeral session, run tune, and stop.")
    p_one.add_argument("--outfit", default="", help="Defaults to the active character's starting outfit")
    p_one.add_argument("--patch-file", type=Path, default=None)
    p_one.add_argument("--patch-json", default=None)
    p_one.add_argument("--out", type=Path, required=True)
    p_one.add_argument("--ref", type=Path, default=None)
    p_one.add_argument("--compare", type=Path, default=None)
    p_one.add_argument("--bg", default="236,214,200")
    p_one.add_argument("--skip-frames", type=int, default=2)

    for command_parser in (p_start, p_serve, p_one):
        command_parser.add_argument("--exe", type=Path, default=argparse.SUPPRESS, help="Unity stage player executable")
        command_parser.add_argument("--outfits-root", type=Path, default=argparse.SUPPRESS, help="Directory containing outfits")
    args = parser.parse_args(argv)
    if args.cmd == "_serve":
        return _serve_command(args)

    if args.cmd == "start":
        st = _start_session(args.outfit, args.width, args.height, args.fps, args.exe, args.outfits_root)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "stop":
        print(json.dumps(_stop_existing_session(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "status":
        sess = _require_session()
        st = _http_call(int(sess["http_port"]), "GET", "/health")
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "load":
        sess = _require_session()
        res = _http_call(int(sess["http_port"]), "POST", "/load", {"outfit_id": args.outfit})
        sess["active_outfit_id"] = args.outfit
        save_session_info(sess)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "inspect":
        sess = _require_session()
        info = _http_call(int(sess["http_port"]), "GET", "/inspect")
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.summary:
            mats = info.get("materials", [])
            summary = {
                "outfit_id": info.get("outfit_id"),
                "material_count": len(mats),
                "materials": [
                    {
                        "name": m.get("name"),
                        "shader": m.get("shader"),
                        "render_queue": m.get("render_queue"),
                        "color": m.get("props", {}).get("_Color"),
                    }
                    for m in mats
                ],
                "scene": info.get("scene", {}),
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "reset":
        sess = _require_session()
        res = _http_call(int(sess["http_port"]), "POST", "/reset", {})
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "tune":
        sess = _require_session()
        payload = load_patch_payload(args.patch_file, args.patch_json)
        if args.pose_file is not None:
            payload["pose_frame"] = json.loads(args.pose_file.read_text(encoding="utf-8-sig"))
        ref_crop = parse_crop_box(args.ref_crop) if args.ref_crop else None
        res = _execute_tune(
            int(sess["http_port"]),
            payload,
            bg_rgb=parse_rgb_color(args.bg),
            skip_frames=args.skip_frames,
            out_path=args.out,
            rgba_out_path=args.rgba_out,
            ref_path=args.ref,
            ref_crop_box=ref_crop,
            compare_path=args.compare,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "sweep":
        sess = _require_session()
        bg_rgb = parse_rgb_color(args.bg)
        entries = json.loads(args.sweep_file.read_text(encoding="utf-8-sig"))
        if not isinstance(entries, list) or not entries:
            raise ValueError("--sweep-file must contain a non-empty JSON array.")

        tiles: list[tuple[str, Image.Image]] = []
        ref_aspect = 0.85
        if args.ref is not None:
            ref_crop_box = parse_crop_box(args.ref_crop) if args.ref_crop else None
            with Image.open(args.ref) as raw_ref:
                ref_crop_img = crop_reference_character(raw_ref, ref_crop_box)
            ref_aspect = ref_crop_img.width / max(1, ref_crop_img.height)
            tiles.append((f"REF: {args.ref.name}", ref_crop_img))

        report_items: list[dict[str, Any]] = []
        for idx, item in enumerate(entries):
            label = str(item.get("label", f"item_{idx}"))
            patch = dict(item.get("patch", {}))
            if not item.get("cumulative", False):
                _http_call(int(sess["http_port"]), "POST", "/reset", {})
            out_tile = (args.out_dir / f"{idx:02d}.png") if args.out_dir else None
            res = _http_call(
                int(sess["http_port"]),
                "POST",
                "/tune",
                {**patch, "skip_frames": args.skip_frames},
                timeout=30.0,
            )
            qoi_bytes = base64.b64decode(res.pop("qoi_b64"))
            rgba = decode_qoi_rgba(qoi_bytes)
            if out_tile is not None:
                out_tile.parent.mkdir(parents=True, exist_ok=True)
                composite_bg(rgba, bg_rgb).save(out_tile, format="PNG")
            framed = crop_foreground_framed(rgba, bg_rgb, target_aspect=ref_aspect)
            tiles.append((f"{label} ({res.get('elapsed_ms', 0)}ms)", framed))
            report_items.append({"label": label, **res})

        args.out_sheet.parent.mkdir(parents=True, exist_ok=True)
        build_sweep_contact_sheet(tiles, cols=args.cols).save(args.out_sheet, format="PNG")
        print(json.dumps({"ok": True, "out_sheet": str(args.out_sheet), "items": report_items}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "oneshot":
        st = _start_session(args.outfit, 1280, 720, 30, args.exe, args.outfits_root)
        try:
            payload = load_patch_payload(args.patch_file, args.patch_json)
            res = _execute_tune(
                int(st["http_port"]),
                payload,
                bg_rgb=parse_rgb_color(args.bg),
                skip_frames=args.skip_frames,
                out_path=args.out,
                ref_path=args.ref,
                compare_path=args.compare,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            _stop_existing_session()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
