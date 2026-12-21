"""Local activity checks with no model, external service or live player."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from backend.core.events import SessionEventBroker, TurnEpochGuard
from backend.memory.manager import MemoryManager
from backend.routes.voice import router
from backend.services import updates
from backend.services.runtime import AppRuntime
from backend.services.sleep_scheduler import SleepScheduler
from backend.services.update_activity import is_idle
from backend.storage.db import TavernDB
from backend.voice.speech_pipeline import SpeechPipeline


class UpdateActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = TavernDB(Path(folder.name) / "test.db")
        # Use the actual synchronization primitives without loading a character.
        with patch.object(AppRuntime, "__post_init__", return_value=None):
            self.rt = AppRuntime(db, SessionEventBroker(), TurnEpochGuard(), MemoryManager(db), {})
        self.rt.sleep_scheduler = SleepScheduler(self.rt)
        self.assertTrue(is_idle(self.rt))

    async def test_any_session_and_pending_turn_cleanup(self):
        rt = self.rt
        for lock in (rt.turn_admission, rt.tts_switch_lock, rt.asr_lock):
            async with lock:
                self.assertFalse(is_idle(rt))
        for kind in ("chat", "reading"):
            turn, _, _ = rt.guard.next_turn("another-session", kind=kind)
            self.assertFalse(is_idle(rt))
            rt.guard.release_turn(turn)
            self.assertTrue(is_idle(rt))
        for summary in (False, True):
            task = asyncio.create_task(asyncio.sleep(0))
            rt.track_task(task, summary=summary)
            self.assertFalse(is_idle(rt))
            await task
            self.assertTrue(is_idle(rt))
        rt.shutting_down = True
        self.assertFalse(is_idle(rt))

    async def test_synthesis_is_busy_after_worker_takes_last_sentence(self):
        rt = self.rt
        rt.pipeline = pipeline = SpeechPipeline(None, {}, rt.db, rt.broker, rt.guard, soundboard={})
        self.assertTrue(is_idle(rt))
        pipeline._q.put_nowait(object())
        self.assertFalse(is_idle(rt))
        pipeline._q.get_nowait()
        self.assertFalse(is_idle(rt))
        rt.retiring_pipeline, rt.pipeline = pipeline, None
        self.assertFalse(is_idle(rt))
        pipeline._q.task_done()
        self.assertTrue(is_idle(rt))

    async def test_memory_sleep_and_manual_summary_block_preparation(self):
        rt = self.rt
        rt.indexing = asyncio.create_task(asyncio.sleep(0))
        self.assertFalse(is_idle(rt))
        await rt.indexing
        self.assertTrue(is_idle(rt))
        rt.memory.try_acquire_summarize("branch")
        self.assertFalse(is_idle(rt))
        rt.memory.release_summarize("branch")
        self.assertTrue(is_idle(rt))
        with patch.object(rt.sleep_scheduler, "run_due", return_value=True):
            rt.sleep_scheduler.enqueue_window("session", "branch")
            self.assertFalse(is_idle(rt))
            await rt.sleep_scheduler.drain()
        self.assertTrue(is_idle(rt))

    async def test_player_leases_are_scoped_ordered_and_expire(self):
        app = FastAPI()
        app.include_router(router)
        app.state.rt = self.rt
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            async def report(player, sequence, active, expected=200):
                response = await client.post("/api/voice/playback-presence", json={
                    "client": player, "sequence": sequence, "active": active,
                })
                self.assertEqual(response.status_code, expected)

            await report("first", 1, "true", 422)
            self.assertTrue(is_idle(self.rt))
            await report("first", 1, True)
            await report("second", 3, True)
            await report("first", 2, False)
            await report("second", 2, False)
            self.assertFalse(is_idle(self.rt))
            await report("second", 4, False)
            await report("first", 1, True)
            self.assertTrue(is_idle(self.rt))
            with patch("backend.services.update_activity.time") as clock:
                clock.monotonic.return_value = 100
                await report("lost", 1, True)
                clock.monotonic.return_value = 160
                self.assertFalse(is_idle(self.rt))
                await report("lost", 2, True)
                clock.monotonic.return_value = 190
                self.assertFalse(is_idle(self.rt))
                clock.monotonic.return_value = 240
                self.assertTrue(is_idle(self.rt))

    async def test_real_playback_report_stops_and_defers_download(self):
        root = self.rt.db.db_path.parent.resolve()
        (root / "assets_manifest.json").write_text(json.dumps({
            "release_repo": "example/framework", "tag": "v0.1.0",
        }), encoding="utf-8")
        manager = updates.UpdateManager(self.rt, {
            "auto_update_enabled": True, "auto_check_enabled": False, "channel": "stable",
        }, root)
        folder = updates.helper.workspace(root)
        folder.mkdir(parents=True)
        updates.helper.write_state(folder, {
            "current": manager.current, "repo": manager.repo, "channel": "stable",
            "state": "available", "version": "v0.2.0", "manifest": {},
        })
        app = FastAPI()
        app.include_router(router)
        app.state.rt = self.rt
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            async def interrupt(repo, tag, path, guard):
                path.write_bytes(b"partial")
                response = await client.post("/api/voice/playback-presence", json={
                    "client": "player", "sequence": 1, "active": True,
                })
                response.raise_for_status()
                guard()

            with patch.object(updates.package, "validate_manifest"), \
                    patch.object(updates.releases, "download", side_effect=interrupt) as download, \
                    patch.object(updates.package, "verify_package") as verify:
                await manager.tick()
                self.assertEqual(manager.status()["state"], "available")
                self.assertFalse((folder / updates.package.ARCHIVE_NAME).exists())
                await manager.tick()
                download.assert_awaited_once()
                verify.assert_not_called()
                response = await client.post("/api/voice/playback-presence", json={
                    "client": "player", "sequence": 2, "active": False,
                })
                response.raise_for_status()
                download.side_effect = None
                await manager.tick()
                verify.assert_called_once()
                self.assertEqual(manager.status()["state"], "ready")
