"""Desktop geometry in logical pixels. Monitor bounds are (left, top, right, bottom)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Sequence


@dataclass(frozen=True)
class WindowRect:
    x: int
    y: int
    width: int
    height: int
    maximized: bool = False


@dataclass(frozen=True)
class DesktopWindowState:
    main: WindowRect
    mini: WindowRect
    mode: Literal["main", "mini"] = "main"
    always_on_top: bool = False


def clamp_window_rect(rect: WindowRect, monitors: Sequence[tuple[int, int, int, int]],
                      min_size: tuple[int, int]) -> WindowRect:
    areas = [m for m in monitors if m[2] > m[0] and m[3] > m[1]] or [(0, 0, 1360, 860)]

    def overlap(m):
        w = min(rect.x + max(rect.width, 1), m[2]) - max(rect.x, m[0])
        h = min(rect.y + max(rect.height, 1), m[3]) - max(rect.y, m[1])
        return max(0, w) * max(0, h)

    area = max(areas, key=overlap)
    left, top, right, bottom = area
    width = min(max(min_size[0], rect.width), right - left)
    height = min(max(min_size[1], rect.height), bottom - top)
    if overlap(area):
        x, y = min(max(rect.x, left), right - width), min(max(rect.y, top), bottom - height)
    else:
        x, y = (left + right - width) // 2, (top + bottom - height) // 2
    return replace(rect, x=x, y=y, width=width, height=height)


def load_window_state(path: Path, monitors: Sequence[tuple[int, int, int, int]]) -> DesktopWindowState:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    def geometry(name, size, minimum):
        raw = data.get(name, data.get("normal") if name == "main" else None)
        rect = WindowRect(-2**40, -2**40, *size)
        if isinstance(raw, dict) and all(type(raw.get(k)) is int for k in ("x", "y", "width", "height")):
            rect = WindowRect(raw["x"], raw["y"], raw["width"], raw["height"], raw.get("maximized") is True)
        return clamp_window_rect(rect, monitors, minimum)

    mode = "mini" if data.get("mode") == "mini" else "main"
    return DesktopWindowState(geometry("main", (1360, 860), (640, 480)),
                              geometry("mini", (380, 540), (260, 240)), mode,
                              data.get("always_on_top", mode == "mini") is True)


def save_window_state(path: Path, state: DesktopWindowState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        tmp_path.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
