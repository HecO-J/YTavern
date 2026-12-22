"""Real chat submission and restart helpers with an in-process, offline model stream."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from backend.core.events import SessionEventBroker, TurnEpochGuard
from backend.llm.base import StreamChunk
from backend.memory.manager import MemoryManager
from backend.routes.sessions import router as sessions_router
from backend.services.runtime import AppRuntime
from backend.storage.db import TavernDB


class OfflineTurnFixture:
    async def asyncSetUp(self):
        self.client.app.include_router(sessions_router)
        self.cfg["providers"][0]["base_url"] = "http://localhost"
        self.enterContext(patch("backend.services.turn_runner.get_profile_api_key", return_value=""))
        self.enterContext(patch("backend.services.turn_runner.load_user_config", return_value=self.cfg))
        self.enable_fixture_retrieval()
        self.http = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=self.client.app),
                                                            base_url="http://fixture"))

    def enable_fixture_retrieval(self):
        self.rt.broker.bind_loop(asyncio.get_running_loop())
        self.enterContext(patch.object(self.rt.memory.retriever_v2.embedder, "is_ready", return_value=False))

    def restart(self):
        pack = self.rt.active_pack
        self.rt.memory.retriever_v2.close()
        self.db = TavernDB(self.db.db_path)
        self.rt = AppRuntime(self.db, SessionEventBroker(), TurnEpochGuard(), MemoryManager(self.db), {})
        self.addCleanup(self.rt.memory.retriever_v2.close)
        self.rt.apply_character_pack(pack, resources=({}, {}, []))
        self.client.app.state.rt = self.rt
        self.enable_fixture_retrieval()

    async def submit(self, text="", *, session="main", target=None, outcome="accept", before_event=None,
                     source="chat"):
        received = []

        async def stream(profile, credential, messages, params):
            received.extend(m["content"] for m in messages)
            if before_event is not None:
                before_event()
            if outcome == "reject":
                yield StreamChunk(kind="error", error_message="测试模型拒收")
                return
            if outcome == "cancel":
                reply = await self.http.post("/api/chat/abort", json={"session_id": session})
                self.assertEqual(reply.status_code, 200, reply.text)
            if outcome == "empty":
                yield StreamChunk(kind="done")
                return
            yield StreamChunk(kind="thought_delta", text="考虑一下。")
            if outcome == "late_error":
                yield StreamChunk(kind="error", error_message="已接收后发生错误")
                return
            yield StreamChunk(kind="content_delta", text="我们继续走。")
            yield StreamChunk(kind="done")

        events = self.rt.broker.subscribe(session)
        try:
            with patch("backend.services.turn_runner.get_llm_adapter",
                       return_value=SimpleNamespace(stream_chat=stream)):
                route = "send" if target is None else "regenerate"
                fields = {"text": text, "turn_source": source} if target is None else {"message_id": target}
                reply = await self.http.post("/api/chat/" + route, json={
                    "session_id": session, "enable_tts": False, **fields})
                self.assertEqual(reply.status_code, 200, reply.text)
                async with asyncio.timeout(10):
                    while (event := await events.get())["type"] not in {"turn_error", "turn_completed"}:
                        pass
                if outcome in {"reject", "late_error", "empty"}:
                    self.assertEqual((event["type"], bool(event.get("error"))), ("turn_error", True), event)
                    if outcome == "empty":
                        self.assertEqual(event["code"], "empty")
                elif outcome == "racing_restore":
                    self.assertEqual(event["type"], "turn_completed", event)
                else:
                    self.assertEqual((event["type"], event["cancelled"]),
                                     ("turn_completed", outcome in {"cancel", "restored"}), event)
        finally:
            self.rt.broker.unsubscribe(session, events)
        self.assertTrue(received, event)
        return reply.json()["assistant_message_id"], str(received)
