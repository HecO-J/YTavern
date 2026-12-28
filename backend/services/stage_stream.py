"""Latest-frame stream negotiation, encoding and ACK flow control per WebSocket."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import io
import json
import logging
import time
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from PIL import Image

try:
    from websockets.exceptions import ConnectionClosed
except ImportError:  # Uvicorn can also run with its wsproto backend.
    ConnectionClosed = WebSocketDisconnect

from backend.avatar.stage_protocol import MAX_CLIENT_EVENT_BYTES, decode_qoi_rgba, validate_client_event
from backend.core.config_manager import load_user_config

_LOG = logging.getLogger(__name__)


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token}")


def encode_qoi_to_remote_webp(qoi_bytes: bytes, max_width: int = 540, quality: int = 72) -> bytes:
    """Decode a QOI RGBA frame, downscale proportionally if wider than max_width, and encode as lossy RGBA WebP."""
    img = decode_qoi_rgba(qoi_bytes)
    try:
        if img.mode != "RGBA":
            converted = img.convert("RGBA")
            img.close()
            img = converted
        target_max_width = max(1, int(max_width))
        target_quality = max(1, min(100, int(quality)))
        if img.width > target_max_width:
            scaled_height = max(1, int(round(img.height * (target_max_width / img.width))))
            resized = img.resize((target_max_width, scaled_height), Image.Resampling.BILINEAR)
            img.close()
            img = resized
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=target_quality, method=0)
        return buf.getvalue()
    finally:
        img.close()


def _bounded_int(raw_val: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(default if isinstance(raw_val, bool) else raw_val)
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def _parse_stream_mode(
    raw: str,
    current_format: str,
    current_max_width: int,
    current_fps: int,
    current_quality: int,
) -> tuple[str, int, int, int]:
    payload_text = raw[len("stream_mode:"):].strip()
    try:
        data = json.loads(payload_text, parse_constant=_reject_non_finite_json)
    except ValueError as exc:
        raise ValueError("Invalid stream_mode JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("stream_mode payload must be a JSON object")
    unknown = set(data.keys()) - {"format", "max_width", "fps", "quality"}
    if unknown:
        raise ValueError(f"Unsupported stream_mode fields: {sorted(unknown)}")

    fmt = current_format
    if "format" in data:
        raw_fmt = data["format"]
        if not isinstance(raw_fmt, str) or raw_fmt not in ("webp", "qoi"):
            raise ValueError("Unsupported stream_mode format")
        fmt = raw_fmt

    max_width = current_max_width
    if "max_width" in data:
        val = data["max_width"]
        if isinstance(val, bool) or not isinstance(val, int) or not (240 <= val <= 1280):
            raise ValueError("stream_mode max_width must be between 240 and 1280")
        max_width = val

    fps = current_fps
    if "fps" in data:
        val = data["fps"]
        if isinstance(val, bool) or not isinstance(val, int) or not (5 <= val <= 30):
            raise ValueError("stream_mode fps must be between 5 and 30")
        fps = val

    quality = current_quality
    if "quality" in data:
        val = data["quality"]
        if isinstance(val, bool) or not isinstance(val, int) or not (40 <= val <= 95):
            raise ValueError("stream_mode quality must be between 40 and 95")
        quality = val

    return fmt, max_width, fps, quality


async def _apply_viewport_event(proc, event, owner):
    if event["type"] == "set_viewport":
        await proc.set_viewport(event["display_height"], event.get("quality_preset", "hd60"), event.get("activity"), owner=owner)
    elif event["type"] == "activity_state":
        await proc.set_activity_state(event["activity"], owner=owner)
    else:
        raise ValueError("Unsupported stream event")


async def _finish_shielded(operation) -> None:
    """Finish a membership change before propagating even repeated cancellations."""
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def run_bound_session(socket: WebSocket, proc, session) -> None:
    """Retire idle sockets too, including a blocked pull, push or receive on the old stage."""
    task = asyncio.create_task(session)
    try:
        while socket.app.state.unity_stage is proc:
            if task.done():
                await task
                return
            await asyncio.wait((task,), timeout=0.25)
    finally:
        task.cancel()
        await _finish_shielded(asyncio.gather(task, return_exceptions=True))
    with suppress(WebSocketDisconnect, ConnectionClosed, OSError, RuntimeError, asyncio.TimeoutError):
        await asyncio.wait_for(socket.close(code=1012), timeout=1)


async def run_stream_session(socket: WebSocket) -> None:
    proc = socket.app.state.unity_stage
    await run_bound_session(socket, proc, _stream_session(socket, proc))


async def _stream_session(socket: WebSocket, proc) -> None:
    is_remote = bool(socket.scope.get("tavern_remote_listener"))
    rs = (await asyncio.to_thread(load_user_config)).get("remote_settings")
    if not isinstance(rs, dict):
        rs = {}
    stream_format = "webp" if is_remote else "qoi"
    max_width = _bounded_int(rs.get("stage_remote_max_width"), 540, 240, 1280)
    fps = _bounded_int(rs.get("stage_remote_fps"), 24, 5, 30)
    quality = _bounded_int(rs.get("stage_remote_quality"), 68, 40, 95)

    sequence = 0
    owner = object()
    view_owner = None if is_remote else owner
    viewing = False
    hidden = False
    pending_viewport = None
    viewing_remote_hd = False
    pending_acks: deque[int] = deque()
    sender_failed = False
    last_webp_sent = 0.0
    changed = asyncio.Event()
    sender = None

    async def send_error(message):
        oid = getattr(proc, "failed_outfit_id", None)
        if oid:
            await socket.send_json({"type": "outfit_error", "outfit_id": oid, "error": "衣装加载失败，请重试或切换衣装。"})
        else:
            await socket.send_json({"error": "舞台画面暂不可用，请在本机检查。" if is_remote else message})

    async def send_frame(frame) -> bool | None:
        """True requires an ACK, False sent a diagnostic, None dropped stale pixels."""
        nonlocal sequence, last_webp_sent
        if socket.app.state.unity_stage is not proc:
            return None
        sequence = frame.sequence
        if frame.qoi:
            if stream_format == "webp":
                generation = proc.outfit_generation
                try:
                    payload = await asyncio.to_thread(
                        encode_qoi_to_remote_webp,
                        frame.qoi,
                        max_width,
                        quality,
                    )
                except Exception:  # Codec failure is local to this frame. Cancellation still propagates.
                    payload = None
                if socket.app.state.unity_stage is not proc or proc.outfit_generation != generation:
                    return None
                if payload is None:
                    await socket.send_json({"error": "舞台画面编码失败"})
                    return False
                last_webp_sent = time.monotonic()
                await socket.send_bytes(payload)
            else:
                await socket.send_bytes(frame.qoi)
            return True
        await send_error(frame.error or "正在等待 Unity 舞台画面。")
        return False

    async def push():
        try:
            while True:
                await changed.wait()
                if socket.app.state.unity_stage is not proc:
                    return
                changed.clear()
                # Diagnostics advance sequence without requiring an ACK. Keep older
                # deliveries in FIFO order for Unity's untagged acknowledgements.
                credit = not pending_acks or pending_acks[-1] != sequence
                frame = proc.push_frame_after(sequence, credit=credit)
                if frame is not None:
                    if not frame.error and stream_format == "webp" and last_webp_sent > 0.0:
                        min_interval = 1.0 / max(1, fps)
                        remaining = (last_webp_sent + min_interval) - time.monotonic()
                        if remaining > 0.0:
                            await asyncio.sleep(remaining)
                            changed.clear()
                            # An unload during throttling can remove the candidate entirely.
                            frame = proc.push_frame_after(sequence, credit=credit)
                            if frame is None:
                                continue
                    if await send_frame(frame):
                        pending_acks.append(sequence)
                    else:
                        changed.set()
        except (WebSocketDisconnect, ConnectionClosed, OSError):
            return

    async def stop_push():
        nonlocal sender
        if sender is not None:
            proc.unwatch_push(changed)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            sender = None

    async def leave_view():
        nonlocal viewing, viewing_remote_hd
        await stop_push()
        if viewing:
            await proc.unsubscribe_stream(view_owner, remote=is_remote, remote_hd=viewing_remote_hd)
            viewing = False
            viewing_remote_hd = False
        elif view_owner is not None:
            await proc.forget_view(view_owner)

    try:
        while True:
            if sender is None:
                raw = await socket.receive_text()
            else:
                incoming = asyncio.create_task(socket.receive_text())
                try:
                    done, _ = await asyncio.wait((sender, incoming), return_when=asyncio.FIRST_COMPLETED)
                    if sender in done:
                        error = None if sender.cancelled() else sender.exception()
                        if error:
                            _LOG.error("stage push stopped (%s)", type(error).__name__)
                        sender_failed = True
                        break
                    raw = incoming.result()
                finally:
                    incoming.cancel()
                    await asyncio.gather(incoming, return_exceptions=True)
            if socket.app.state.unity_stage is not proc:
                return
            if raw in ("frame", "stream_push"):
                hidden = False
                pending_viewport = None
                if not viewing:
                    if not await proc.ensure_started():
                        err = proc.stats().get("error") or "舞台播放器未就绪。"
                        await send_error(err)
                        continue
                    viewing_remote_hd = bool(is_remote and stream_format == "qoi")
                    await proc.subscribe_stream(view_owner, remote=is_remote, remote_hd=viewing_remote_hd)
                    viewing = True
                if raw == "stream_push":
                    if sender is None:
                        pending_acks.clear()
                        proc.watch_push(changed)
                        sender = asyncio.create_task(push())
                else:
                    await stop_push()
                    # A dropped transcode still owes the pull client a response.
                    while socket.app.state.unity_stage is proc:
                        frame = await proc.next_frame(sequence)
                        if await send_frame(frame) is not None:
                            break
                continue
            if raw == "hide":
                hidden = True
                await _finish_shielded(leave_view())
                continue
            if len(raw.encode("utf-8")) > MAX_CLIENT_EVENT_BYTES:
                await socket.close(code=1009)
                break
            if raw == "stream_ack" or raw.startswith("stream_ack:"):
                if sender is None or not pending_acks:
                    continue
                ack_seq = pending_acks[0]
                if raw != "stream_ack":
                    data = json.loads(raw[len("stream_ack:"):], parse_constant=_reject_non_finite_json)
                    ack_seq = data.get("seq", data.get("frame_seq")) if isinstance(data, dict) else data
                    if isinstance(ack_seq, bool) or not isinstance(ack_seq, int) or ack_seq < 0:
                        raise ValueError("Invalid stream_ack sequence")
                awaiting_ack_seq = pending_acks[-1]
                while pending_acks and pending_acks[0] <= ack_seq:
                    pending_acks.popleft()
                if awaiting_ack_seq == sequence and ack_seq >= awaiting_ack_seq:
                    changed.set()
                continue
            if raw.startswith("stream_mode:"):
                parsed_fmt, parsed_w, parsed_fps, parsed_q = _parse_stream_mode(
                    raw, stream_format, max_width, fps, quality
                )
                if is_remote:
                    stream_format, max_width, fps, quality = parsed_fmt, parsed_w, parsed_fps, parsed_q
                    want_hd = stream_format == "qoi"
                    if viewing and want_hd != viewing_remote_hd:
                        viewing_remote_hd = want_hd
                        await _finish_shielded(proc.set_remote_stream_hd(want_hd))
                continue
            event = validate_client_event(raw)
            if is_remote:
                continue
            if hidden and event["type"] == "set_viewport":
                # hide removed this owner. Do not recreate it for a resize,
                # even when the resize itself claims to be foreground.
                pending_viewport = event
                continue
            if event["type"] == "activity_state" and event["activity"] != "hidden":
                hidden = False
                if pending_viewport is not None:
                    event = {**pending_viewport, "activity": event["activity"]}
                    pending_viewport = None
            if not hidden:
                await _apply_viewport_event(proc, event, owner)
    except (WebSocketDisconnect, ConnectionClosed, OSError):
        pass
    except (ValueError, TypeError, KeyError):
        with suppress(WebSocketDisconnect, ConnectionClosed, OSError, RuntimeError):
            await socket.close(code=1003)
    finally:
        await _finish_shielded(leave_view())
    if sender_failed and socket.app.state.unity_stage is proc:
        with suppress(WebSocketDisconnect, ConnectionClosed, OSError, RuntimeError, asyncio.TimeoutError):
            await asyncio.wait_for(socket.close(code=1011), timeout=1)
