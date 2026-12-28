# -*- coding: utf-8 -*-
"""Unit tests for UnityStageProcess supervisor, /api/stage/* routes, and conditional migration."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, PropertyMock, patch

import websockets
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from starlette.websockets import WebSocketDisconnect

APP_ROOT = Path(__file__).resolve().parents[2]


def _run_isolated(*args: str) -> subprocess.CompletedProcess:
    # Backend modules bind profile paths at import time. Keep them in a fresh process.
    with tempfile.TemporaryDirectory(prefix="tavern-unity-test-") as folder:
        return subprocess.run(
            [sys.executable, "-B", __file__, "--isolated-test", *args],
            cwd=APP_ROOT,
            env={**os.environ, "YTAVERN_USER_DATA": folder, "YTAVERN_DATA_DIR": folder},
        )


if __name__ == "__main__":
    if sys.argv[1:2] != ["--isolated-test"]:
        sys.exit(_run_isolated(*sys.argv[1:]).returncode)
    sys.argv.pop(1)
    profile = Path(os.environ["YTAVERN_USER_DATA"]).resolve()
    if profile == (APP_ROOT / "user_data").resolve() or profile != Path(os.environ["YTAVERN_DATA_DIR"]):
        raise RuntimeError("Expected an isolated Unity test profile")

if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from backend.avatar.qoi_codec import encode_qoi_rgba
from backend.avatar.stage_director import StageDirector
from backend.avatar import (
    qoi_codec, stage_frames, stage_protocol, stage_thumbnails, stage_viewports,
    unity_stage_process, vrm_metadata,
)
from backend.avatar.stage_protocol import UNITY_STAGE_ADAPTER
from backend.avatar.unity_stage_process import StageFrame, UnityStageProcess
from backend.core import config_manager, config_migrations
from backend.core.character_pack import resolve_active_character_pack
from backend.routes import stage as stage_routes
from backend.routes import themes as themes_routes
from backend.routes.stage import router as stage_router


PREFERRED_OUTFIT = "fixture_preferred"
REFERENCE_OUTFIT = "fixture_reference"


def _build_test_glb(gltf_obj: dict[str, Any], bin_chunk: bytes = b"") -> bytes:
    json_bytes = json.dumps(gltf_obj, ensure_ascii=False).encode("utf-8")
    while len(json_bytes) % 4 != 0:
        json_bytes += b" "
    bin_padded = bytes(bin_chunk)
    while len(bin_padded) % 4 != 0:
        bin_padded += b"\x00"
    total_len = 12 + 8 + len(json_bytes) + (8 + len(bin_padded) if bin_padded else 0)
    parts = [
        struct.pack("<III", 0x46546C67, 2, total_len),
        struct.pack("<II", len(json_bytes), 0x4E4F534A),
        json_bytes,
    ]
    if bin_padded:
        parts.extend([struct.pack("<II", len(bin_padded), 0x004E4942), bin_padded])
    return b"".join(parts)


def _make_vrm0_glb(title: str = "User VRM0", with_thumb: bool = True) -> bytes:
    gltf: dict[str, Any] = {
        "asset": {"version": "2.0"},
        "extensionsUsed": ["VRM"],
        "extensions": {"VRM": {"meta": {"title": title}}},
    }
    bin_chunk = b""
    if with_thumb:
        img = Image.new("RGBA", (64, 64), (240, 180, 200, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
        gltf["extensions"]["VRM"]["meta"]["texture"] = 0
        gltf["textures"] = [{"source": 0}]
        gltf["images"] = [{"bufferView": 0, "mimeType": "image/png"}]
        gltf["bufferViews"] = [{"buffer": 0, "byteOffset": 0, "byteLength": len(png_bytes)}]
        gltf["buffers"] = [{"byteLength": len(png_bytes)}]
        bin_chunk = png_bytes
    return _build_test_glb(gltf, bin_chunk=bin_chunk)


def _make_vrm1_glb(name: str = "User VRM1", with_thumb: bool = True) -> bytes:
    gltf: dict[str, Any] = {
        "asset": {"version": "2.0"},
        "extensionsUsed": ["VRMC_vrm"],
        "extensions": {"VRMC_vrm": {"specVersion": "1.0", "meta": {"name": name}}},
    }
    if with_thumb:
        img = Image.new("RGB", (80, 120), (150, 200, 245))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        gltf["extensions"]["VRMC_vrm"]["meta"]["thumbnailImage"] = 0
        gltf["images"] = [{"uri": uri}]
    return _build_test_glb(gltf)


def _parse_cli_args(cmd: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {"_exe": cmd[0]}
    i = 1
    while i + 1 < len(cmd):
        parsed[cmd[i]] = cmd[i + 1]
        i += 2
    return parsed


class _MockStagePlayerHandle:
    """In-process mock Unity loopback WebSocket server acting like YousaStage.exe."""

    def __init__(
        self,
        cmd: list[str],
        *,
        qoi_payload: bytes = b"qoif\x00\x00\x00\x01\x00\x00\x00\x01\x04\x00\xfe\x11\x22\x33\xff\x00\x00\x00\x00\x00\x00\x00\x01",
        emit_qoi_on_embedded: bool = True,
        emit_qoi_after_ready: bool = False,
        expected_token_override: Optional[str] = None,
        delay_ready: float = 0.0,
        auto_ack_outfit: bool = True,
        pid: int = 424242,
    ) -> None:
        self.cmd = list(cmd)
        self.args = _parse_cli_args(cmd)
        self.port = int(self.args["--port"])
        self.token = expected_token_override if expected_token_override is not None else self.args["--token"]
        self.qoi_payload = qoi_payload
        self.emit_qoi_on_embedded = emit_qoi_on_embedded
        self.emit_qoi_after_ready = emit_qoi_after_ready
        self.delay_ready = delay_ready
        self.auto_ack_outfit = auto_ack_outfit
        self.pid = pid
        self.returncode: Optional[int] = None
        self.received_messages: list[dict[str, Any]] = []
        self.desktop_pet_received = threading.Event()
        self.rejected_auth_count = 0
        self.authenticated_count = 0
        self._server: Any = None
        self._active_ws: Any = None

    async def start(self) -> None:
        self._server = await websockets.serve(
            self._handle_client,
            "127.0.0.1",
            self.port,
            compression=None,
            ping_interval=None,
        )

    async def _handle_client(self, ws: Any, _path: str = "/stage") -> None:
        self._active_ws = ws
        try:
            raw_auth = await ws.recv()
            auth_msg = json.loads(raw_auth)
            self.received_messages.append(auth_msg)
            if auth_msg.get("type") != "hello_auth" or auth_msg.get("token") != self.token:
                self.rejected_auth_count += 1
                await ws.close(code=1008, reason="invalid token")
                return

            self.authenticated_count += 1
            if self.delay_ready > 0:
                await asyncio.sleep(self.delay_ready)
            await ws.send(json.dumps({"type": "ready", "version": "1.0-mock", "capabilities": ["vrm0"]}))
            if self.emit_qoi_after_ready:
                await ws.send(self.qoi_payload)

            async for raw in ws:
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    self.received_messages.append(msg)
                    msg_type = msg.get("type")
                    if msg_type == "load_outfit":
                        if self.auto_ack_outfit:
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "outfit_loaded",
                                        "outfit_id": msg.get("outfit_id", REFERENCE_OUTFIT),
                                    }
                                )
                            )
                    elif msg_type == "window_mode":
                        if msg.get("mode") == "desktop_pet":
                            self.desktop_pet_received.set()
                        if msg.get("mode") == "embedded" and self.emit_qoi_on_embedded:
                            await ws.send(self.qoi_payload)
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            if self._active_ws is ws:
                self._active_ws = None

    def poll(self) -> Optional[int]:
        return self.returncode

    async def kill_connection(self) -> None:
        self.returncode = 1
        ws = self._active_ws
        if ws is not None:
            await ws.close(code=1011, reason="simulated crash")
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def aclose(self) -> None:
        if self.returncode is None:
            self.returncode = 0
        ws = self._active_ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
            self._active_ws = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


class TestStageModuleContracts(unittest.TestCase):
    def test_legacy_imports_share_the_extracted_implementations(self) -> None:
        self.assertIs(StageFrame, stage_frames.StageFrame)
        self.assertIs(unity_stage_process.StreamView, stage_viewports.StreamView)
        self.assertIs(unity_stage_process.decode_qoi_rgba, qoi_codec.decode_qoi_rgba)
        self.assertIs(stage_protocol.decode_qoi_rgba, qoi_codec.decode_qoi_rgba)
        self.assertIs(stage_protocol.parse_vrm_glb_metadata, vrm_metadata.parse_vrm_glb_metadata)
        self.assertIs(stage_protocol.DEFAULT_OUTFIT_TUNING, vrm_metadata.DEFAULT_OUTFIT_TUNING)
        self.assertIs(stage_protocol.crop_thumbnail_rgba_256, stage_thumbnails.crop_thumbnail_rgba_256)
        self.assertIs(stage_protocol.extract_cropped_thumbnail_png, stage_thumbnails.extract_cropped_thumbnail_png)
        self.assertIs(stage_viewports.compute_locked_16_9_viewport, stage_protocol.compute_locked_16_9_viewport)

    def test_qoi_fallback_preserves_rgba_and_rejects_oversized_frames(self) -> None:
        image = Image.frombytes("RGBA", (2, 1), bytes((2, 4, 6, 0, 8, 10, 12, 254)))
        encoded = encode_qoi_rgba(image)
        self.assertEqual(encoded[:14], b"qoif" + struct.pack(">IIBB", 2, 1, 4, 0))
        with patch.object(qoi_codec, "_native_qoi", None):
            decoded = stage_protocol.decode_qoi_rgba(encoded)
            self.assertEqual(decoded.size, image.size)
            self.assertEqual(decoded.tobytes(), image.tobytes())
            oversized = b"qoif" + struct.pack(">II", 4001, 4000) + encoded[12:]
            with self.assertRaises(ValueError):
                stage_protocol.decode_qoi_rgba(oversized)


class TestUnityStageProcess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Older process and configuration entry points use the installation's declared defaults.
        for module in (stage_protocol, config_manager, config_migrations):
            self.enterContext(patch.multiple(module, DEFAULT_STAGE_OUTFIT_ID=PREFERRED_OUTFIT,
                                             DEFAULT_M1_OUTFIT_ID=REFERENCE_OUTFIT))
        self.enterContext(patch("backend.avatar.unity_stage_process.DEFAULT_M1_OUTFIT_ID", REFERENCE_OUTFIT))
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fake_exe = self.root / ".runtime" / "stage_player" / "YousaStage.exe"
        self.fake_exe.parent.mkdir(parents=True, exist_ok=True)
        self.fake_exe.write_bytes(b"mock-exe")
        self.builtin_stage = self.root / "data" / "stage"
        self.user_stage = self.root / "user_data" / "stage"
        self.audio_dir = self.root / "audio_cache"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.root / "tmp" / "yousa_stage.lock"
        self.handles: list[_MockStagePlayerHandle] = []

    async def asyncTearDown(self) -> None:
        for h in list(self.handles):
            await h.aclose()
        self.temp.cleanup()

    def _build_app(self, proc: UnityStageProcess) -> tuple[FastAPI, StageDirector]:
        async def _forward(frame: dict[str, Any]) -> None:
            await proc.send_command(frame)

        director = StageDirector(self.audio_dir, _forward)

        @asynccontextmanager
        async def _lifespan(app_inst: FastAPI):
            app_inst.state.unity_stage = proc
            app_inst.state.stage_director = director
            try:
                yield
            finally:
                await director.close()
                await proc.close()

        app = FastAPI(lifespan=_lifespan)
        app.include_router(stage_router)
        return app, director

    async def test_error_survives_newer_images_until_push_client_catches_up(self) -> None:
        proc = UnityStageProcess(
            builtin_stage_dir=self.builtin_stage, user_stage_dir=self.user_stage, lock_path=self.lock_path,
        )
        self.addAsyncCleanup(proc.close)
        proc._pending_load_outfit_id = proc.active_outfit_id
        await proc._handle_server_message(json.dumps({"type": "outfit_loaded", "outfit_id": proc.active_outfit_id}))
        event = asyncio.Event()
        proc.watch_push(event)
        self.assertTrue(event.is_set())
        event.clear()
        await proc._handle_server_message('{"type":"error","message":"retry"}')
        await proc._handle_server_message(b"older")
        await proc._handle_server_message(b"newest")
        self.assertTrue(event.is_set())
        self.assertEqual(proc.push_frame_after(0, credit=False), StageFrame(1, error="retry"))
        self.assertIsNone(proc.push_frame_after(1, credit=False))
        self.assertEqual(proc.push_frame_after(1, credit=True), StageFrame(3, qoi=b"newest"))
        self.assertEqual(await proc.next_frame(0), StageFrame(3, qoi=b"newest"))
        proc.unwatch_push(event)
        event.clear()
        await proc._handle_server_message(b"unwatched")
        self.assertFalse(event.is_set())

    async def test_cancelled_first_viewport_rolls_back_subscription_and_allows_retry(self) -> None:
        proc = UnityStageProcess(
            builtin_stage_dir=self.builtin_stage, user_stage_dir=self.user_stage, lock_path=self.lock_path,
        )
        self.addAsyncCleanup(proc.close)
        owner = object()
        sending = asyncio.Event()

        async def blocked_send(payload):
            self.assertEqual(payload["type"], "set_viewport")
            sending.set()
            await asyncio.Future()

        with patch.object(proc, "_send_locked", side_effect=blocked_send):
            first = asyncio.create_task(proc.subscribe_stream(owner, remote=True, remote_hd=True))
            await asyncio.wait_for(sending.wait(), 2)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
        self.assertEqual(proc.stats()["subscribers"], 0)
        await proc.subscribe_stream()

        self.assertEqual(proc.stats()["subscribers"], 1)
        self.assertEqual(proc.stats()["mode"], "embedded")
        self.assertNotIn(owner, proc._viewports._views)
        self.assertEqual(proc._viewports._subscribers.remote, 0)
        self.assertEqual(proc._viewports._subscribers.remote_hd, 0)
        await proc.unsubscribe_stream()
        self.assertEqual(proc.stats()["mode"], "sleep")

    async def test_remote_hd_arbitration_restores_hidden_local_view(self) -> None:
        proc = UnityStageProcess(
            builtin_stage_dir=self.builtin_stage, user_stage_dir=self.user_stage, lock_path=self.lock_path,
        )
        self.addAsyncCleanup(proc.close)
        owner = object()
        await proc.subscribe_stream(owner)
        await proc.set_viewport(1440, "uhd2k", "hidden", owner=owner)
        await proc.subscribe_stream(remote=True)
        self.assertEqual(proc.stats()["activity"], "foreground")
        self.assertEqual(proc.stats()["quality_preset"], "eco30")
        await proc.set_remote_stream_hd(True)
        self.assertEqual(proc.stats()["quality_preset"], "hd60")
        await proc.set_tts_yield(True)
        self.assertEqual(proc.stats()["viewport"]["fps"], 12)
        await proc.set_tts_yield(False)
        self.assertEqual(proc.stats()["viewport"]["fps"], 60)
        await proc.unsubscribe_stream(remote=True, remote_hd=True)
        self.assertEqual(proc.stats()["activity"], "hidden")
        self.assertEqual(proc.stats()["quality_preset"], "uhd2k")
        await proc.unsubscribe_stream(owner)
        self.assertEqual(proc.stats()["subscribers"], 0)

    async def test_auth_token_required_and_qoi_frame_relayed(self) -> None:
        qoi_bytes = b"qoif\x00\x00\x00\x02\x00\x00\x00\x01\x04\x00\xff\x10\x20\x30\x40\x00\x00\x00\x00\x00\x00\x00\x01"

        # Part A: Wrong token is rejected by player and ensure_started returns False cleanly.
        bad_handles: list[_MockStagePlayerHandle] = []

        async def bad_spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(
                cmd,
                qoi_payload=qoi_bytes,
                expected_token_override="different-secret-token",
            )
            await h.start()
            bad_handles.append(h)
            self.handles.append(h)
            return h

        bad_proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=bad_spawn,
            ready_timeout=1.0,
        )
        try:
            self.assertFalse(await bad_proc.ensure_started())
            self.assertEqual(bad_handles[0].rejected_auth_count, 1)
            self.assertEqual(bad_handles[0].authenticated_count, 0)
            self.assertFalse(bad_proc.stats()["running"])
        finally:
            await bad_proc.close()

        # Part B: Valid token authenticates and /api/stage/stream relays exact QOI bytes on "frame".
        good_handles: list[_MockStagePlayerHandle] = []

        async def good_spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd, qoi_payload=qoi_bytes, emit_qoi_on_embedded=True)
            await h.start()
            good_handles.append(h)
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=good_spawn,
        )
        app, director = self._build_app(proc)

        def _run_client() -> tuple[bytes, dict[str, Any]]:
            with TestClient(app, base_url="http://127.0.0.1") as client:
                with client.websocket_connect(
                    "/api/stage/stream",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as ws:
                    ws.send_text("frame")
                    payload = ws.receive_bytes()
                    status = client.get("/api/stage/status").json()
                return payload, status

        try:
            relayed, status = await asyncio.to_thread(_run_client)
            self.assertEqual(relayed, qoi_bytes)
            self.assertTrue(status["available"])
            self.assertTrue(status["running"])
            self.assertEqual(status["active_outfit_id"], REFERENCE_OUTFIT)
            self.assertEqual(len(good_handles), 1)
            self.assertEqual(good_handles[0].authenticated_count, 1)
            msg_types = [m.get("type") for m in good_handles[0].received_messages]
            self.assertEqual(msg_types[0], "hello_auth")
            self.assertIn("load_outfit", msg_types)
        finally:
            await director.close()
            await proc.close()

    async def test_cross_origin_ws_rejected_1008(self) -> None:
        spawn_calls = 0

        async def fail_if_spawned(cmd: list[str]) -> _MockStagePlayerHandle:
            nonlocal spawn_calls
            spawn_calls += 1
            h = _MockStagePlayerHandle(cmd)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=fail_if_spawned,
        )
        app, director = self._build_app(proc)

        def _exercise_rejected_ws() -> list[tuple[str, int]]:
            results: list[tuple[str, int]] = []
            with TestClient(app, base_url="http://127.0.0.1") as client:
                for path in ("/api/stage/ws", "/api/stage/stream"):
                    for headers in (
                        {"host": "127.0.0.1", "origin": "http://evil.example"},
                        {"host": "evil.example", "origin": "http://evil.example"},
                        {"host": "127.0.0.1:18791", "origin": "null"},
                        {"host": "127.0.0.1/evil", "origin": "http://127.0.0.1"},
                        {"host": "evil@127.0.0.1", "origin": "http://127.0.0.1"},
                    ):
                        with self.assertRaises(WebSocketDisconnect) as ctx:
                            with client.websocket_connect(path, headers=headers):
                                pass
                        results.append((path, ctx.exception.code))
            return results

        try:
            closed = await asyncio.to_thread(_exercise_rejected_ws)
            self.assertEqual(len(closed), 10)
            for path, code in closed:
                self.assertEqual(code, 1008, f"Expected 1008 for {path}")
            self.assertEqual(spawn_calls, 0)
            self.assertFalse(director.has_active_viewers())
        finally:
            await director.close()
            await proc.close()

    async def test_concurrent_ensure_started_spawns_single_process(self) -> None:
        spawn_calls = 0

        async def slow_spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            nonlocal spawn_calls
            spawn_calls += 1
            h = _MockStagePlayerHandle(cmd, delay_ready=0.08)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=slow_spawn,
        )
        try:
            results = await asyncio.gather(
                proc.ensure_started(),
                proc.ensure_started(),
                proc.ensure_started(),
            )
            self.assertEqual(results, [True, True, True])
            self.assertEqual(spawn_calls, 1)
            self.assertTrue(self.lock_path.is_file())
            lock_data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            self.assertEqual(lock_data["pid"], self.handles[0].pid)
            proc.request_shutdown()
            self.assertFalse(await proc.ensure_started())
            self.assertIsNone(self.handles[0].poll())
            self.assertTrue(self.lock_path.exists())
        finally:
            await proc.close()
        self.assertEqual(self.handles[0].poll(), 0)
        self.assertFalse(self.lock_path.exists())

    async def test_cold_player_waits_for_listener_before_opening_a_websocket(self) -> None:
        player = SimpleNamespace(pid=424242, aclose=AsyncMock())
        connected = asyncio.Event()

        async def connect(*args, **kwargs):
            connected.set()
            await asyncio.Event().wait()

        module = "backend.avatar.unity_stage_process."
        with patch(module + "_default_spawn", return_value=player), \
                patch(module + "windows_port_idle", side_effect=[True, True, False]) as idle, \
                patch(module + "websockets.connect", new=connect):
            proc = UnityStageProcess(
                exe_resolver=lambda: self.fake_exe,
                builtin_stage_dir=self.builtin_stage,
                user_stage_dir=self.user_stage,
                lock_path=self.lock_path,
            )
            starting = asyncio.create_task(proc.ensure_started())
            try:
                await asyncio.wait_for(connected.wait(), 1)
                self.assertEqual(idle.call_count, 3)
            finally:
                await proc.close()
                self.assertFalse(await starting)
            player.aclose.assert_awaited_once()

    async def test_shutdown_interrupts_stage_start_and_reaps_only_owned_player(self) -> None:
        for phase in ("connect", "ready"):
            with self.subTest(phase=phase):
                waiting = asyncio.Event()

                async def blocked(*args, **kwargs):
                    waiting.set()
                    await asyncio.Event().wait()

                ws = SimpleNamespace(send=AsyncMock(), recv=blocked, close=AsyncMock())
                player = SimpleNamespace(pid=424242, aclose=AsyncMock())
                spawn = AsyncMock(return_value=player)
                proc = UnityStageProcess(
                    exe_resolver=lambda: self.fake_exe,
                    builtin_stage_dir=self.builtin_stage,
                    user_stage_dir=self.user_stage,
                    lock_path=self.lock_path,
                    spawn_fn=spawn,
                )
                with patch("backend.avatar.unity_stage_process.websockets.connect",
                           new=blocked if phase == "connect" else AsyncMock(return_value=ws)):
                    first = asyncio.create_task(proc.ensure_started())
                    second = asyncio.create_task(proc.ensure_started())
                    try:
                        await asyncio.wait_for(waiting.wait(), 1)
                        self.assertTrue(self.lock_path.exists())
                        if phase == "connect":
                            # The HTTP shutdown hook must free WS handlers before ASGI lifespan close.
                            proc.request_shutdown()
                            proc.request_shutdown()
                        else:
                            await asyncio.wait_for(proc.close(), 0.5)
                        results = await asyncio.wait_for(asyncio.gather(first, second), 0.5)
                        self.assertEqual(results, [False, False])
                        self.assertFalse(await proc.ensure_started())
                    finally:
                        for task in (first, second):
                            task.cancel()
                        await asyncio.gather(first, second, return_exceptions=True)
                        await proc.close()
                spawn.assert_awaited_once()
                player.aclose.assert_awaited_once()
                if phase == "ready":
                    ws.close.assert_awaited_once()
                self.assertFalse(self.lock_path.exists())

    async def test_sleep_gate_toggles_on_stream_subscribers(self) -> None:
        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd, emit_qoi_on_embedded=False)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            handle = self.handles[0]

            await proc.subscribe_stream()
            modes: list[str] = []
            for _ in range(50):
                modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
                if modes:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(modes, ["embedded"])

            await proc.subscribe_stream()
            await proc.unsubscribe_stream()
            await asyncio.sleep(0.05)
            modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
            self.assertEqual(modes, ["embedded"])

            await proc.unsubscribe_stream()
            for _ in range(50):
                modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
                if len(modes) >= 2:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(modes, ["embedded", "sleep"])
        finally:
            await proc.close()

    async def test_crash_backoff_restarts_up_to_three_times(self) -> None:
        spawn_count = 0

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            nonlocal spawn_count
            spawn_count += 1
            h = _MockStagePlayerHandle(cmd, pid=10000 + spawn_count)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
            backoff_delays=(0.02, 0.02, 0.02),
            max_restarts=3,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            self.assertEqual(spawn_count, 1)

            # Simulate initial process + all 3 restarted processes crashing.
            for expected_spawn in range(1, 5):
                for _ in range(50):
                    if len(self.handles) >= expected_spawn and proc.stats()["running"]:
                        break
                    await asyncio.sleep(0.02)
                await self.handles[expected_spawn - 1].kill_connection()
                await asyncio.sleep(0.06)

            for _ in range(50):
                st = proc.stats()
                if st.get("restarts_exhausted"):
                    break
                await asyncio.sleep(0.02)

            st = proc.stats()
            self.assertEqual(spawn_count, 4)  # 1 initial + 3 bounded restarts
            self.assertEqual(st["restarts"], 3)
            self.assertTrue(st["restarts_exhausted"])
            self.assertFalse(st["running"])
            self.assertTrue(st["error"])

            err_frame = await proc.next_frame(0, timeout=0.2)
            self.assertIsInstance(err_frame, StageFrame)
            self.assertEqual(err_frame.qoi, b"")
            self.assertTrue(err_frame.error)
        finally:
            await proc.close()

    async def test_ensure_started_resyncs_window_mode_after_restarts_exhausted(self) -> None:
        qoi_bytes = b"qoif\x00\x00\x00\x01\x00\x00\x00\x01\x04\x00\xfe\x12\x34\x56\xff\x00\x00\x00\x00\x00\x00\x00\x01"
        spawn_count = 0

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            nonlocal spawn_count
            spawn_count += 1
            h = _MockStagePlayerHandle(cmd, qoi_payload=qoi_bytes, emit_qoi_on_embedded=True, pid=20000 + spawn_count)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
            backoff_delays=(0.01,),
            max_restarts=1,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            await proc.subscribe_stream()
            first_frame = await proc.next_frame(0, timeout=0.5)
            self.assertEqual(first_frame.qoi, qoi_bytes)

            # Crash initial process and the 1 automatic restart to exhaust crash backoff.
            for expected_spawn in (1, 2):
                for _ in range(50):
                    if len(self.handles) >= expected_spawn and proc.stats()["running"]:
                        break
                    await asyncio.sleep(0.01)
                await self.handles[expected_spawn - 1].kill_connection()
                await asyncio.sleep(0.04)

            for _ in range(50):
                if proc.stats().get("restarts_exhausted"):
                    break
                await asyncio.sleep(0.01)

            st = proc.stats()
            self.assertTrue(st["restarts_exhausted"])
            self.assertFalse(st["running"])
            self.assertEqual(st["subscribers"], 1)

            # While cooldown (<10s) is active, ensure_started stays False; after cooldown, relaunch must re-sync window_mode.
            self.assertFalse(await proc.ensure_started())
            proc._exhausted_at -= 11.0
            seq_before_relaunch = proc._latest_frame.sequence
            self.assertTrue(await proc.ensure_started())
            self.assertEqual(spawn_count, 3)

            relaunched = self.handles[2]
            modes: list[dict[str, Any]] = []
            for _ in range(50):
                modes = [m for m in relaunched.received_messages if m.get("type") == "window_mode"]
                if modes:
                    break
                await asyncio.sleep(0.01)

            self.assertEqual([m.get("mode") for m in modes], ["embedded"])
            resumed_frame = await proc.next_frame(seq_before_relaunch, timeout=0.5)
            self.assertEqual(resumed_frame.qoi, qoi_bytes)

            # Also verify desktop_pet + spout_enabled re-syncs through ensure_started() after exhaustion.
            await proc.unsubscribe_stream()
            await proc.set_window_mode("desktop_pet", spout_enabled=True)
            await proc._terminate_proc()
            proc._restarts_exhausted = True
            proc._exhausted_at = time.monotonic() - 11.0
            self.assertTrue(await proc.ensure_started())
            pet_handle = self.handles[3]
            pet_modes: list[dict[str, Any]] = []
            for _ in range(50):
                pet_modes = [m for m in pet_handle.received_messages if m.get("type") == "window_mode"]
                if pet_modes:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(pet_modes), 1)
            self.assertEqual(pet_modes[0].get("mode"), "desktop_pet")
            self.assertIs(pet_modes[0].get("spout_enabled"), True)
        finally:
            await proc.close()

    def test_retired_adapter_config_migration(self) -> None:
        from backend.avatar.base import get_registered_avatar_adapters

        adapters = {item["id"] for item in get_registered_avatar_adapters()}
        self.assertTrue({"portrait_2d", UNITY_STAGE_ADAPTER} <= adapters)
        self.assertFalse({"mmd_3d", "warudo_spout"} & adapters)
        cfg_path = self.root / "legacy.json"
        outfit_dir = self.root / "builtin" / PREFERRED_OUTFIT
        outfit_dir.mkdir(parents=True, exist_ok=True)
        (outfit_dir / "outfit.json").touch()
        for legacy in ("warudo_spout", "mmd_3d"):
            for player in (self.fake_exe, None):
                with self.subTest(legacy=legacy, player=player), patch.object(
                    config_manager, "resolve_stage_player_exe", return_value=player
                ), patch.object(config_manager, "BUILTIN_STAGE_OUTFITS_DIR", outfit_dir.parent):
                    doc = {"version": 4, "theme_settings": {"avatar_adapter_id": legacy,
                           "avatar_manifest_id": "retired", "unity_stage_migrated": True}}
                    cfg_path.write_text(json.dumps(doc), encoding="utf-8")
                    expected = (UNITY_STAGE_ADAPTER, PREFERRED_OUTFIT) if player else (
                        "portrait_2d", "built_in_portrait_2d")
                    for config in (config_manager.migrate_and_save_config(cfg_path),
                                   config_manager.save_user_config(doc, cfg_path),
                                   config_manager.load_user_config(cfg_path)):
                        theme = config["theme_settings"]
                        self.assertEqual((theme["avatar_adapter_id"], theme["avatar_manifest_id"]), expected)
                    if player:
                        with patch.object(config_manager, "BUILTIN_STAGE_OUTFITS_DIR", self.root / "empty"):
                            migrated, _ = config_manager._migrate_in_memory(doc)
                            self.assertEqual(migrated["theme_settings"]["avatar_manifest_id"], REFERENCE_OUTFIT)

    async def test_utf8_cli_args_passed_for_chinese_space_paths(self) -> None:
        zh_base = self.root / "酒馆便携版 空格"
        zh_builtin = zh_base / "data" / "stage"
        zh_user = zh_base / "user_data" / "stage"
        zh_lock = zh_base / "tmp" / "yousa_stage.lock"
        zh_exe = zh_base / ".runtime" / "stage_player" / "YousaStage.exe"
        zh_exe.parent.mkdir(parents=True, exist_ok=True)
        zh_exe.write_bytes(b"exe")
        captured_cmds: list[list[str]] = []

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            captured_cmds.append(list(cmd))
            h = _MockStagePlayerHandle(cmd)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: zh_exe,
            builtin_stage_dir=zh_builtin,
            user_stage_dir=zh_user,
            lock_path=zh_lock,
            spawn_fn=spawn,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            self.assertEqual(len(captured_cmds), 1)
            args = _parse_cli_args(captured_cmds[0])
            self.assertEqual(args["_exe"], str(zh_exe))
            self.assertEqual(args["--builtin-stage"], str(zh_builtin))
            self.assertEqual(args["--user-stage"], str(zh_user))
            self.assertEqual(args["--parent-pid"], str(os.getpid()))
            self.assertTrue(int(args["--port"]) > 0)
            self.assertTrue(len(args["--token"]) >= 32)
        finally:
            await proc.close()

    async def test_ws_bridge_and_avatars_listing(self) -> None:
        from backend.services.runtime import stage_for_pack

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        app, director = self._build_app(proc)

        def _exercise_ws() -> tuple[dict[str, Any], dict[str, Any]]:
            with TestClient(app, base_url="http://127.0.0.1") as client:
                # Status before any WS connection: strict lazy start (running=False)
                pre_status = client.get("/api/stage/status").json()
                with client.websocket_connect(
                    "/api/stage/ws",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as ws:
                    ws.send_json({"type": "presence", "state": "idle", "surface": "chat", "visible": True})
                    ws.send_json({"type": "interaction", "kind": "pet", "x": 0.1, "y": 0.2, "zone": "head", "phase": "tap"})
                    reaction = ws.receive_json()
                    ws.send_json({"type": "pointer_3d", "nx": 0.25, "ny": -0.1, "phase": "hover", "active": True})
                    ws.send_json({"type": "set_tuning", "brightness": 0.96, "fov": 28.0})
                    ws.send_json({"type": "load_outfit", "outfit_id": REFERENCE_OUTFIT, "path": "C:/evil/override.vrm"})
                    ws.send_json({"type": "window_mode", "mode": "desktop_pet", "spout_enabled": False})
                    # Closing TestClient can cancel the bridge before the mock player reads the frame.
                    self.assertTrue(self.handles[0].desktop_pet_received.wait(timeout=3))
                    ws.send_json({"type": "hide"})
                # Out-of-bounds pointer_3d closes cleanly with 1003 instead of reaching player.
                with client.websocket_connect(
                    "/api/stage/ws",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as bad_ws:
                    bad_ws.send_json({"type": "pointer_3d", "nx": 2.5, "ny": 0.0, "phase": "hover", "active": True})
                    with self.assertRaises(WebSocketDisconnect) as bad_ctx:
                        bad_ws.receive_text()
                    self.assertEqual(bad_ctx.exception.code, 1003)
                return pre_status, reaction

        try:
            pre_status, reaction = await asyncio.to_thread(_exercise_ws)
            self.assertFalse(pre_status["running"])
            self.assertEqual(reaction["type"], "reaction")
            self.assertTrue(reaction["accepted"])
            self.assertEqual(len(self.handles), 1)
            msgs = self.handles[0].received_messages
            self.assertTrue(any(m.get("type") == "pointer_3d" and m.get("nx") == 0.25 for m in msgs))
            self.assertTrue(any(m.get("type") == "set_tuning" and m.get("brightness") == 0.96 for m in msgs))
            self.assertTrue(any(m.get("type") == "window_mode" and m.get("mode") == "desktop_pet" for m in msgs))
            # Client-supplied arbitrary filesystem path must NOT be forwarded verbatim.
            load_msgs = [m for m in msgs if m.get("type") == "load_outfit"]
            self.assertTrue(load_msgs)
            self.assertFalse(any(m.get("path") == "C:/evil/override.vrm" for m in load_msgs))
        finally:
            await director.close()
            await proc.close()

        # Check /api/avatars exposure when player exe exists vs absent
        app_avatars = FastAPI()
        pack = self._make_pack_with_outfits()
        app_avatars.state.rt = SimpleNamespace(active_pack=pack)
        app_avatars.state.unity_stage = stage_for_pack(pack)
        app_avatars.include_router(themes_routes.router)
        with TestClient(app_avatars) as client:
            with patch("backend.avatar.base.resolve_stage_player_exe", return_value=None), patch.object(
                themes_routes, "resolve_stage_player_exe", return_value=None
            ):
                res_off = client.get("/api/avatars").json()
                adapter_off = next(a for a in res_off["adapters"] if a["id"] == UNITY_STAGE_ADAPTER)
                self.assertFalse(adapter_off["enabled"])
                self.assertFalse(adapter_off["ready"])
                m1_off = next(m for m in res_off["manifests"] if m["id"] == REFERENCE_OUTFIT)
                self.assertEqual(m1_off["adapter_id"], UNITY_STAGE_ADAPTER)
                self.assertFalse(m1_off["available"])
                self.assertFalse(m1_off["recommended"])
                cat_off = next(m for m in res_off["manifests"] if m["id"] == PREFERRED_OUTFIT)
                self.assertFalse(cat_off["available"])
                self.assertFalse(cat_off["recommended"])

            with patch("backend.avatar.base.resolve_stage_player_exe", return_value=self.fake_exe), patch.object(
                themes_routes, "resolve_stage_player_exe", return_value=self.fake_exe
            ):
                res_on = client.get("/api/avatars").json()
                adapter_on = next(a for a in res_on["adapters"] if a["id"] == UNITY_STAGE_ADAPTER)
                self.assertTrue(adapter_on["enabled"])
                self.assertTrue(adapter_on["ready"])
                cat_on = next(m for m in res_on["manifests"] if m["id"] == PREFERRED_OUTFIT)
                self.assertEqual(cat_on["adapter_id"], UNITY_STAGE_ADAPTER)
                self.assertTrue(cat_on["available"])
                self.assertTrue(cat_on["recommended"])
                for field in ("thumb_url", "source", "body_type", "default_stance", "has_override", "default_tuning", "tuning"):
                    self.assertIn(field, cat_on)
                m1_on = next(m for m in res_on["manifests"] if m["id"] == REFERENCE_OUTFIT)
                self.assertTrue(m1_on["available"])
                self.assertFalse(m1_on["recommended"])

            # The reference outfit is recommended when the preferred outfit is missing.
            fallback_builtin = self.root / "fallback_builtin" / "outfits"
            m1_dir = fallback_builtin / REFERENCE_OUTFIT
            m1_dir.mkdir(parents=True, exist_ok=True)
            (m1_dir / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": REFERENCE_OUTFIT,
                        "name": "M1 Fallback",
                        "format": "vrm",
                        "asset_file": "model.vrm",
                    }
                ),
                encoding="utf-8",
            )
            (m1_dir / "model.vrm").write_bytes(_make_vrm0_glb(with_thumb=False))
            with (
                patch("backend.avatar.base.resolve_stage_player_exe", return_value=self.fake_exe),
                patch.object(themes_routes, "resolve_stage_player_exe", return_value=self.fake_exe),
                patch.object(app_avatars.state, "unity_stage", UnityStageProcess(
                    builtin_outfits_dir=fallback_builtin, user_outfits_dir=self.root / "empty_user_outfits",
                    preferred_id=pack.default_stage_outfit_id)),
            ):
                res_fb = client.get("/api/avatars").json()
                m1_fb = next(m for m in res_fb["manifests"] if m["id"] == REFERENCE_OUTFIT)
                self.assertTrue(m1_fb["recommended"])

    def test_create_app_lifespan_strict_lazy_start_and_stage_routes_mounted(self) -> None:
        if __name__ != "__main__":
            # Discovery may already have imported the backend with another profile.
            _run_isolated(f"{type(self).__name__}.{self._testMethodName}").check_returncode()
            return
        from backend.core.paths import USER_DATA_DIR
        self.assertEqual(USER_DATA_DIR.resolve(), profile)
        from backend.main import create_app

        pack = self._make_pack_with_outfits()
        tmp_db = self.root / "test_lazy_lifespan.db"
        tmp_cfg = self.root / "test_config.json"
        with (
            patch("backend.services.runtime.resolve_active_character_pack", return_value=pack),
            patch("backend.avatar.unity_stage_process._default_spawn") as mock_spawn,
            patch("backend.main.migrate_and_save_config", lambda: config_manager.migrate_and_save_config(tmp_cfg)),
            patch("backend.main.OnnxEmbeddingProvider") as mock_emb,
        ):
            mock_emb.return_value.is_ready.return_value = False
            app = create_app(init_tts=False, db_path=tmp_db)
            with TestClient(app, base_url="http://127.0.0.1") as client:
                status = client.get("/api/stage/status").json()
                outfits = client.get("/api/stage/outfits").json()
                self.assertFalse(status["running"])
                self.assertIn("mode", status)
                self.assertEqual(status["active_outfit_id"], PREFERRED_OUTFIT)
                self.assertIn("director", status)
                self.assertEqual(outfits["outfits"][0]["id"], PREFERRED_OUTFIT)
                self.assertTrue(outfits["outfits"][0]["recommended"])
                self.assertEqual(outfits["outfits"][-1]["id"], REFERENCE_OUTFIT)
            mock_spawn.assert_not_called()

    async def test_stream_returns_immediate_error_without_subscribing_when_start_fails(self) -> None:
        proc = UnityStageProcess(
            exe_resolver=lambda: None,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
        )
        app, _director = self._build_app(proc)

        def _poll_missing_player() -> tuple[list[dict[str, Any]], float]:
            msgs: list[dict[str, Any]] = []
            with TestClient(app, base_url="http://127.0.0.1") as client:
                with client.websocket_connect(
                    "/api/stage/stream",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as ws:
                    t0 = time.monotonic()
                    ws.send_text("frame")
                    msgs.append(ws.receive_json())
                    ws.send_text("frame")
                    msgs.append(ws.receive_json())
                    elapsed = time.monotonic() - t0
            return msgs, elapsed

        msgs, elapsed = await asyncio.to_thread(_poll_missing_player)
        self.assertEqual(len(msgs), 2)
        for msg in msgs:
            self.assertTrue(msg.get("error"))
        self.assertLess(elapsed, 0.5)
        st = proc.stats()
        self.assertEqual(st["subscribers"], 0)
        self.assertEqual(st["mode"], "sleep")

    async def test_concurrent_stream_subscriptions_under_send_lock_contention(self) -> None:
        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd, emit_qoi_on_embedded=False)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            handle = self.handles[0]

            # Wrap ws.send to inject an explicit gate + async yield inside _send_lock
            # so we verify state does not mutate ahead of _send_lock and wire order stays consistent.
            orig_send = proc._ws.send
            gate = asyncio.Event()
            gate.set()

            async def yielding_send(data: Any) -> Any:
                await gate.wait()
                await asyncio.sleep(0.005)
                return await orig_send(data)

            proc._ws.send = yielding_send

            gate.clear()
            blocker = asyncio.create_task(proc.send_command({"type": "pose_frame", "t": 0.0}))
            await asyncio.sleep(0.01)
            sub_task = asyncio.create_task(proc.subscribe_stream())
            await asyncio.sleep(0.01)
            # Must NOT mutate _subscribers or _mode before acquiring _send_lock.
            self.assertEqual(proc.stats()["subscribers"], 0)
            self.assertEqual(proc.stats()["mode"], "sleep")
            gate.set()
            await asyncio.gather(blocker, sub_task)
            self.assertEqual(proc.stats()["subscribers"], 1)
            self.assertEqual(proc.stats()["mode"], "embedded")

            async def spam_poses() -> None:
                for i in range(12):
                    await proc.send_command({"type": "pose_frame", "t": float(i)})

            # Test ending with subscribers > 0 (net 1 subscriber).
            pose_task = asyncio.create_task(spam_poses())
            await asyncio.gather(
                proc.unsubscribe_stream(),
                proc.subscribe_stream(),
                proc.unsubscribe_stream(),
                proc.subscribe_stream(),
            )
            await pose_task

            for _ in range(50):
                modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
                if modes and modes[-1] == "embedded":
                    break
                await asyncio.sleep(0.01)

            self.assertEqual(proc.stats()["subscribers"], 1)
            self.assertEqual(proc.stats()["mode"], "embedded")
            modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
            self.assertTrue(modes)
            self.assertEqual(modes[-1], "embedded")

            # Now test ending with subscribers == 0 under contention.
            pose_task2 = asyncio.create_task(spam_poses())
            await asyncio.gather(
                proc.subscribe_stream(),
                proc.unsubscribe_stream(),
                proc.unsubscribe_stream(),
            )
            await pose_task2

            for _ in range(50):
                modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
                if modes and modes[-1] == "sleep":
                    break
                await asyncio.sleep(0.01)

            self.assertEqual(proc.stats()["subscribers"], 0)
            self.assertEqual(proc.stats()["mode"], "sleep")
            modes = [m["mode"] for m in handle.received_messages if m.get("type") == "window_mode"]
            self.assertEqual(modes[-1], "sleep")

            # allow_nan=False rejects NaN payloads cleanly without crashing or emitting NaN.
            self.assertFalse(await proc.send_command({"type": "pointer_3d", "nx": float("nan"), "ny": 0.0}))
        finally:
            await proc.close()

    async def test_close_reaps_process_after_kill_before_removing_lockfile(self) -> None:
        events: list[tuple[Any, ...]] = []
        lock_path = self.lock_path

        class _FakeTimeoutPopen:
            def __init__(self) -> None:
                self.pid = 99999
                self.returncode: Optional[int] = None
                self._wait_calls = 0

            def terminate(self) -> None:
                events.append(("terminate", lock_path.exists()))

            def poll(self) -> Optional[int]:
                return self.returncode

            def wait(self, timeout: Optional[float] = None) -> int:
                events.append(("wait", timeout, lock_path.exists()))
                self._wait_calls += 1
                if self._wait_calls == 1:
                    raise subprocess.TimeoutExpired(cmd=["YousaStage.exe"], timeout=timeout or 0.0)
                self.returncode = -9
                return -9

            def kill(self) -> None:
                events.append(("kill", lock_path.exists()))

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=lock_path,
        )
        fake_proc = _FakeTimeoutPopen()
        proc._proc = fake_proc
        proc._child_pid = fake_proc.pid
        proc._write_lockfile(fake_proc.pid, 55555)
        self.assertTrue(lock_path.exists())

        await proc.close()

        self.assertFalse(lock_path.exists())
        self.assertEqual(fake_proc.poll(), -9)
        self.assertEqual(
            events,
            [
                ("terminate", True),
                ("wait", 2.0, True),
                ("kill", True),
                ("wait", 2.0, True),
            ],
        )

    async def test_relaunch_clears_stale_error_frame_and_resets_restart_count_on_qoi(self) -> None:
        qoi_bytes = b"qoif\x00\x00\x00\x01\x00\x00\x00\x01\x04\x00\xfe\x12\x34\x56\xff\x00\x00\x00\x00\x00\x00\x00\x01"

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd, qoi_payload=qoi_bytes, emit_qoi_on_embedded=False)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
            backoff_delays=(0.01,),
            max_restarts=1,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            for expected in (1, 2):
                for _ in range(50):
                    if len(self.handles) >= expected and proc.stats()["running"]:
                        break
                    await asyncio.sleep(0.01)
                await self.handles[expected - 1].kill_connection()
                await asyncio.sleep(0.04)

            for _ in range(50):
                if proc.stats().get("restarts_exhausted"):
                    break
                await asyncio.sleep(0.01)

            self.assertTrue(proc.stats()["restarts_exhausted"])
            proc._exhausted_at -= 11.0
            proc._restarts_exhausted = False
            proc._restart_count = 1
            self.assertTrue(await proc.ensure_started())
            self.assertEqual(proc._latest_frame.error, "")
            self.assertEqual(proc._latest_frame.qoi, b"")

            # next_frame(0) must NOT see the stale error frame from before relaunch.
            waiting = await proc.next_frame(0, timeout=0.08)
            self.assertEqual(waiting.qoi, b"")

            # Receiving a valid non-empty QOI frame resets _restart_count to 0.
            await self.handles[-1]._active_ws.send(qoi_bytes)
            good = await proc.next_frame(0, timeout=0.5)
            self.assertEqual(good.qoi, qoi_bytes)
            self.assertEqual(proc.stats()["restarts"], 0)

            # _send_locked must not mutate state on NaN payload or unknown outfit without path.
            self.assertFalse(await proc.send_command({"type": "window_mode", "mode": "desktop_pet", "spout_enabled": True, "bad": float("nan")}))
            self.assertEqual(proc.stats()["mode"], "sleep")
            self.assertFalse(proc.stats()["spout_enabled"])
            prev_outfit = proc.stats()["active_outfit_id"]
            await proc.send_command({"type": "load_outfit", "outfit_id": "nonexistent_outfit"})
            self.assertEqual(proc.stats()["active_outfit_id"], prev_outfit)
        finally:
            await proc.close()

    async def test_ws_rejects_binary_frames_nested_nan_and_malformed_vram_budget(self) -> None:
        from backend.services.runtime import stage_for_pack

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        app, director = self._build_app(proc)

        def _exercise_rejections() -> list[int]:
            codes: list[int] = []
            with TestClient(app, base_url="http://127.0.0.1") as client:
                for path in ("/api/stage/ws", "/api/stage/stream"):
                    with client.websocket_connect(
                        path,
                        headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                    ) as ws:
                        ws.send_bytes(b"\x01\x02\x03")
                        with self.assertRaises(WebSocketDisconnect) as ctx:
                            ws.receive_text()
                        codes.append(ctx.exception.code)

                with client.websocket_connect(
                    "/api/stage/ws",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as ws:
                    ws.send_text('{"type": "set_tuning", "cam_pos": [0.0, NaN, 1.0]}')
                    with self.assertRaises(WebSocketDisconnect) as ctx:
                        ws.receive_text()
                    codes.append(ctx.exception.code)
            return codes

        try:
            codes = await asyncio.to_thread(_exercise_rejections)
            self.assertEqual(codes, [1003, 1003, 1003])
        finally:
            await director.close()
            await proc.close()

        # Malformed vram_budget_mb must return None cleanly instead of HTTP 500.
        app_avatars = FastAPI()
        pack = self._make_pack_with_outfits()
        app_avatars.state.rt = SimpleNamespace(active_pack=pack)
        app_avatars.state.unity_stage = stage_for_pack(pack)
        app_avatars.include_router(themes_routes.router)
        fake_outfits = [
            {
                "id": "bad_vram_outfit",
                "name": "Bad VRAM",
                "asset_path": str(self.fake_exe),
                "source": "user",
                "vram_budget_mb": "550mb",
            }
        ]
        with TestClient(app_avatars) as client:
            with (
                patch.object(themes_routes, "resolve_stage_player_exe", return_value=self.fake_exe),
                patch.object(app_avatars.state.unity_stage, "list_outfits", return_value=fake_outfits),
            ):
                resp = client.get("/api/avatars")
                self.assertEqual(resp.status_code, 200)
                item = next(m for m in resp.json()["manifests"] if m["id"] == "bad_vram_outfit")
                self.assertIsNone(item["vram_budget_mb"])

    def _make_pack_with_outfits(self):
        template = resolve_active_character_pack({"active_character_id": "_template"})
        directory = self.root / "sample_pack"
        shutil.copytree(template.pack_root, directory)
        pack = replace(template, id="sample_pack", pack_root=directory, app_root=self.root,
                       default_stage_outfit_id=PREFERRED_OUTFIT, reference_stage_outfit_id=REFERENCE_OUTFIT)
        outfits = directory / pack.stage_outfits_dir
        self._seed_outfit(outfits, PREFERRED_OUTFIT, fmt="yousapack", with_thumb=True)
        self._seed_outfit(outfits, REFERENCE_OUTFIT, fmt="vrm", with_thumb=True)
        return pack

    def _seed_outfit(
        self,
        root_outfits_dir: Path,
        outfit_id: str,
        *,
        name: str = "Test Outfit",
        series: str = "custom",
        fmt: str = "vrm",
        asset_bytes: Optional[bytes] = None,
        with_thumb: bool = False,
        tuning: Optional[dict[str, Any]] = None,
    ) -> Path:
        outfit_dir = root_outfits_dir / outfit_id
        outfit_dir.mkdir(parents=True, exist_ok=True)
        asset_name = "model.yousapack" if fmt == "yousapack" else "model.vrm"
        (outfit_dir / asset_name).write_bytes(asset_bytes or _make_vrm0_glb(title=name, with_thumb=False))
        if with_thumb:
            buf = io.BytesIO()
            Image.new("RGBA", (256, 256), (220, 160, 180, 255)).save(buf, format="PNG")
            (outfit_dir / "thumb.png").write_bytes(buf.getvalue())
        manifest = {
            "id": outfit_id,
            "name": name,
            "series": series,
            "format": fmt,
            "body_type": "standard",
            "default_stance": "seated",
            "arm_scale": 1.0,
            "asset_file": asset_name,
            "morph_map": {},
            "tuning": tuning if tuning is not None else {"camera_preset": "stream_bust"},
        }
        (outfit_dir / "outfit.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return outfit_dir

    async def test_pack_wardrobe_roundtrip_and_legacy_reset(self):
        flat = self.user_stage / "outfits"
        legacy_file = self.user_stage / "outfit_overrides.json"
        self._seed_outfit(flat, "shared", name="old")
        stage_protocol.patch_outfit_override(legacy_file, "shared", {"zoom_scale": 1.2})
        def stage(pack_id, legacy=False):
            return UnityStageProcess(builtin_outfits_dir=self.builtin_stage / pack_id,
                                     user_outfits_dir=flat / pack_id, preferred_id="",
                                     overrides_file=self.user_stage / pack_id / "outfit_overrides.json",
                                     legacy_user_dir=flat if legacy else None,
                                     legacy_overrides=legacy_file if legacy else None)
        first = stage("first", True)
        second = stage("second")
        app, director = self._build_app(first)
        endpoint = "/api/stage/outfits/shared/overrides"
        with TestClient(app, base_url="http://127.0.0.1") as client:
            updated = client.patch(endpoint, json={"physics_mode": "lite"}).json()["outfit"]
            self.assertEqual(updated["tuning"]["zoom_scale"], 1.2)
            app.state.unity_stage = second
            self.assertEqual(client.get("/api/stage/status").json()["active_outfit_id"], "")
            self.assertEqual(client.get("/api/stage/outfits").json()["outfits"], [])
            self._seed_outfit(flat / "second", "shared", name="second")
            updated = client.patch(endpoint, json={"zoom_scale": 1.5}).json()["outfit"]
            self.assertEqual(updated["name"], "second")
            app.state.rt = SimpleNamespace(active_pack=SimpleNamespace(id="second"))
            self.assertEqual(client.patch(endpoint + "?pack=first", json={"offset_x_pct": 13}).status_code, 409)
            self.assertEqual(client.delete(endpoint + "?pack=first").status_code, 409)
            app.state.unity_stage = stage("first", True)
            restored = client.get("/api/stage/outfits").json()["outfits"][0]
            self.assertEqual(restored["tuning"]["zoom_scale"], 1.2)
            self.assertEqual(restored["tuning"]["physics_mode"], "lite")
            self.assertFalse(client.delete(endpoint).json()["outfit"]["has_override"])
            self.assertTrue(client.delete("/api/stage/outfits/shared").is_success)
            self.assertFalse((flat / "shared").exists())
            app.state.unity_stage = second
            self.assertEqual(client.get("/api/stage/outfits").json()["outfits"][0]["tuning"]["zoom_scale"], 1.5)
        await second.close()

    async def test_upload_vrm_security_and_validation(self) -> None:
        self._seed_outfit(self.builtin_stage / "outfits", PREFERRED_OUTFIT, name="首选示例服装", fmt="yousapack", with_thumb=True)
        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
        )
        app, director = self._build_app(proc)
        vrm0_bytes = _make_vrm0_glb("上传VRM0", with_thumb=True)
        vrm1_bytes = _make_vrm1_glb("上传VRM1", with_thumb=True)
        vrm0_nothumb = _make_vrm0_glb("无图VRM", with_thumb=False)
        plain_glb = _build_test_glb({"asset": {"version": "2.0"}, "scenes": [{"nodes": []}]})

        def _run_requests() -> None:
            with TestClient(app, base_url="http://127.0.0.1") as client:
                # 1. Non-loopback Host / Origin blocked with 403 across wardrobe routes.
                self.assertEqual(client.get("/api/stage/outfits", headers={"host": "evil.example"}).status_code, 403)
                self.assertEqual(
                    client.post(
                        "/api/stage/outfits/upload?filename=ok.vrm",
                        content=vrm0_bytes,
                        headers={"host": "127.0.0.1", "origin": "http://evil.example"},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.post(
                        "/api/stage/outfits/upload?filename=ok.vrm",
                        content=vrm0_bytes,
                        headers={"host": "evil.example", "origin": "http://evil.example"},
                    ).status_code,
                    403,
                )

                # 2. Oversized upload rejected via streaming limit with 413.
                with patch.object(stage_routes, "MAX_VRM_UPLOAD_BYTES", 1024):
                    def _oversized_chunks():
                        yield b"glTF" + b"\x00" * 600
                        yield b"\x00" * 600

                    r_big = client.post(
                        "/api/stage/outfits/upload?filename=too_big.vrm",
                        content=_oversized_chunks(),
                    )
                    self.assertEqual(r_big.status_code, 413)

                # 3. Invalid extension, empty body, non-GLB, and plain GLB without VRM extension return 400.
                self.assertEqual(
                    client.post("/api/stage/outfits/upload?filename=bad.glb", content=vrm0_bytes).status_code,
                    400,
                )
                self.assertEqual(
                    client.post("/api/stage/outfits/upload?filename=empty.vrm", content=b"").status_code,
                    400,
                )
                self.assertEqual(
                    client.post("/api/stage/outfits/upload?filename=fake.vrm", content=b"not-a-glb-file").status_code,
                    400,
                )
                self.assertEqual(
                    client.post("/api/stage/outfits/upload?filename=plain.vrm", content=plain_glb).status_code,
                    400,
                )

                # 4. Path traversal filename is sanitized strictly into user_stage/outfits/user_evil_<4hex>.
                r_trav = client.post("/api/stage/outfits/upload?filename=../../evil.vrm", content=vrm0_bytes)
                self.assertEqual(r_trav.status_code, 200)
                trav_outfit = r_trav.json()["outfit"]
                self.assertRegex(trav_outfit["id"], r"^user_evil_[0-9a-f]{4}$")
                self.assertEqual(trav_outfit["source"], "user")
                self.assertEqual(trav_outfit["thumb_url"], f"/api/stage/outfits/{trav_outfit['id']}/thumb")
                saved_dir = (self.user_stage / "outfits" / trav_outfit["id"]).resolve()
                self.assertTrue(saved_dir.is_dir())
                self.assertTrue((saved_dir / "model.vrm").is_file())
                self.assertTrue((saved_dir / "thumb.png").is_file())
                thumb_resp = client.get(trav_outfit["thumb_url"])
                self.assertEqual(thumb_resp.status_code, 200)
                self.assertEqual(thumb_resp.headers["content-type"], "image/png")
                with Image.open(io.BytesIO(thumb_resp.content)) as im:
                    self.assertEqual(im.size, (256, 256))
                    self.assertEqual(im.mode, "RGBA")

                # 5. Multipart VRM 1.0 upload works without requiring python-multipart at runtime.
                r_mp = client.post(
                    "/api/stage/outfits/upload",
                    files={"file": ("..\\..\\My VRM1!.vrm", vrm1_bytes, "application/octet-stream")},
                )
                self.assertEqual(r_mp.status_code, 200)
                mp_outfit = r_mp.json()["outfit"]
                self.assertRegex(mp_outfit["id"], r"^user_my_vrm1_[0-9a-f]{4}$")
                self.assertEqual(mp_outfit["name"], "上传VRM1")
                self.assertTrue(mp_outfit["thumb_url"])
                self.assertEqual(client.get(mp_outfit["thumb_url"]).status_code, 200)

                # 6. VRM without embedded thumb returns empty thumb_url and 404 on /thumb.
                r_nothumb = client.post("/api/stage/outfits/upload?filename=plain_user.vrm", content=vrm0_nothumb)
                self.assertEqual(r_nothumb.status_code, 200)
                nt_outfit = r_nothumb.json()["outfit"]
                self.assertEqual(nt_outfit["thumb_url"], "")
                self.assertEqual(client.get(f"/api/stage/outfits/{nt_outfit['id']}/thumb").status_code, 404)

        try:
            await asyncio.to_thread(_run_requests)
        finally:
            await director.close()
            await proc.close()

    async def test_delete_user_outfit_switches_back_and_blocks_builtin(self) -> None:
        builtin_dir = self.builtin_stage / "outfits"
        user_dir = self.user_stage / "outfits"
        self._seed_outfit(builtin_dir, PREFERRED_OUTFIT, name="首选示例服装", fmt="yousapack", with_thumb=True)
        self._seed_outfit(builtin_dir, REFERENCE_OUTFIT, name="参考示例服装", fmt="vrm", with_thumb=True)
        idle_user_dir = self._seed_outfit(user_dir, "user_idle_1111", name="Idle User")
        active_user_dir = self._seed_outfit(user_dir, "user_active_2222", name="Active User")

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        stage_protocol.patch_outfit_override(proc.overrides_file, "user_idle_1111", {"zoom_scale": 1.2})
        stage_protocol.patch_outfit_override(proc.overrides_file, "user_active_2222", {"physics_mode": "lite"})
        app, director = self._build_app(proc)

        cfg_path = self.root / "delete_cfg.json"
        config_manager.save_user_config(
            {
                "version": 4,
                "theme_settings": {
                    "avatar_adapter_id": UNITY_STAGE_ADAPTER,
                    "avatar_manifest_id": "user_active_2222",
                },
            },
            cfg_path,
        )

        def _exercise_deletes() -> tuple[dict[str, Any], str]:
            with (
                patch.object(stage_routes, "load_user_config", lambda: config_manager.load_user_config(cfg_path)),
                patch.object(stage_routes, "save_user_config", lambda c: config_manager.save_user_config(c, cfg_path)),
                TestClient(app, base_url="http://127.0.0.1") as client,
            ):
                with client.websocket_connect(
                    "/api/stage/ws",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as ws:
                    ws.send_json({"type": "load_outfit", "outfit_id": "user_active_2222"})
                    for _ in range(50):
                        st = client.get("/api/stage/status").json()
                        if st["running"] and st["active_outfit_id"] == "user_active_2222":
                            break
                        time.sleep(0.01)
                    self.assertTrue(client.get("/api/stage/status").json()["running"])
                    self.assertEqual(client.get("/api/stage/status").json()["active_outfit_id"], "user_active_2222")

                    r_builtin = client.delete(f"/api/stage/outfits/{PREFERRED_OUTFIT}")
                    self.assertEqual(r_builtin.status_code, 400)
                    self.assertTrue((builtin_dir / PREFERRED_OUTFIT).is_dir())

                    r_idle = client.delete("/api/stage/outfits/user_idle_1111")
                    self.assertEqual(r_idle.status_code, 200)
                    self.assertFalse(idle_user_dir.exists())
                    self.assertEqual(r_idle.json()["active_outfit_id"], "user_active_2222")

                    r_active = client.delete("/api/stage/outfits/user_active_2222")
                    self.assertEqual(r_active.status_code, 200)
                    post_active = client.get("/api/stage/status").json()["active_outfit_id"]
                    return r_active.json(), post_active

        try:
            body, post_active = await asyncio.to_thread(_exercise_deletes)
            self.assertEqual(
                body,
                {
                    "ok": True,
                    "deleted_id": "user_active_2222",
                    "active_outfit_id": PREFERRED_OUTFIT,
                },
            )
            self.assertEqual(post_active, PREFERRED_OUTFIT)
            self.assertFalse(active_user_dir.exists())
            overrides_on_disk = json.loads(proc.overrides_file.read_text(encoding="utf-8"))
            self.assertEqual(overrides_on_disk, {})
            reloaded_cfg = config_manager.load_user_config(cfg_path)
            self.assertEqual(reloaded_cfg["theme_settings"]["avatar_manifest_id"], PREFERRED_OUTFIT)
            self.assertEqual(proc.active_outfit_id, PREFERRED_OUTFIT)

            load_msgs = [m for m in self.handles[0].received_messages if m.get("type") == "load_outfit"]
            self.assertEqual(load_msgs[-1]["outfit_id"], PREFERRED_OUTFIT)
        finally:
            await director.close()
            await proc.close()

    async def test_patch_and_delete_overrides_pushes_live_tuning_when_active(self) -> None:
        builtin_dir = self.builtin_stage / "outfits"
        user_dir = self.user_stage / "outfits"
        self._seed_outfit(
            builtin_dir,
            PREFERRED_OUTFIT,
            name="首选示例服装",
            fmt="yousapack",
            tuning={"camera_preset": "stream_bust", "zoom_scale": 1.0, "physics_mode": "full", "physics_stiffness": 1.0},
        )
        self._seed_outfit(user_dir, "user_other_9999", name="Other User")

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        app, director = self._build_app(proc)

        def _exercise_overrides() -> tuple[dict[str, Any], dict[str, Any]]:
            with TestClient(app, base_url="http://127.0.0.1") as client:
                with client.websocket_connect(
                    "/api/stage/ws",
                    headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"},
                ) as ws:
                    ws.send_json({"type": "load_outfit", "outfit_id": PREFERRED_OUTFIT})
                    for _ in range(50):
                        st = client.get("/api/stage/status").json()
                        if st["running"] and st["active_outfit_id"] == PREFERRED_OUTFIT:
                            break
                        time.sleep(0.01)
                    self.assertTrue(client.get("/api/stage/status").json()["running"])

                    # Unknown key and NaN rejected with 400.
                    self.assertEqual(
                        client.patch(
                            f"/api/stage/outfits/{PREFERRED_OUTFIT}/overrides",
                            json={"cam_pos": [0, 1, 1]},
                        ).status_code,
                        400,
                    )
                    self.assertEqual(
                        client.patch(
                            f"/api/stage/outfits/{PREFERRED_OUTFIT}/overrides",
                            content='{"zoom_scale": NaN}',
                            headers={"content-type": "application/json"},
                        ).status_code,
                        400,
                    )

                    # Patching INACTIVE outfit writes overrides without pushing set_tuning to Unity.
                    r_inactive = client.patch(
                        "/api/stage/outfits/user_other_9999/overrides",
                        json={"camera_preset": "full", "zoom_scale": 1.4},
                    )
                    self.assertEqual(r_inactive.status_code, 200)
                    self.assertTrue(r_inactive.json()["outfit"]["has_override"])

                    # Patching ACTIVE outfit writes overrides and forwards ONLY Unity-effective keys.
                    r_patch = client.patch(
                        f"/api/stage/outfits/{PREFERRED_OUTFIT}/overrides",
                        json={
                            "camera_preset": "full",
                            "physics_mode": "lite",
                            "physics_stiffness": 1.35,
                            "offset_x_pct": 12.0,
                            "offset_y_pct": -5.0,
                        },
                    )
                    self.assertEqual(r_patch.status_code, 200)

                    r_reset = client.delete(f"/api/stage/outfits/{PREFERRED_OUTFIT}/overrides")
                    self.assertEqual(r_reset.status_code, 200)
                    return r_patch.json()["outfit"], r_reset.json()["outfit"]

        try:
            patched_outfit, reset_outfit = await asyncio.to_thread(_exercise_overrides)
            self.assertTrue(patched_outfit["has_override"])
            self.assertEqual(patched_outfit["tuning"]["camera_preset"], "full")
            self.assertEqual(patched_outfit["tuning"]["physics_mode"], "lite")
            self.assertAlmostEqual(patched_outfit["tuning"]["physics_stiffness"], 1.35)
            self.assertAlmostEqual(patched_outfit["tuning"]["offset_x_pct"], 12.0)

            self.assertFalse(reset_outfit["has_override"])
            self.assertEqual(reset_outfit["tuning"], reset_outfit["default_tuning"])

            tuning_msgs = [m for m in self.handles[0].received_messages if m.get("type") == "set_tuning"]
            self.assertEqual(len(tuning_msgs), 2)
            # Message 1 (PATCH active): only Unity-effective changed keys, NO CSS offset_x_pct/offset_y_pct.
            self.assertEqual(
                tuning_msgs[0],
                {
                    "type": "set_tuning",
                    "outfit_id": PREFERRED_OUTFIT,
                    "camera_preset": "full",
                    "physics_mode": "lite",
                    "physics_stiffness": 1.35,
                },
            )
            # Message 2 (DELETE active): all 5 Unity-effective default_tuning values, NO CSS offsets.
            self.assertEqual(
                tuning_msgs[1],
                {
                    "type": "set_tuning",
                    "outfit_id": PREFERRED_OUTFIT,
                    "camera_preset": "stream_bust",
                    "zoom_scale": 1.0,
                    "light_intensity": 1.0,
                    "physics_mode": "full",
                    "physics_stiffness": 1.0,
                },
            )
        finally:
            await director.close()
            await proc.close()

    async def test_first_frame_thumb_fallback_capture_for_vrm_without_embedded_thumb(self) -> None:
        self._seed_outfit(self.builtin_stage / "outfits", PREFERRED_OUTFIT, name="首选示例服装", fmt="yousapack", with_thumb=True)
        user_dir = self._seed_outfit(
            self.user_stage / "outfits",
            "user_nothumb_4321",
            name="NoThumb User",
            fmt="vrm",
            with_thumb=False,
        )
        thumb_path = user_dir / "thumb.png"
        self.assertFalse(thumb_path.exists())

        frame_img = Image.new("RGBA", (320, 240), (0, 0, 0, 0))
        ImageDraw.Draw(frame_img).rectangle([100, 20, 220, 219], fill=(235, 175, 195, 255))
        qoi_bytes = encode_qoi_rgba(frame_img)

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd, qoi_payload=qoi_bytes, emit_qoi_on_embedded=True)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )

        try:
            self.assertTrue(await proc.ensure_started())
            self.assertTrue(await proc.send_command({"type": "load_outfit", "outfit_id": "user_nothumb_4321"}))
            for _ in range(50):
                if proc._pending_load_outfit_id is None:
                    break
                await asyncio.sleep(0.01)

            await proc.subscribe_stream()
            frame = await proc.next_frame(0, timeout=1.0)
            self.assertEqual(frame.qoi, qoi_bytes)

            for _ in range(100):
                if thumb_path.is_file():
                    break
                await asyncio.sleep(0.02)

            self.assertTrue(thumb_path.is_file(), "Expected async first-frame fallback thumb.png to be created")
            with Image.open(thumb_path) as im:
                self.assertEqual(im.size, (256, 256))
                self.assertEqual(im.mode, "RGBA")
                self.assertGreater(im.getchannel("A").getextrema()[1], 16)
        finally:
            await proc.close()

        app, director = self._build_app(proc)

        def _verify_route() -> None:
            with TestClient(app, base_url="http://127.0.0.1") as client:
                outfits = client.get("/api/stage/outfits").json()["outfits"]
                entry = next(o for o in outfits if o["id"] == "user_nothumb_4321")
                self.assertEqual(entry["thumb_url"], "/api/stage/outfits/user_nothumb_4321/thumb")
                self.assertEqual(client.get(entry["thumb_url"]).status_code, 200)

        try:
            await asyncio.to_thread(_verify_route)
        finally:
            await director.close()

    async def test_browser_does_not_reload_bundle_requested_by_handshake(self) -> None:
        oid = "starter"
        self._seed_outfit(self.builtin_stage / "outfits", oid, name="Starter", fmt="yousapack")
        self._seed_outfit(self.builtin_stage / "outfits", "second", name="Second", fmt="yousapack")
        async def spawn(cmd):
            handle = _MockStagePlayerHandle(cmd, auto_ack_outfit=False)
            await handle.start()
            self.handles.append(handle)
            return handle

        proc = UnityStageProcess(exe_resolver=lambda: self.fake_exe, builtin_stage_dir=self.builtin_stage,
                                 user_stage_dir=self.user_stage, lock_path=self.lock_path, spawn_fn=spawn)
        proc.set_active_outfit_id(oid)
        try:
            self.assertTrue(await proc.ensure_started())
            handle = self.handles[0]
            load = {"type": "load_outfit", "outfit_id": oid}
            self.assertTrue(await proc.send_command(load))
            await proc._handle_server_message(json.dumps({"type": "outfit_loaded", "outfit_id": oid}))
            self.assertTrue(await proc.send_command(load))
            # A following command acts as a barrier on the same WebSocket.
            await proc.send_command({"type": "stop"})
            for _ in range(100):
                if any(m.get("type") == "stop" for m in handle.received_messages):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(sum(m.get("type") == "load_outfit" for m in handle.received_messages), 1)
            await proc.send_command({"type": "load_outfit", "outfit_id": "second"})
            await proc.send_command(load)
            await proc.send_command({"type": "stop"})
            for _ in range(100):
                if sum(m.get("type") == "stop" for m in handle.received_messages) == 2:
                    break
                await asyncio.sleep(0.01)
            def ids():
                return [m["outfit_id"] for m in handle.received_messages if m.get("type") == "load_outfit"]
            self.assertEqual(ids(), [oid, "second"])
            await proc._handle_server_message(json.dumps({"type": "outfit_loaded", "outfit_id": "second"}))
            for _ in range(100):
                if len(ids()) == 3:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(ids(), [oid, "second", oid])
        finally:
            await proc.close()

    async def test_stats_heartbeat_does_not_revert_pending_load_outfit_id(self) -> None:
        self._seed_outfit(self.builtin_stage / "outfits", PREFERRED_OUTFIT, name="首选示例服装", fmt="yousapack")
        self._seed_outfit(self.user_stage / "outfits", "user_pending_5555", name="Pending User")

        async def spawn(cmd: list[str]) -> _MockStagePlayerHandle:
            h = _MockStagePlayerHandle(cmd, auto_ack_outfit=False)
            await h.start()
            self.handles.append(h)
            return h

        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
            spawn_fn=spawn,
        )
        try:
            self.assertTrue(await proc.ensure_started())
            await proc._handle_server_message(json.dumps({"type": "outfit_loaded", "outfit_id": PREFERRED_OUTFIT}))
            self.assertTrue(await proc.send_command({"type": "load_outfit", "outfit_id": "user_pending_5555"}))
            self.assertEqual(proc.active_outfit_id, "user_pending_5555")
            self.assertEqual(proc._pending_load_outfit_id, "user_pending_5555")

            # Stale stats heartbeat reporting previous outfit must NOT revert active_outfit_id.
            await self.handles[0]._active_ws.send(
                json.dumps({"type": "stats", "active_outfit_id": PREFERRED_OUTFIT, "fps": 60})
            )
            for _ in range(50):
                if proc.stats()["player_stats"].get("fps") == 60:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(proc.stats()["player_stats"].get("fps"), 60)
            self.assertEqual(proc.active_outfit_id, "user_pending_5555")
            self.assertEqual(proc._pending_load_outfit_id, "user_pending_5555")

            # Matching stats heartbeat clears pending load and preserves active_outfit_id.
            await self.handles[0]._active_ws.send(
                json.dumps({"type": "stats", "active_outfit_id": "user_pending_5555", "fps": 61})
            )
            for _ in range(50):
                if proc.stats()["player_stats"].get("fps") == 61:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(proc.active_outfit_id, "user_pending_5555")
            self.assertIsNone(proc._pending_load_outfit_id)
        finally:
            await proc.close()

    async def test_delete_outfit_falls_back_when_send_command_returns_false(self) -> None:
        self._seed_outfit(self.builtin_stage / "outfits", PREFERRED_OUTFIT, name="首选示例服装", fmt="yousapack")
        self._seed_outfit(self.user_stage / "outfits", "user_fail_6666", name="Fail Send User")
        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
        )
        proc.set_active_outfit_id("user_fail_6666")
        app, director = self._build_app(proc)
        cfg_path = self.root / "delete_fail_cfg.json"
        config_manager.save_user_config(
            {
                "version": 4,
                "theme_settings": {
                    "avatar_adapter_id": UNITY_STAGE_ADAPTER,
                    "avatar_manifest_id": "user_fail_6666",
                },
            },
            cfg_path,
        )

        def _delete_when_send_fails() -> tuple[int, dict[str, Any]]:
            with (
                patch.object(stage_routes, "load_user_config", lambda: config_manager.load_user_config(cfg_path)),
                patch.object(stage_routes, "save_user_config", lambda c: config_manager.save_user_config(c, cfg_path)),
                patch.object(UnityStageProcess, "is_running", new_callable=PropertyMock, return_value=True),
                patch.object(proc, "send_command", new=AsyncMock(return_value=False)) as mock_send,
                patch.object(proc, "set_active_outfit_id", wraps=proc.set_active_outfit_id) as mock_set_active,
                TestClient(app, base_url="http://127.0.0.1") as client,
            ):
                resp = client.delete("/api/stage/outfits/user_fail_6666")
                mock_send.assert_awaited_once_with({"type": "load_outfit", "outfit_id": PREFERRED_OUTFIT})
                mock_set_active.assert_called_once_with(PREFERRED_OUTFIT)
                return resp.status_code, resp.json()

        try:
            code, body = await asyncio.to_thread(_delete_when_send_fails)
            self.assertEqual(code, 200)
            self.assertEqual(body["active_outfit_id"], PREFERRED_OUTFIT)
            self.assertEqual(proc.active_outfit_id, PREFERRED_OUTFIT)
        finally:
            await director.close()
            await proc.close()

    async def test_upload_rejects_nested_multipart_mixed_file_part_with_400(self) -> None:
        self._seed_outfit(self.builtin_stage / "outfits", PREFERRED_OUTFIT, name="首选示例服装", fmt="yousapack")
        proc = UnityStageProcess(
            exe_resolver=lambda: self.fake_exe,
            builtin_stage_dir=self.builtin_stage,
            user_stage_dir=self.user_stage,
            lock_path=self.lock_path,
        )
        app, director = self._build_app(proc)
        nested_body = (
            b"--outerboundary\r\n"
            b'Content-Disposition: form-data; name="file"; filename="nested.vrm"\r\n'
            b'Content-Type: multipart/mixed; boundary="innerboundary"\r\n'
            b"\r\n"
            b"--innerboundary\r\n"
            b"Content-Type: application/octet-stream\r\n"
            b"\r\n"
            b"glTF-payload\r\n"
            b"--innerboundary--\r\n"
            b"--outerboundary--\r\n"
        )

        def _post_nested() -> int:
            with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/stage/outfits/upload",
                    content=nested_body,
                    headers={"Content-Type": 'multipart/form-data; boundary="outerboundary"'},
                )
                return resp.status_code

        try:
            code = await asyncio.to_thread(_post_nested)
            self.assertEqual(code, 400)
        finally:
            await director.close()
            await proc.close()


if __name__ == "__main__":
    unittest.main()
