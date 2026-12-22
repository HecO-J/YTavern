import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend.llm.anthropic_compat import AnthropicAdapter
from backend.llm.base import ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.gemini_compat import GeminiAdapter
from backend.llm.openai_compat import OpenAICompatAdapter
from backend.llm.registry import fetch_remote_models
from backend.llm.transport import iter_sse_data_lines


class Wire(httpx.AsyncByteStream):
    def __init__(self, chunks, hold_open=None):
        self.chunks = chunks
        self.hold_open = hold_open

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.hold_open:
            await self.hold_open.wait()


OPENAI = (OpenAICompatAdapter,
          {"choices": [{"delta": {"content": "hello"}}]},
          {"choices": [{"delta": {}, "finish_reason": "stop"}]})
ANTHROPIC = (AnthropicAdapter,
             {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}},
             {"type": "message_stop"})
GEMINI = (GeminiAdapter,
          {"candidates": [{"content": {"parts": [{"text": "hello"}]}}]},
          {"candidates": [{"finishReason": "STOP"}]})


class ModelStreamTests(unittest.IsolatedAsyncioTestCase):
    async def list_models(self, respond, protocol="openai_compat"):
        transport = httpx.MockTransport(respond)
        with patch("backend.llm.registry.build_async_client", return_value=httpx.AsyncClient(transport=transport)):
            return await fetch_remote_models(protocol, "http://example.invalid")

    async def test_model_catalogues_normalize_duplicate_ids_and_keep_version_fallback(self):
        requested = []
        def catalog(request):
            requested.append(request.url.path)
            if request.url.path == "/models":
                return httpx.Response(404)
            return httpx.Response(200, json={"data": [
                {"id": "chat", "name": "Chat"}, {"id": "chat"}, {"id": "reader", "context_window": "4096"}
            ]})
        result = await self.list_models(catalog)
        self.assertEqual(requested, ["/models", "/v1/models"])
        self.assertEqual([m["id"] for m in result], ["chat", "reader"])
        self.assertEqual(result[0]["name"], "Chat")
        self.assertEqual(result[1]["context_window"], 4096)
        result = await self.list_models(lambda _: httpx.Response(200, json={
            "models": [{"name": "models/sample", "supportedGenerationMethods": ["generateContent"]},
                       {"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]}]}), "gemini")
        self.assertEqual([m["id"] for m in result], ["sample"])
        result = await self.list_models(lambda _: httpx.Response(200, json={"data": [{"id": "alpha"}]}), "anthropic")
        self.assertEqual([m["id"] for m in result], ["alpha"])

    async def test_model_catalogue_stops_reading_errors_and_oversized_or_malformed_payloads(self):
        class LargeWire(httpx.AsyncByteStream):
            def __init__(self):
                self.closed = False
                self.chunks = 0
            async def __aiter__(self):
                for _ in range(40):
                    self.chunks += 1
                    yield b" " * (1 << 20)
            async def aclose(self):
                self.closed = True
        for status in (200, 401):
            stream = LargeWire()
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, "过大|密钥"):
                await self.list_models(lambda _: httpx.Response(status, stream=stream))
            self.assertTrue(stream.closed)
            self.assertLessEqual(stream.chunks, 17 if status == 200 else 1)
        for malformed in ({"error": "private"}, {"data": [None]}, {"data": "oops"}):
            with self.subTest(malformed=malformed), self.assertRaisesRegex(RuntimeError, "无法读懂"):
                await self.list_models(lambda _: httpx.Response(200, json=malformed))

    async def events(self, protocol, *frames, params=None, payloads=None):
        adapter_type = protocol[0]
        lines = [f"data: {item if isinstance(item, str) else json.dumps(item)}\n\n".encode() for item in frames]
        def respond(request):
            if payloads is not None:
                payloads.append(json.loads(request.content))
            return httpx.Response(200, stream=Wire(lines))

        transport = httpx.MockTransport(respond)
        with patch(adapter_type.__module__ + ".build_async_client",
                   return_value=httpx.AsyncClient(transport=transport)):
            args = (ConnectionProfile(id="example", name="Example", base_url="http://example.invalid"),
                    "private-test-value", [{"role": "user", "content": "hello"}], params or GenerationParams())
            return [chunk async for chunk in adapter_type().stream_chat(*args)]

    async def test_split_crlf_and_multiline_data_delivered_while_open(self):
        hold = asyncio.Event()
        wire = Wire([b"\xef\xbb\xbf: comment\r\ndata: first\r", b"\ndata:  second\r\n\r", b"\n"], hold)
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=wire))
        async with httpx.AsyncClient(transport=transport) as client:
            async with client.stream("GET", "http://example.invalid") as response:
                events = iter_sse_data_lines(response)
                try:
                    first = await asyncio.wait_for(anext(events), 1)
                    self.assertEqual("first\n second", first)
                finally:
                    hold.set()
                    await events.aclose()

    async def test_truncated_empty_and_no_visible_reply_are_errors(self):
        for protocol in (OPENAI, ANTHROPIC, GEMINI):
            for frames in ([], [protocol[1]], [protocol[2]]):
                with self.subTest(protocol=protocol[0].__name__, frames=frames):
                    chunks = await self.events(protocol, *frames)
                    self.assertEqual(chunks[-1].kind, "error")
                    self.assertNotIn("done", [chunk.kind for chunk in chunks])

    async def test_protocol_errors_after_partial_output_fail_and_redact(self):
        failures = ((OPENAI, {"error": {"message": "failed private-test-value"}}, OPENAI[2]),
                    (OPENAI, {"choices": [{"finish_reason": "error"}]}, "[DONE]"),
                    (ANTHROPIC, {"type": "error", "error": {"message": "failed private-test-value"}}, ANTHROPIC[2]),
                    (GEMINI, {"error": {"message": "failed private-test-value"}}, GEMINI[2]),
                    (GEMINI, {"promptFeedback": {"blockReason": "SAFETY"}}, GEMINI[2]),
                    (GEMINI, {"candidates": [{"finishReason": "SAFETY"}]}, "[DONE]"))
        for protocol, failure, end in failures:
            with self.subTest(protocol=protocol[0].__name__, failure=failure):
                chunks = await self.events(protocol, protocol[1], failure, end)
                self.assertEqual(chunks[-1].kind, "error")
                self.assertNotIn("private-test-value", chunks[-1].error_message)

    async def test_native_completion_and_compatible_done_sentinel(self):
        for protocol, finish in ((OPENAI, OPENAI[2]), (OPENAI, "[DONE]"),
                                 (ANTHROPIC, ANTHROPIC[2]), (GEMINI, GEMINI[2])):
            with self.subTest(protocol=protocol[0].__name__, finish=finish):
                chunks = await self.events(protocol, protocol[1], finish)
                self.assertEqual("hello", "".join(c.text for c in chunks if c.kind == "content_delta"))
                self.assertEqual(chunks[-1].kind, "done")
        chunks = await self.events(ANTHROPIC, ANTHROPIC[1],
                                   {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}, ANTHROPIC[2])
        self.assertEqual(chunks[-1].finish_reason, "max_tokens")

    async def test_anthropic_respects_explicit_short_output_budget(self):
        payloads = []
        await self.events(ANTHROPIC, ANTHROPIC[1], ANTHROPIC[2],
                          params=GenerationParams(max_tokens=256), payloads=payloads)
        self.assertEqual(payloads[0]["max_tokens"], 256)

    async def test_gemini_partial_generation_options_preserve_the_output_reservation(self):
        for override, expected in (({"topK": 22}, 256), ({"topK": 22, "maxOutputTokens": 512}, 512)):
            payloads = []
            params = GenerationParams(max_tokens=256, extra_params={"generationConfig": override})
            await self.events(GEMINI, GEMINI[1], GEMINI[2], params=params, payloads=payloads)
            config = payloads[0]["generationConfig"]
            self.assertEqual(config["maxOutputTokens"], expected)
            self.assertEqual(config["topK"], 22)
            self.assertEqual(config["temperature"], params.temperature)

    async def test_usage_counts_full_input_and_only_cache_reads_as_hits(self):
        cases = (
            (ANTHROPIC, [
                {"type": "message_start", "message": {"usage": {
                    "input_tokens": 11, "cache_creation_input_tokens": 29,
                    "cache_read_input_tokens": 60, "output_tokens": 1}}},
                ANTHROPIC[1],
                {"type": "message_delta", "usage": {"input_tokens": 11, "output_tokens": 9}},
                {"type": "message_delta", "usage": {"output_tokens": 17}},
            ]),
            (GEMINI, [
                {**GEMINI[1], "usageMetadata": {"promptTokenCount": 98, "cachedContentTokenCount": 60,
                                              "candidatesTokenCount": 3}},
                {"usageMetadata": {"candidatesTokenCount": 12, "thoughtsTokenCount": 5,
                                   "toolUsePromptTokenCount": 2, "totalTokenCount": 117}},
            ]),
            (GEMINI, [
                {**GEMINI[1], "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 60}},
                {"usageMetadata": {"totalTokenCount": 117}},
            ]),
            (OPENAI, [
                {**OPENAI[1], "usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 60}}},
                {"usage": {"completion_tokens": 17, "completion_tokens_details": {"reasoning_tokens": 5}}},
            ]),
            (OPENAI, [
                {**OPENAI[1], "usage": {"prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40,
                                        "completion_tokens": 17}},
            ]),
        )
        for protocol, frames in cases:
            with self.subTest(protocol=protocol[0].__name__, frames=frames):
                chunks = await self.events(protocol, *frames, protocol[2])
                self.assertEqual(chunks[-1].kind, "done")
                usage = [chunk for chunk in chunks if chunk.kind == "usage"][-1]
                self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens), (100, 60, 17))

    async def test_invalid_optional_usage_does_not_lose_the_reply_or_previous_totals(self):
        frames = [
            {**OPENAI[1], "usage": {"prompt_tokens": "45", "prompt_cache_hit_tokens": 35}},
            {"usage": {"prompt_tokens": None, "prompt_cache_hit_tokens": -1, "completion_tokens": "n/a"}},
            {"usage": {"prompt_tokens_details": "bad", "completion_tokens": 13}},
        ]
        chunks = await self.events(OPENAI, *frames, OPENAI[2])
        self.assertEqual(chunks[-1].kind, "done")
        usage = [chunk for chunk in chunks if chunk.kind == "usage"][-1]
        self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens), (45, 35, 13))

    async def test_connection_test_requires_a_real_reply(self):
        from backend.routes import providers

        adapter = AsyncMock()
        adapter.complete_once.return_value = {"content": "", "thought": "", "usage": {}}
        cfg = ConnectionProfile(id="example", name="Example")
        with patch.object(providers, "load_user_config", return_value={}), \
             patch.object(providers, "resolve_connection_from_config", return_value=({}, cfg)), \
             patch.object(providers, "get_profile_api_key", return_value=""), \
             patch.object(providers, "get_llm_adapter", return_value=adapter):
            response = await providers.test_provider_connection("example")
        self.assertFalse(response["ok"])
        self.assertNotIn("reply", response)

    async def test_error_body_is_bounded_and_never_repeats_private_user_content(self):
        for adapter_type, *_ in (OPENAI, ANTHROPIC, GEMINI):
            class ErrorBody(httpx.AsyncByteStream):
                count = 0
                closed = False

                async def __aiter__(self):
                    for _ in range(100):
                        self.count += 1
                        yield "输入回显，私密的对话".encode() + b" " * 8192

                async def aclose(self):
                    self.closed = True

            body = ErrorBody()
            transport = httpx.MockTransport(lambda _: httpx.Response(429, stream=body))
            with self.subTest(adapter=adapter_type.__name__), patch(
                adapter_type.__module__ + ".build_async_client", return_value=httpx.AsyncClient(transport=transport)
            ):
                stream = adapter_type().stream_chat(ConnectionProfile(id="p", name="p"), "", [], GenerationParams())
                failure = await anext(stream)
                try:
                    self.assertEqual(failure.kind, "error")
                    self.assertIn("429", failure.error_message)
                    self.assertNotIn("私密", failure.error_message)
                    self.assertLess(body.count, 3)
                    self.assertTrue(body.closed, "the terminal event must not pin the connection")
                finally:
                    await stream.aclose()

    async def test_stream_heartbeats_cannot_extend_first_token_deadline_forever(self):
        class Keepalive(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    await asyncio.sleep(.005)
                    yield b": ping\n\n"

        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Keepalive()))
        with patch(OPENAI[0].__module__ + ".build_async_client", return_value=httpx.AsyncClient(transport=transport)):
            profile = ConnectionProfile(id="p", name="p", timeout_s=.08)
            stream = OPENAI[0]().stream_chat(profile, "", [], GenerationParams())
            failure = await asyncio.wait_for(anext(stream), 1)
            self.assertEqual(failure.kind, "error")
            self.assertIn("超时", failure.error_message)
            await stream.aclose()

    async def test_thought_progress_cannot_extend_first_reply_forever(self):
        class Thinking(LLMAdapter):
            async def _stream_chat(self, *args):
                for _ in range(48):
                    await asyncio.sleep(.015)
                    yield StreamChunk(kind="thought_delta", text="思考")
                yield StreamChunk(kind="content_delta", text="迟到")
                yield StreamChunk(kind="done")
        profile = ConnectionProfile(id="p", name="p", timeout_s=.12)
        chunks = [chunk async for chunk in Thinking().stream_chat(profile, "", [], GenerationParams())]
        self.assertEqual(chunks[-1].kind, "error")
        self.assertIn("思考", chunks[-1].error_message)
        self.assertNotIn("迟到", str(chunks))

    async def test_thought_budget_is_checked_before_forwarding_and_allows_deep_mode(self):
        class Thinking(LLMAdapter):
            async def _stream_chat(self, *args):
                for _ in range(3):
                    yield StreamChunk(kind="thought_delta", text="思" * 65536)
                yield StreamChunk(kind="content_delta", text="回答")
                yield StreamChunk(kind="done")
        profile = ConnectionProfile(id="p", name="p")
        chunks = [chunk async for chunk in Thinking().stream_chat(profile, "", [], GenerationParams())]
        self.assertEqual([chunk.kind for chunk in chunks], ["thought_delta", "thought_delta", "error"])
        profile.extra_body = {"reasoning_effort": "max"}
        chunks = [chunk async for chunk in Thinking().stream_chat(profile, "", [], GenerationParams())]
        self.assertEqual(chunks[-1].kind, "done")

    async def test_only_whitespace_is_not_stream_progress(self):
        class EmptyDeltas(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(16):
                    await asyncio.sleep(.01)
                    yield frame

        for adapter, event in (
            (OPENAI[0], {"choices": [{"delta": {"content": " "}}]}),
            (ANTHROPIC[0], {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "\n"}}),
            (GEMINI[0], {"candidates": [{"content": {"parts": [{"text": "\t", "thought": True}]}}]}),
        ):
            frame = f"data: {json.dumps(event)}\n\n".encode()
            transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=EmptyDeltas()))
            with self.subTest(protocol=adapter.__name__), patch(
                adapter.__module__ + ".build_async_client", return_value=httpx.AsyncClient(transport=transport)
            ):
                profile = ConnectionProfile(id="p", name="p", timeout_s=.08)
                chunks = [ch async for ch in adapter().stream_chat(profile, "", [], GenerationParams())]
                self.assertEqual(chunks[-1].kind, "error")
                self.assertIn("超时", chunks[-1].error_message)

    async def test_whitespace_in_a_normal_reply_is_not_trimmed(self):
        frames = [{"choices": [{"delta": {"content": piece}}]} for piece in ("hello", " ", "world", "\n", "!")]
        chunks = await self.events(OPENAI, *frames, OPENAI[2])
        self.assertEqual("".join(chunk.text for chunk in chunks), "hello world\n!")
        self.assertEqual(chunks[-1].kind, "done")

    async def test_sse_numeric_errors_keep_safe_http_diagnostics(self):
        from backend.llm.failures import model_failure

        for protocol in (OPENAI, ANTHROPIC, GEMINI):
            for code, expected in ((429, "limit"), ("402", "billing"), (503, "limit"), (504, "timeout")):
                error = {"type": "error", "error": {"code": code, "message": "private upstream context"}}
                with self.subTest(protocol=protocol[0].__name__, code=code):
                    chunks = await self.events(protocol, error)
                    self.assertEqual(chunks[-1].kind, "error")
                    failure = model_failure(chunks[-1].error_message)
                    self.assertEqual(failure.code, expected)
                    self.assertEqual(failure.status, int(code))
                    self.assertNotIn("private upstream", chunks[-1].error_message)
        self.assertEqual(model_failure({"code": 429, "message": "insufficient_quota"}).code, "billing")
        self.assertEqual(model_failure({"code": "429 extra text"}).status, 0)
        self.assertEqual(model_failure({"code": "401"}, 403).status, 403)

    async def test_provider_sse_errors_are_classified_without_echoing_input(self):
        for protocol, event in ((OPENAI, {}), (ANTHROPIC, {"type": "error"}), (GEMINI, {})):
            result = await self.events(protocol, {**event, "error": {"message": "context_length_exceeded 私有原文"}})
            self.assertEqual(result[-1].kind, "error")
            self.assertNotIn("私有原文", result[-1].error_message)
            self.assertIn("过长", result[-1].error_message)

    async def test_malformed_frames_cannot_silently_drop_tokens_and_claim_success(self):
        for protocol in (OPENAI, ANTHROPIC, GEMINI):
            result = await self.events(protocol, protocol[1], '{"broken"', protocol[2])
            self.assertEqual(result[-1].kind, "error")

    async def test_oversize_event_is_rejected_before_the_delimiter(self):
        wire = Wire([b"data: ", *([b"x" * 65536] * 40)], asyncio.Event())
        response = httpx.Response(200, stream=wire)
        with self.assertRaisesRegex(ValueError, "过大"):
            await asyncio.wait_for(anext(iter_sse_data_lines(response)), 1)

    async def test_clients_reuse_verified_tls_defaults_but_never_reuse_session_state(self):
        import ssl
        from backend.llm.transport import build_async_client

        async with build_async_client() as first, build_async_client() as second:
            first.cookies.set("conversation", "one")
            first.headers["X-Session"] = "one"
            self.assertFalse(second.cookies)
            self.assertNotIn("X-Session", second.headers)
            self.assertIsNot(first._transport, second._transport)
            tls = first._transport._pool._ssl_context
            self.assertIs(tls, second._transport._pool._ssl_context)
            self.assertTrue(tls.check_hostname)
            self.assertEqual(tls.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(tls.get_ca_certs())
