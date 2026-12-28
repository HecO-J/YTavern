"""Offline notification regressions. Pairing data lives only in a temporary directory."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, Request, Response

from backend.remote.auth import RemoteAuthStore
from backend.remote.proactive import STREAM_CLOSE_SENTINEL, RemoteNotificationBroker, build_notification_event
from backend.routes import remote


def notice(event_id, session="chat", character="one", kind="proactive"):
    return build_notification_event(
        kind=kind, character_id=character, character_name="Test", session_id=session,
        message_id="message_" + event_id, event_id=event_id, preview="private message",
    )


def pending(broker, device, after=""):
    queue = broker.subscribe(device, after)
    try:
        return [queue.get_nowait() for _ in range(queue.qsize())]
    finally:
        broker.unsubscribe(device, queue)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.broker = RemoteNotificationBroker()
        self.broker.register_device("a")
        self.broker.register_device("b")

    def test_coalesce_by_character_and_session_in_latest_event_order(self):
        for event in (notice("first"), notice("other", "second"), notice("another", character="two"),
                      notice("latest")):
            self.assertEqual(self.broker.publish(event), 0)
        events = pending(self.broker, "a")
        self.assertEqual([e["event_id"] for e in events], ["other", "another", "latest"])
        self.assertEqual(events[-1]["message_id"], "message_latest")
        # A disconnect partway through catch-up must not skip another session.
        self.assertEqual([e["event_id"] for e in pending(self.broker, "a", "other")], ["another", "latest"])

    def test_lost_frame_after_cursor_leaves_window(self):
        for reason in ("expiry", "eviction"):
            with self.subTest(reason=reason), patch("backend.remote.proactive.time") as clock:
                broker = RemoteNotificationBroker(max_queue_size=2, ttl_seconds=10)
                broker.register_device("a")
                clock.monotonic.return_value = 100
                broker.publish(notice("received"))
                clock.monotonic.return_value = 105
                broker.publish(notice("lost", "second"))
                broker.mark_delivered("a", "lost")
                if reason == "expiry":
                    clock.monotonic.return_value = 110
                broker.publish(notice("new", "third"))
                self.assertEqual([e["event_id"] for e in pending(broker, "a", "received")],
                                 ["lost", "new"])

    def test_large_live_queue_still_retains_only_64_events(self):
        broker = RemoteNotificationBroker(max_queue_size=128)
        broker.register_device("a")
        for i in range(65):
            broker.publish(notice(str(i), str(i)))
        self.assertEqual([e["event_id"] for e in pending(broker, "a")],
                         [str(i) for i in range(1, 65)])

    def test_expiry_and_capacity(self):
        broker = RemoteNotificationBroker(max_queue_size=2, ttl_seconds=10)
        broker.register_device("a")
        with patch("backend.remote.proactive.time.monotonic", return_value=100) as now:
            broker.publish(notice("a", "old"))
            broker.publish(notice("b", "middle"))
            now.return_value = 105
            broker.publish(notice("c", "new"))
            self.assertEqual([e["event_id"] for e in pending(broker, "a")], ["b", "c"])
            now.return_value = 110
            self.assertEqual([e["event_id"] for e in pending(broker, "a")], ["c"])
            now.return_value = 115
            self.assertEqual(pending(broker, "a"), [])

    def test_target_isolation_later_pairing_and_local_stream(self):
        self.broker.publish(notice("target"), "a")
        self.broker.publish(notice("all", "second"))
        self.broker.publish(notice("reply", kind="reply"), "b")
        self.broker.register_device("new")
        self.assertEqual(pending(self.broker, "new"), [])
        self.assertEqual(pending(self.broker, "local"), [])
        self.assertEqual([e["event_id"] for e in pending(self.broker, "b", "target")], ["all"])
        self.assertEqual([e["event_id"] for e in pending(self.broker, "a")], ["target", "all"])

    def test_catchup_never_keeps_private_preview_or_extra_fields(self):
        self.broker.publish({**notice("secret"), "text": "other private text"})
        event, = pending(self.broker, "a")
        self.assertEqual(event["preview"], "")
        self.assertNotIn("private", json.dumps(event))
        self.assertNotIn("private", repr(self.broker._history))

    def test_queued_but_unsent_live_event_is_replayed(self):
        queue = self.broker.subscribe("a")
        self.broker.publish(notice("live"))
        self.assertEqual(queue.qsize(), 1)
        self.broker.unsubscribe("a", queue)
        self.assertEqual(pending(self.broker, "a")[0]["event_id"], "live")

    def test_delivery_is_per_device_and_cannot_regress(self):
        self.broker.publish(notice("first"))
        self.broker.publish(notice("last", "another"))
        self.broker.mark_delivered("a", "last")
        self.broker.mark_delivered("a", "first")
        self.assertEqual(pending(self.broker, "a"), [])
        self.assertEqual(pending(self.broker, "a", "unknown"), [])
        self.assertEqual(len(pending(self.broker, "b")), 2)
        self.assertEqual(pending(self.broker, "a", "first")[0]["event_id"], "last")

    def test_active_revocation_flushes_queue_and_prevents_recreation(self):
        queue = self.broker.subscribe("a")
        self.broker.publish(notice("old"))
        self.assertEqual(self.broker.disconnect_device("a"), 1)
        self.assertIs(queue.get_nowait(), STREAM_CLOSE_SENTINEL)
        self.assertNotIn("a", self.broker.connected_device_ids())
        self.broker.unsubscribe("a", queue)
        self.broker.mark_delivered("a", "old")
        self.broker.publish(notice("later"))
        self.assertEqual(pending(self.broker, "a"), [])
        self.assertEqual(pending(self.broker, "b")[0]["event_id"], "later")

    def test_deferred_publish_and_listener_restart_use_original_queues(self):
        async def run():
            broker = RemoteNotificationBroker(max_queue_size=1)
            old = broker.subscribe("a")
            worker = threading.Thread(target=broker.publish, args=(notice("before"),))
            worker.start()
            worker.join()
            # Close and reconnect before the event loop runs the queued publish.
            broker.disconnect_all()
            new = broker.subscribe("a")
            await asyncio.sleep(0)
            self.assertIs(old.get_nowait(), STREAM_CLOSE_SENTINEL)
            self.assertTrue(new.get_nowait()["catch_up"])
            self.assertTrue(new.empty())

        asyncio.run(run())


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = RemoteAuthStore(folder / "devices.json", folder / "secrets.json")
        ticket = self.store.create_pairing_ticket()
        self.device, _ = self.store.claim_pairing_ticket(ticket.pair_code, "", "existing", "android")
        self.app = FastAPI()
        self.app.state.remote_auth = self.store
        self.app.state.remote_notifications = self.broker = RemoteNotificationBroker()
        self.app.state.rt = SimpleNamespace(active_pack=SimpleNamespace(id="one"))
        self.app.include_router(remote.router)
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))

    def request(self, device=None, *, header="", query=""):
        return Request({
            "type": "http", "app": self.app, "client": ("testclient", 123),
            "headers": [(b"host", b"testserver"), (b"last-event-id", header.encode())],
            "query_string": query.encode(), "tavern_remote_listener": device is not None,
            "tavern_remote_device": device,
        }, receive=asyncio.Queue().get)

    async def connect(self, **options):
        response = await remote.stream_remote_notifications(self.request(self.device, **options))
        stream = response.body_iterator
        self.addAsyncCleanup(stream.aclose)
        hello = await anext(stream)
        self.assertEqual(json.loads(hello.removeprefix("data: "))["device_id"], self.device.id)
        return stream

    async def read_event(self, stream):
        frame = await asyncio.wait_for(anext(stream), 1)
        id_line, data = frame.strip().split("\n")
        event = json.loads(data.removeprefix("data: "))
        self.assertEqual(id_line, "id: " + event["event_id"])
        return event

    async def test_revoke_before_generator_starts(self):
        response = await remote.stream_remote_notifications(self.request(self.device))
        remote.revoke_remote_device(self.device.id, self.request(), Response())
        with self.assertRaises(StopAsyncIteration):
            await anext(response.body_iterator)
        self.assertNotIn(self.device.id, self.broker.connected_device_ids())
        self.assertNotIn(self.device.id, self.broker._history)

    async def test_worker_publish_before_loop_publish(self):
        stream = await self.connect()
        worker = threading.Thread(target=self.broker.publish, args=(notice("A"),))
        worker.start()
        worker.join()  # Keep the loop blocked until A has scheduled delivery.
        self.broker.publish(notice("B", "second"))
        self.assertEqual((await self.read_event(stream))["event_id"], "A")
        self.assertEqual((await self.read_event(stream))["event_id"], "B")

    async def test_expired_queued_catchup_and_live_are_skipped(self):
        with patch("backend.remote.proactive.time") as clock:
            clock.monotonic.return_value = 100
            self.broker.publish(notice("offline"))
            stream = await self.connect()
            self.broker.publish(notice("live", "second"))
            await asyncio.sleep(0)
            clock.monotonic.return_value = 100 + 8 * 3600
            fresh = notice("fresh")
            self.broker.publish(fresh)
            self.assertEqual(await self.read_event(stream), fresh)

    async def test_first_connection_and_implicit_cursor_after_send(self):
        self.broker.publish(notice("offline"))
        stream = await self.connect()
        event = await self.read_event(stream)
        self.assertTrue(event["catch_up"])
        self.assertEqual(event["event_id"], "offline")
        self.assertEqual(event["preview"], "")
        self.broker.disconnect_all()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        again = await self.connect()
        live = notice("live")
        await asyncio.to_thread(self.broker.publish, live)
        self.assertEqual(await self.read_event(again), live)

    async def test_header_precedes_query_and_query_deduplicates(self):
        self.broker.publish(notice("first"))
        self.broker.publish(notice("second", "another"))
        stream = await self.connect(header="first", query="after_event_id=second")
        self.assertEqual((await self.read_event(stream))["event_id"], "second")
        await stream.aclose()
        again = await self.connect(query="after_event_id=second")
        self.broker.publish(notice("next"))
        self.assertEqual((await self.read_event(again))["event_id"], "next")

    async def test_inactive_character_never_reaches_stream(self):
        self.broker.publish(notice("foreign", character="two"))
        stream = await self.connect()
        self.broker.publish(notice("active"))
        self.assertEqual((await self.read_event(stream))["event_id"], "active")
        self.app.state.rt.active_pack.id = "two"
        self.broker.publish(notice("wake", character="two"))
        self.assertEqual((await self.read_event(stream))["event_id"], "foreign")
        self.assertEqual((await self.read_event(stream))["event_id"], "wake")

    async def test_skipped_character_survives_newer_cursor_on_other_character(self):
        self.broker.publish(notice("offline_two", character="two"))
        self.broker.publish(notice("offline_one"))
        stream = await self.connect()
        self.assertEqual((await self.read_event(stream))["event_id"], "offline_one")
        self.broker.disconnect_all()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        self.app.state.rt.active_pack.id = "two"
        stream = await self.connect(header="offline_one")
        self.broker.publish(notice("next", character="two"))
        self.assertEqual((await self.read_event(stream))["event_id"], "offline_two")
        self.assertEqual((await self.read_event(stream))["event_id"], "next")

    async def test_last_received_id_recovers_a_frame_lost_after_server_send(self):
        stream = await self.connect()
        self.broker.publish(notice("received", kind="reply"), self.device.id)
        self.broker.publish(notice("lost"))
        self.assertEqual((await self.read_event(stream))["event_id"], "received")
        self.assertEqual((await self.read_event(stream))["event_id"], "lost")
        self.broker.disconnect_all()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        again = await self.connect(header="received")
        recovered = await self.read_event(again)
        self.assertEqual(recovered["event_id"], "lost")
        self.assertTrue(recovered["catch_up"])

    async def test_other_character_cursor_cannot_confirm_a_lost_asgi_frame(self):
        stream = await self.connect()
        self.broker.publish(notice("lost_one"))
        self.assertEqual((await self.read_event(stream))["event_id"], "lost_one")
        self.app.state.rt.active_pack.id = "two"
        self.broker.publish(notice("received_two", character="two"))
        self.assertEqual((await self.read_event(stream))["event_id"], "received_two")
        self.broker.disconnect_all()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)

        self.app.state.rt.active_pack.id = "one"
        recovered = await self.connect(header="received_two")
        event = await self.read_event(recovered)
        self.assertEqual(event["event_id"], "lost_one")
        self.assertTrue(event["catch_up"])
        await recovered.aclose()
        # Both characters have now been explicitly confirmed on reconnect.
        self.assertEqual(pending(self.broker, self.device.id, "lost_one"), [])

    async def test_pair_claim_registers_and_logout_purges_offline_phone(self):
        ticket = self.store.create_pairing_ticket()
        result = remote.claim_pairing(remote.PairClaimRequest(pair_code=ticket.pair_code),
                                      self.request(), Response())
        device = self.store.verify_token(result["token"])
        self.broker.publish(notice("before"))
        self.assertEqual(len(pending(self.broker, device.id)), 1)
        remote.remote_logout(self.request(device), Response())
        self.assertIsNone(self.store.verify_token(result["token"]))
        self.assertNotIn(device.id, self.broker._history)
        self.assertEqual(len(pending(self.broker, self.device.id)), 1)

    async def test_delete_purges_cursor_and_pending_events_without_subscribers(self):
        self.broker.publish(notice("sent"))
        self.broker.mark_delivered(self.device.id, "sent")
        self.broker.publish(notice("pending"))
        remote.revoke_remote_device(self.device.id, self.request(), Response())
        self.assertNotIn(self.device.id, self.broker._history)
        self.assertEqual(self.store.list_devices(), [])


if __name__ == "__main__":
    unittest.main()
