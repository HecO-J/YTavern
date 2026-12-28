"""Lifespan cleanup, bounded external workers and lazy task supervision."""
import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend.core.shutdown import ShutdownRegistry


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifo_isolated_failures_do_not_mask_partial_startup(self):
        order = []

        async def close(name):
            order.append(name)
            if name == "middle":
                raise ValueError("private data")

        with self.assertLogs("ytavern.shutdown", level="ERROR") as logs:
            with self.assertRaisesRegex(RuntimeError, "startup"):
                async with ShutdownRegistry() as registry:
                    for name in ("first", "middle", "last"):
                        registry.register(name, lambda name=name: close(name))
                    raise RuntimeError("startup")
        await registry.close()
        self.assertEqual(order, ["last", "middle", "first"])
        self.assertEqual(logs.records[0].resource, "middle")
        self.assertEqual(logs.records[0].error_type, "ValueError")
        self.assertNotIn("private", str(logs.output))

    async def test_cancelled_shutdown_still_joins_commit_before_releasing_dependency(self):
        started = asyncio.Event()
        release = asyncio.Event()
        events = []
        registry = ShutdownRegistry()

        async def commit():
            started.set()
            await release.wait()
            events.append("commit")

        registry.register_thread("memory", lambda: events.append("close"))
        registry.register("commit", commit, timeout=None)
        first = asyncio.create_task(registry.close())
        await asyncio.wait_for(started.wait(), 1)
        first.cancel()
        other = asyncio.create_task(registry.close())
        await asyncio.sleep(0)
        self.assertEqual(events, [])
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await other
        self.assertEqual(events, ["commit", "close"])

    async def test_repeated_cancellation_cannot_exit_activity_before_commit(self):
        started, release = asyncio.Event(), asyncio.Event()
        events = []

        async def commit():
            started.set()
            await release.wait()
            events.append("commit")

        async def lifespan():
            async with ShutdownRegistry() as resources, ShutdownRegistry() as activity:
                resources.register_thread("memory", lambda: events.append("close"))
                activity.register("turns", commit, timeout=None)

        task = asyncio.create_task(lifespan())
        await asyncio.wait_for(started.wait(), 1)
        try:
            for _ in range(4):
                task.cancel()
                await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.assertEqual(events, [])
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertEqual(events, ["commit", "close"])

    async def test_uncooperative_cleanup_and_thread_have_deadlines(self):
        registry = ShutdownRegistry()
        release = threading.Event()
        self.addCleanup(release.set)
        finished = AsyncMock()
        escalated = AsyncMock(side_effect=release.set)
        delayed = asyncio.Event()

        async def ignore_cancel():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await delayed.wait()

        registry.register("last", finished)
        registry.register_thread("thread", release.wait, timeout=.03, escalate=escalated)
        registry.register("async", ignore_cancel, timeout=.03)
        try:
            with self.assertLogs("ytavern.shutdown", level="ERROR") as logs:
                await asyncio.wait_for(registry.close(), 1)
            self.assertEqual([r.phase for r in logs.records], ["timeout", "timeout"])
            escalated.assert_awaited_once()
            finished.assert_awaited_once()
        finally:
            delayed.set()

    async def test_background_error_reported_once_before_shutdown_and_cancel_is_quiet(self):
        async def fail():
            raise OSError("private")

        with self.assertLogs("ytavern.shutdown", level="ERROR") as logs:
            async with ShutdownRegistry() as registry:
                registry.spawn("failed", fail())
                idle = registry.spawn("idle", asyncio.Event().wait())
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertEqual(logs.records[0].phase, "background")
        self.assertTrue(idle.cancelled())
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].resource, "failed")
        self.assertNotIn("private", str(logs.output))

    async def test_stage_director_observes_lazy_failures_and_can_restart(self):
        from backend.main import _ManagedStageDirector

        with tempfile.TemporaryDirectory() as root:
            director = _ManagedStageDirector(ShutdownRegistry(), Path(root), AsyncMock())
            self.assertIsNone(director._loop_task)
            with (patch.object(director, "_drive", AsyncMock(side_effect=RuntimeError("private"))),
                  self.assertLogs("ytavern.shutdown", level="ERROR") as logs):
                for _ in range(2):
                    director._start()
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    self.assertIsNone(director._loop_task)
            self.assertEqual([r.resource for r in logs.records], ["stage-director"] * 2)
            await director.close()

    async def test_partial_app_startup_releases_first_installer(self):
        from backend.main import create_app

        manager = Mock()
        with (tempfile.TemporaryDirectory() as root,
              patch("backend.main.OnnxEmbeddingProvider", return_value=Mock(is_ready=lambda: False)),
              patch("backend.main.DemucsInstaller", return_value=manager),
              patch("backend.main.LyricsInstaller", side_effect=RuntimeError("startup"))):
            app = create_app(init_tts=False, db_path=Path(root) / "test.db")
            with self.assertRaisesRegex(RuntimeError, "startup"):
                async with app.router.lifespan_context(app):
                    self.fail("startup should have failed")
            manager.close.assert_called_once()

    async def test_lifespan_awaits_turn_commit_despite_proactive_stop_failure(self):
        from backend.main import create_app

        events = []
        with (tempfile.TemporaryDirectory() as root,
              patch("backend.main.OnnxEmbeddingProvider", return_value=Mock(is_ready=lambda: False)),
              patch("backend.main.DemucsInstaller") as installer):
            app = create_app(init_tts=False, db_path=Path(root) / "test.db")
            installer.return_value.close.side_effect = lambda: events.append("closed")

            async def write():
                await asyncio.sleep(.02)
                events.append("committed")

            with (patch.object(app.state.remote_manager.proactive, "start"),
                  patch.object(app.state.remote_manager.proactive, "stop", side_effect=RuntimeError("failure")),
                  self.assertLogs("ytavern.shutdown", level="ERROR") as logs):
                async with app.router.lifespan_context(app):
                    app.state.rt.track_task(asyncio.create_task(write()))
            self.assertEqual(events, ["committed", "closed"])
            self.assertEqual([r.resource for r in logs.records], ["proactive"])
