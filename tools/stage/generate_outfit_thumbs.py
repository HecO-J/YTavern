# -*- coding: utf-8 -*-
"""Generate transparent head-and-shoulders thumbnails for a directory of stage outfits."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageDraw
import websockets

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from backend.avatar.stage_protocol import decode_qoi_rgba

DEFAULT_OUTFITS_ROOT = ROOT / "data/stage/outfits"
DEFAULT_EXE = ROOT / ".runtime/stage_player/YousaStage.exe"


def discover_outfit_ids(root: Path) -> list[str]:
    root = root.resolve()
    return sorted(p.parent.name for p in root.glob("*/outfit.json") if p.is_file() and p.resolve() == p)


def _alloc_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def _drain_ws(ws: Any) -> None:
    deadline = asyncio.get_running_loop().time() + 0.3
    while asyncio.get_running_loop().time() < deadline:
        try:
            await asyncio.wait_for(ws.recv(), timeout=0.01)
        except asyncio.TimeoutError:
            return


async def _capture_next_qoi(ws: Any, skip_frames: int = 3) -> Image.Image:
    deadline = asyncio.get_running_loop().time() + 12
    while True:
        pkt = await asyncio.wait_for(ws.recv(), timeout=deadline - asyncio.get_running_loop().time())
        if isinstance(pkt, bytes):
            if skip_frames <= 0:
                return decode_qoi_rgba(pkt)
            skip_frames -= 1
        elif isinstance(pkt, str):
            event = json.loads(pkt)
            if event.get("type") == "error":
                raise RuntimeError(f"Unity stream error: {event.get('message', '')}")


def crop_head_shoulders_thumb(
    rgba_img: Image.Image,
    size: int = 256,
    top_pad_ratio: float = 0.08,
) -> Image.Image:
    """Crop a 1:1 transparent head-and-shoulders thumbnail from an RGBA render."""
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")

    rgba = rgba_img if rgba_img.mode == "RGBA" else rgba_img.convert("RGBA")
    w, h = rgba.size
    if w <= 0 or h <= 0:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    bbox = rgba.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if bbox is None:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    x0, y0, x1, y1 = bbox
    cx = (x0 + x1) / 2.0
    raw_side = max((x1 - x0) * 1.18, (y1 - y0) * 0.62)
    min_dim = float(min(w, h))
    side = max(min(240.0, min_dim), min(raw_side, min_dim))
    top = y0 - side * top_pad_ratio

    side_px = max(1, int(round(side)))
    left = int(round(cx - side / 2.0))
    upper = int(round(top))
    right = left + side_px
    lower = upper + side_px

    canvas = Image.new("RGBA", (side_px, side_px), (0, 0, 0, 0))
    ix0, iy0 = max(0, left), max(0, upper)
    ix1, iy1 = min(w, right), min(h, lower)
    if ix1 > ix0 and iy1 > iy0:
        patch = rgba.crop((ix0, iy0, ix1, iy1))
        canvas.paste(patch, (ix0 - left, iy0 - upper))

    if side_px == size:
        return canvas
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def _make_checkerboard(
    size: int,
    cell: int = 16,
    c1: tuple[int, int, int, int] = (218, 216, 224, 255),
    c2: tuple[int, int, int, int] = (190, 187, 198, 255),
) -> Image.Image:
    board = Image.new("RGBA", (size, size), c1)
    draw = ImageDraw.Draw(board)
    for y in range(0, size, cell):
        for x in range(0, size, cell):
            if ((x // cell) + (y // cell)) % 2 == 1:
                draw.rectangle([x, y, x + cell - 1, y + cell - 1], fill=c2)
    return board


def render_contact_sheet(
    tiles: Sequence[tuple[str, Image.Image]],
    out_path: Path,
    cols: int = 4,
    tile_size: int = 256,
) -> Path:
    """Save a labeled checkerboard contact sheet of transparent outfit thumbnails."""
    if not tiles:
        raise ValueError("Cannot render contact sheet with zero tiles")

    header_h = 26
    gutter = 6
    rows = (len(tiles) + cols - 1) // cols
    cell_w = tile_size
    cell_h = header_h + tile_size
    sheet_w = cols * cell_w + (cols + 1) * gutter
    sheet_h = rows * cell_h + (rows + 1) * gutter

    sheet = Image.new("RGB", (sheet_w, sheet_h), (34, 32, 40))
    draw = ImageDraw.Draw(sheet)
    checker = _make_checkerboard(tile_size)

    for idx, (label, thumb) in enumerate(tiles):
        col = idx % cols
        row = idx // cols
        gx = gutter + col * (cell_w + gutter)
        gy = gutter + row * (cell_h + gutter)

        draw.rectangle([gx, gy, gx + cell_w - 1, gy + header_h - 1], fill=(20, 18, 26))
        draw.text((gx + 6, gy + 7), label, fill=(245, 245, 248))

        thumb_rgba = thumb.convert("RGBA")
        if thumb_rgba.size != (tile_size, tile_size):
            thumb_rgba = thumb_rgba.resize((tile_size, tile_size), Image.Resampling.LANCZOS)
        composited = Image.alpha_composite(checker, thumb_rgba).convert("RGB")
        sheet.paste(composited, (gx, gy + header_h))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return out_path


def _build_load_outfit_payload(outfit_dir: Path) -> dict[str, Any]:
    manifest_path = outfit_dir / "outfit.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing outfit.json: {manifest_path}")
    outfit = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    asset_path = (outfit_dir / outfit["asset_file"]).resolve()
    if not asset_path.is_relative_to(outfit_dir.resolve()):
        raise ValueError("Outfit asset must be inside its own directory")
    if not asset_path.is_file():
        raise FileNotFoundError(f"Missing outfit asset: {asset_path}")
    return {
        "type": "load_outfit",
        "outfit_id": outfit["id"],
        "format": outfit["format"],
        "path": str(asset_path),
        "body_type": outfit.get("body_type", "standard"),
        "default_stance": outfit.get("default_stance", "seated"),
        "arm_scale": outfit.get("arm_scale", 1.0),
        "morph_map": outfit.get("morph_map", {}),
        "outfit_tuning": outfit.get("tuning", {}),
    }


async def _connect_stage(port: int) -> websockets.WebSocketClientProtocol:
    ws_url = f"ws://127.0.0.1:{port}/stage"
    for _ in range(40):
        try:
            return await websockets.connect(ws_url, max_size=8 * 1024 * 1024)
        except Exception:
            await asyncio.sleep(0.25)
    raise RuntimeError("Timed out connecting to YousaStage.exe")


async def generate_thumbs_async(
    outfit_ids: Sequence[str],
    outfits_root: Path,
    contact_sheet_path: Path | None = None,
    size: int = 256,
    top_pad_ratio: float = 0.08,
    settle_seconds: float = 0.55,
    skip_frames: int = 4,
    exe: Path = DEFAULT_EXE,
) -> list[dict[str, Any]]:
    """Launch YousaStage.exe once, capture steady-state RGBA frames, and write thumb.png per outfit."""
    exe = exe.resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"Missing Unity player executable: {exe}")
    outfits_root = outfits_root.resolve()
    available = set(discover_outfit_ids(outfits_root))
    if not outfit_ids or any(oid not in available for oid in outfit_ids):
        raise ValueError(f"Select an installed outfit under {outfits_root}")

    port = _alloc_port()
    token = secrets.token_hex(16)
    proc = subprocess.Popen(
        [
            str(exe),
            "--port", str(port),
            "--token", token,
            "--parent-pid", str(os.getpid()),
            "--fps", "30",
        ],
        cwd=str(exe.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    results: list[dict[str, Any]] = []
    sheet_tiles: list[tuple[str, Image.Image]] = []

    try:
        ws = await _connect_stage(port)
        try:
            await ws.send(json.dumps({"type": "hello_auth", "token": token}))
            ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            if ready.get("type") != "ready":
                raise RuntimeError(f"Unexpected ready payload: {ready}")

            for oid in outfit_ids:
                outfit_dir = outfits_root / oid
                payload = _build_load_outfit_payload(outfit_dir)
                await ws.send(json.dumps(payload))

                deadline = asyncio.get_running_loop().time() + 25
                while True:
                    msg = await asyncio.wait_for(ws.recv(), timeout=deadline - asyncio.get_running_loop().time())
                    if isinstance(msg, str):
                        ev = json.loads(msg)
                        if ev.get("type") == "outfit_loaded" and ev.get("outfit_id") == payload["outfit_id"]:
                            break
                        if ev.get("type") == "error":
                            raise RuntimeError(f"Unity load_outfit error for {oid}: {ev}")

                await ws.send(json.dumps({"type": "window_mode", "mode": "embedded", "spout_enabled": False}))
                await asyncio.sleep(settle_seconds)
                await _drain_ws(ws)
                rgba_img = await _capture_next_qoi(ws, skip_frames=skip_frames)

                await ws.send(json.dumps({"type": "window_mode", "mode": "sleep", "spout_enabled": False}))
                await asyncio.sleep(0.08)
                await _drain_ws(ws)

                thumb = crop_head_shoulders_thumb(rgba_img, size=size, top_pad_ratio=top_pad_ratio)
                thumb_path = outfit_dir / "thumb.png"
                if not thumb.getchannel("A").getbbox():
                    raise RuntimeError(f"Unity returned a blank outfit image for {oid}")
                thumb.save(thumb_path, format="PNG")

                alpha_extrema = thumb.getchannel("A").getextrema()
                nonzero_px = sum(1 for a in thumb.getchannel("A").getdata() if a > 16)
                results.append(
                    {
                        "id": oid,
                        "thumb_path": str(thumb_path),
                        "size": list(thumb.size),
                        "mode": thumb.mode,
                        "alpha_extrema": list(alpha_extrema),
                        "foreground_pixels": nonzero_px,
                    }
                )
                sheet_tiles.append((oid, thumb))
                print(
                    f"[thumb] {oid} -> {thumb_path} ({thumb.size[0]}x{thumb.size[1]} {thumb.mode}, fg_px={nonzero_px})",
                    flush=True,
                )
        finally:
            await ws.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=4)

    if contact_sheet_path is not None and sheet_tiles:
        render_contact_sheet(sheet_tiles, contact_sheet_path, tile_size=size)
        print(f"[sheet] saved {contact_sheet_path}", flush=True)

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outfits-root", type=Path, default=DEFAULT_OUTFITS_ROOT)
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE, help="Unity stage player executable")
    parser.add_argument("--outfit", action="append", default=[], help="Outfit directory name; repeat to select several. Defaults to all installed outfits.")
    parser.add_argument("--contact-sheet", type=Path, default=None)
    parser.add_argument("--size", type=int, default=256)
    parser.add_argument("--top-pad-ratio", type=float, default=0.08)
    args = parser.parse_args()

    available = discover_outfit_ids(args.outfits_root)
    if not available:
        parser.error(f"No outfit manifests found under {args.outfits_root}")
    selected_ids = list(dict.fromkeys(args.outfit)) if args.outfit else available
    unknown = [oid for oid in selected_ids if oid not in available]
    if unknown:
        parser.error(f"Unknown outfit id(s): {', '.join(unknown)}")

    results = asyncio.run(
        generate_thumbs_async(
            outfit_ids=selected_ids,
            outfits_root=args.outfits_root,
            contact_sheet_path=args.contact_sheet,
            size=args.size,
            top_pad_ratio=args.top_pad_ratio,
            exe=args.exe,
        )
    )
    print(json.dumps({"thumbs": results, "contact_sheet": str(args.contact_sheet) if args.contact_sheet else None}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
