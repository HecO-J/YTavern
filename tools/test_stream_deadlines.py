"""Timed mock HTTP streams and the UI-only waiting path of a chat turn."""
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from backend.core.events import SessionEventBroker, TurnCancelEvent
from backend.llm.anthropic_compat import AnthropicAdapter
from backend.llm.base import ConnectionProfile, GenerationParams, LLMAdapter, StreamChunk
from backend.llm.contracts import ModelCapabilities, StreamLifecycle
from backend.llm.gemini_compat import GeminiAdapter
from backend.llm.generation import resolve_generation
from backend.llm.openai_compat import OpenAICompatAdapter
from backend.llm.transport import iter_sse_data_lines, iter_sse_events
from backend.services import turn_commit, turn_runner
from backend.services.turn_completion import ReplyText, TurnStream


def frame(obj, name=""):
    event = f"event: {name}\n" if name else ""
    return f"{event}data: {json.dumps(obj)}\n\n".encode()


TEXT = frame({"choices": [{"delta": {"content": "回答。"}}]})
STOP = frame({"choices": [{"finish_reason": "stop"}]})
USAGE = frame({"usage": {"prompt_tokens": 20, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 5},
                         "cache_creation_input_tokens": 6, "completion_tokens_details": {"reasoning_tokens": 4}}})
DONE = b"data: [DONE]\n\n"


class Wire(httpx.AsyncByteStream):
    def __init__(self, packets, hold=False):
        self.packets = packets
        self.hold = hold
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for packet in self.packets:
            if isinstance(packet, Exception):
                raise packet
            elif isinstance(packet, float):
                await asyncio.sleep(packet)
            else:
                self.read += 1
                yield packet
        if self.hold:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def run_stream(self, *packets, adapter=OpenAICompatAdapter, params=None, delay=0, hold=False,
                         messages=None, **profile_options):
        profile = replace(ConnectionProfile(
            "test", "Fixture", base_url="https://example.invalid/v1", provider_type=adapter.capabilities.protocol,
        ), **profile_options)
        params = params or GenerationParams()
        self.statuses = []
        params.on_status = self.statuses.append
        self.wire = Wire(packets, hold)

        async def respond(request):
            self.url, self.headers = str(request.url), request.headers
            self.payload = json.loads(request.content)
            if delay:
                await asyncio.sleep(delay)
            return httpx.Response(200, stream=self.wire)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch(adapter.__module__ + ".build_async_client", return_value=client):
            async def read():
                return [item async for item in adapter().stream_chat(profile, "", messages or [], params)]
            return await asyncio.wait_for(read(), 5)

    async def test_sse_comments_ping_named_events_and_legacy_multiline(self):
        packets = [b":\r\n: keep-alive\r\n\r\nevent: ping\r\n\r\ndata: ping\n\n",
                   b'event: message_delta\r\ndata: {"delta":\r', b'\ndata: {}}\r\n\r\n']
        response = httpx.Response(200, stream=Wire(packets))
        callback = Mock()
        events = [e async for e in iter_sse_events(response, on_heartbeat=callback)]
        self.assertEqual(callback.call_count, 4)
        self.assertEqual(events, [("ping", {})] * 4 + [("message_delta", {"delta": {}})])
        response = httpx.Response(200, stream=Wire(packets))
        self.assertEqual([e async for e in iter_sse_data_lines(response)], ["ping", '{"delta":\n{}}'])

    async def test_slow_headers_do_not_consume_first_token_idle_budget(self):
        chunks = await self.run_stream(.2, TEXT, DONE, delay=.2, timeout_s=.32)
        self.assertEqual(chunks[-1].kind, "done")
        self.assertEqual([s.phase for s in self.statuses], ["waiting_headers", "waiting_first_token"])

    async def test_headers_first_token_and_stream_idle_have_distinct_failure_phases(self):
        pings = [.025, b": keep-alive\n\n"] * 15
        for packets, delay, phase in (([TEXT, DONE], .4, "headers"), (pings, 0, "first_token"),
                                      ([TEXT, *pings, DONE], 0, "stream")):
            with self.subTest(phase=phase):
                chunks = await self.run_stream(*packets, delay=delay, timeout_s=.15)
                self.assertEqual((chunks[-1].error_code, chunks[-1].error_phase), ("timeout", phase))
                if phase == "first_token":
                    self.assertIn("queued", [s.phase for s in self.statuses])
                    self.assertLess(self.wire.read, 15)
                if phase == "stream":
                    self.assertNotIn("queued", [s.phase for s in self.statuses])
                    self.assertTrue(self.wire.closed)

    async def test_finished_without_done_closes_after_grace_even_when_socket_stays_open(self):
        loop = asyncio.get_running_loop()
        start = loop.time()
        chunks = await self.run_stream(TEXT, STOP, USAGE, b": ping\n\n", hold=True, timeout_s=.2)
        self.assertGreaterEqual(loop.time() - start, 2.25)
        self.assertEqual([c.kind for c in chunks], ["content_delta", "usage", "done"])
        self.assertEqual(chunks[-1].finish_reason, "stop")
        self.assertFalse(chunks[-1].usage_incomplete)
        self.assertTrue(self.wire.closed)

    async def test_error_during_grace_is_terminal_even_for_upstream_timeout_codes(self):
        for code, expected in ((408, "timeout"), ("504", "timeout"), (429, "limit"), (500, "limit")):
            for soft in (True, False):
                with self.subTest(code=code, soft=soft):
                    error = {"code": code, "message": "private detail"}
                    packet = frame(error, "error") if soft else frame({"error": error})
                    chunks = await self.run_stream(TEXT, STOP, USAGE, packet, DONE,
                                                   params=GenerationParams(soft_content_char_limit=2 if soft else 0))
                    self.assertEqual((chunks[-1].kind, chunks[-1].error_code, chunks[-1].error_phase),
                                     ("error", expected, "stream"))
                    self.assertNotIn("done", [c.kind for c in chunks])
                    self.assertNotIn("private detail", repr(chunks))
                    self.assertTrue(self.wire.closed)

    async def test_named_errors_and_invalid_frames_never_complete_a_drain(self):
        for data, code in ((b"504", "timeout"), (b"408", "timeout"), (b"429", "limit"), (b"500", "limit"),
                           (b"private detail", None), (b"", None), (b"ping", None), (b"[DONE]", None)):
            packet = b"event: error\ndata: " + data + b"\n\n"
            for limit in (0, 2):
                with self.subTest(data=data, limit=limit):
                    chunks = await self.run_stream(TEXT, STOP, USAGE, packet, DONE,
                                                   params=GenerationParams(soft_content_char_limit=limit))
                    self.assertEqual(chunks[-1].kind, "error")
                    if code:
                        self.assertEqual(chunks[-1].error_code, code)
                    self.assertNotIn("private detail", repr(chunks))
                    self.assertTrue(self.wire.closed)
        for packet in (b'event: error\n\n', b'data: {"error":\n\n',
                       b'event: error\ndata: {"error":\ndata: ' + b"x" * 32768):
            with self.subTest(prefix=packet[:40]):
                chunks = await self.run_stream(TEXT, packet, DONE, params=GenerationParams(soft_content_char_limit=2))
                self.assertEqual(chunks[-1].kind, "error")

    async def test_native_errors_after_finish_fail_during_grace(self):
        for adapter, text, stop in (
            (AnthropicAdapter, frame({"delta": {"type": "text_delta", "text": "ok"}}, "content_block_delta"),
             frame({"delta": {"stop_reason": "end_turn"}}, "message_delta")),
            (GeminiAdapter, frame({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
             frame({"candidates": [{"finishReason": "STOP"}]})),
        ):
            chunks = await self.run_stream(text, stop, frame({"error": {"code": 504}}), DONE, adapter=adapter)
            self.assertEqual((chunks[-1].kind, chunks[-1].error_code), ("error", "timeout"))

    async def test_local_socket_timeout_only_completes_after_a_finish_signal(self):
        for adapter, text, stop in (
            (OpenAICompatAdapter, TEXT, STOP),
            (AnthropicAdapter, frame({"delta": {"type": "text_delta", "text": "ok"}}, "content_block_delta"),
             frame({"delta": {"stop_reason": "end_turn"}}, "message_delta")),
            (GeminiAdapter, frame({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
             frame({"candidates": [{"finishReason": "STOP"}]})),
        ):
            with self.subTest(adapter=adapter):
                chunks = await self.run_stream(text, httpx.ReadTimeout("read"), adapter=adapter)
                self.assertEqual((chunks[-1].kind, chunks[-1].error_code), ("error", "timeout"))
                chunks = await self.run_stream(text, stop, httpx.ReadTimeout("read"), adapter=adapter)
                self.assertEqual(chunks[-1].kind, "done")
                self.assertTrue(chunks[-1].usage_incomplete)

    async def test_abnormal_finish_reasons_never_complete(self):
        for reason, code in (("insufficient_system_resource", "limit"), ("aborted", "interrupted"),
                             ("refusal", "blocked"), ("content_filter", "blocked"), ("error", "interrupted"),
                             ("tool_calls", "unsupported_tool")):
            with self.subTest(reason=reason):
                finish = frame({"choices": [{"finish_reason": reason}]})
                chunks = await self.run_stream(*([] if reason == "tool_calls" else [TEXT]), finish, DONE)
                self.assertEqual((chunks[-1].kind, chunks[-1].error_code), ("error", code))
                self.assertEqual(chunks[-1].finish_reason, reason)
                self.assertNotIn("done", [c.kind for c in chunks])
                self.assertTrue(self.wire.closed)

    async def test_soft_cut_suppresses_late_text_and_thoughts_but_drains_usage(self):
        extra = frame({"choices": [{"delta": {"content": "hidden", "reasoning_content": "hidden"}}]})
        chunks = await self.run_stream(TEXT, extra, STOP, USAGE, DONE,
                                       params=GenerationParams(soft_content_char_limit=2))
        self.assertEqual([c.kind for c in chunks], ["content_delta", "usage", "done"])
        self.assertEqual(chunks[0].text, "回答。")
        self.assertEqual(chunks[-1].finish_reason, "soft_limit")
        self.assertFalse(chunks[-1].usage_incomplete)
        usage = chunks[-2]
        self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens,
                          usage.cache_write_tokens, usage.reasoning_tokens), (20, 5, 9, 6, 4))

    async def test_soft_cut_is_bounded_by_events_and_utf8_bytes_even_inside_one_packet(self):
        # Normalizing both CRLFs to LF before counting would wrongly admit USAGE.
        crlf = b":" + b"x" * (32768 - len(USAGE) - 3) + b"\r\n\r\n"
        for tail in (b": ping\n\n" * 32, b":" + "字".encode() * 11000 + b"\n\n", crlf):
            with self.subTest(size=len(tail)):
                chunks = await self.run_stream(TEXT + tail + USAGE + DONE, params=GenerationParams(soft_content_char_limit=2))
                self.assertEqual([c.kind for c in chunks], ["content_delta", "done"])
                self.assertTrue(chunks[-1].usage_incomplete)
                self.assertEqual(chunks[-1].finish_reason, "soft_limit")
                self.assertTrue(self.wire.closed)

    async def test_soft_cut_keeps_input_totals_when_output_arrives_on_last_allowed_frame(self):
        early = frame({"usage": {"prompt_tokens": 20, "prompt_cache_hit_tokens": 4, "completion_tokens": 1}})
        late = frame({"usage": {"completion_tokens": 9}})
        chunks = await self.run_stream(early, TEXT, *([b": ping\n\n"] * 31), late, DONE,
                                       params=GenerationParams(soft_content_char_limit=2))
        self.assertEqual(self.wire.read, 34)
        self.assertEqual([c.kind for c in chunks], ["content_delta", "usage", "done"])
        usage = chunks[-2]
        self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens), (20, 4, 9))
        self.assertFalse(chunks[-1].usage_incomplete)

    async def test_soft_cut_with_only_preliminary_usage_times_out_as_incomplete_success(self):
        early = frame({"usage": {"prompt_tokens": 20}})
        loop = asyncio.get_running_loop()
        start = loop.time()
        chunks = await self.run_stream(early, TEXT, hold=True, params=GenerationParams(soft_content_char_limit=2))
        self.assertLess(loop.time() - start, 2.25)
        self.assertEqual((chunks[-1].kind, chunks[-1].finish_reason), ("done", "soft_limit"))
        self.assertTrue(chunks[-1].usage_incomplete)
        self.assertTrue(self.wire.closed)

    async def test_chat_uses_frozen_dialect_and_single_length_field(self):
        profile = ConnectionProfile("test", "test", vendor="openai", model_id="gpt-5", thinking_mode="native_on",
                                    extra_body={"max_tokens": 256, "model": "ignore", "stream": False,
                                                "extra_body": {"messages": [], "route": "a"}})
        params = GenerationParams(resolved=resolve_generation(profile, GenerationParams()))
        await self.run_stream(TEXT, DONE, params=params, messages=[{"role": "user", "content": "q"}],
                              base_url="https://example.invalid/api/v3")
        self.assertEqual(self.url, "https://example.invalid/api/v3/chat/completions")
        self.assertEqual(self.payload["max_completion_tokens"], 256)
        self.assertEqual((self.payload["model"], self.payload["route"]), ("gpt-5", "a"))
        self.assertEqual(self.payload["messages"], [{"role": "user", "content": "q"}])
        self.assertTrue(self.payload["stream"])
        self.assertFalse({"max_tokens", "thinking", "temperature", "top_p"} & self.payload.keys())
        await self.run_stream(TEXT, DONE, vendor="custom", model_id="opaque", thinking_mode="native_on",
                              params=GenerationParams(stop=["end"], presence_penalty=.5))
        self.assertEqual(self.payload["max_tokens"], 2048)
        self.assertNotIn("max_completion_tokens", self.payload)
        self.assertNotIn("thinking", self.payload)
        self.assertEqual((self.payload["stop"], self.payload["presence_penalty"]), (["end"], .5))

    async def test_wire_endpoint_matches_selected_model_and_protocol(self):
        root = "https://example.invalid/prefix/v1/"
        await self.run_stream(TEXT, DONE, base_url=root + "responses?tenant=shop")
        self.assertEqual(self.url, root + "chat/completions?tenant=shop")
        self.assertIn("messages", self.payload)
        profile = ConnectionProfile("p", "p", provider_type="gemini", model_id="models/modelB")
        await self.run_stream(DONE, adapter=GeminiAdapter, model_id="modelA",
                              params=GenerationParams(resolved=resolve_generation(profile, GenerationParams())),
                              base_url=root + "models/modelA:streamGenerateContent?tenant=shop&alt=json")
        self.assertEqual(self.url, root + "models/modelB:streamGenerateContent?tenant=shop&alt=sse")

    async def test_anthropic_wire_never_combines_temperature_and_top_p(self):
        for mode, purpose in (("native_off", "chat"), ("auto", "chat"), ("native_on", "chat"),
                              ("native_on", "test_quick")):
            await self.run_stream(DONE, adapter=AnthropicAdapter, model_id="claude-sonnet-4-5",
                                  thinking_mode=mode, params=GenerationParams(purpose=purpose),
                                  extra_body={"temperature": .7, "extra_body": {"top_p": .8}})
            self.assertEqual(self.payload["temperature"], 1.0 if mode == "native_on" and purpose == "chat" else .7)
            self.assertNotIn("top_p", self.payload)

    async def test_anthropic_partial_counts_are_displayable_but_not_calibration_samples(self):
        for initial, final, counts in (
            ({"input_tokens": 8}, {}, (8, 0, 0)),
            ({"cache_read_input_tokens": 9}, {}, (9, 9, 0)),
            ({"cache_read_input_tokens": 9}, {"output_tokens": 3}, (9, 9, 3)),
            ({"input_tokens": 8, "output_tokens": 1}, {"output_tokens": -1}, (8, 0, 1)),
        ):
            with self.subTest(initial=initial, final=final):
                chunks = await self.run_stream(
                    frame({"message": {"usage": initial}}, "message_start"),
                    frame({"delta": {"type": "text_delta", "text": "ok"}}, "content_block_delta"),
                    frame({"delta": {"stop_reason": "end_turn"}, "usage": final}, "message_delta"),
                    frame({}, "message_stop"), adapter=AnthropicAdapter)
                usage, done = chunks[-2:]
                self.assertEqual((usage.kind, done.kind), ("usage", "done"))
                self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens), counts)
                self.assertTrue(usage.usage_incomplete)
                self.assertTrue(done.usage_incomplete)

    async def test_gemini_requires_main_input_and_final_candidate_counts(self):
        for metadata, counts in (
            ({"promptTokenCount": 8}, (8, 0, 0)),
            ({"cachedContentTokenCount": 4, "candidatesTokenCount": 2}, (0, 4, 2)),
            ({"promptTokenCount": 8, "thoughtsTokenCount": 4}, (8, 0, 4)),
            ({"promptTokenCount": 8, "totalTokenCount": 13}, (8, 0, 5)),
        ):
            with self.subTest(metadata=metadata):
                chunks = await self.run_stream(
                    frame({"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}),
                    frame({"usageMetadata": metadata}), DONE, adapter=GeminiAdapter)
                usage, done = chunks[-2:]
                self.assertEqual((usage.kind, done.kind), ("usage", "done"))
                self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens), counts)
                self.assertTrue(usage.usage_incomplete)
                self.assertTrue(done.usage_incomplete)

    async def test_late_native_usage_can_complete_a_partial_report_including_zero(self):
        chunks = await self.run_stream(
            frame({"message": {"usage": {"input_tokens": 0, "cache_read_input_tokens": 3}}}, "message_start"),
            frame({"delta": {"type": "text_delta", "text": "ok"}}, "content_block_delta"),
            frame({"delta": {"stop_reason": "end_turn"}}, "message_delta"),
            frame({"usage": {"output_tokens": 4}}, "message_delta"), frame({}, "message_stop"),
            adapter=AnthropicAdapter)
        self.assertFalse(chunks[-1].usage_incomplete)
        self.assertEqual((chunks[-2].prompt_tokens, chunks[-2].completion_tokens), (3, 4))
        chunks = await self.run_stream(
            frame({"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                   "usageMetadata": {"promptTokenCount": 8}}),
            frame({"usageMetadata": {"candidatesTokenCount": 3}}), DONE, adapter=GeminiAdapter)
        self.assertFalse(chunks[-1].usage_incomplete)
        self.assertEqual((chunks[-2].prompt_tokens, chunks[-2].completion_tokens), (8, 3))

    async def test_native_usage_must_cover_the_last_text_or_thought(self):
        for thought in (False, True):
            delta = ({"type": "thinking_delta", "thinking": "next"} if thought
                     else {"type": "text_delta", "text": "next"})
            for adapter, packets, stop, late in (
                (AnthropicAdapter, [
                    frame({"message": {"usage": {"input_tokens": 8}}}, "message_start"),
                    frame({"delta": {"type": "text_delta", "text": "ok"}}, "content_block_delta"),
                    frame({"usage": {"output_tokens": 2}}, "message_delta"),
                    frame({"delta": delta}, "content_block_delta"),
                ], frame({"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": -1}}, "message_delta"),
                 frame({"usage": {"output_tokens": 5}}, "message_delta")),
                (GeminiAdapter, [
                    frame({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
                    frame({"usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 2}}),
                    frame({"candidates": [{"content": {"parts": [{"text": "next", "thought": thought}]}}]}),
                ], frame({"candidates": [{"finishReason": "STOP"}]}),
                 frame({"usageMetadata": {"candidatesTokenCount": 5}})),
            ):
                for tail, incomplete in (((stop, DONE), True), ((stop, httpx.ReadTimeout("read")), True),
                                         ((late, stop, DONE), False), ((stop, late, DONE), False)):
                    with self.subTest(adapter=adapter, thought=thought, tail=tail):
                        chunks = await self.run_stream(*packets, *tail, adapter=adapter)
                        self.assertEqual(chunks[-1].kind, "done")
                        usage = [c for c in chunks if c.kind == "usage"][-1]
                        self.assertEqual((usage.prompt_tokens, usage.completion_tokens), (8, 2 if incomplete else 5))
                        self.assertIs(usage.usage_incomplete, incomplete)
                        self.assertIs(chunks[-1].usage_incomplete, incomplete)

    async def test_gemini_running_candidate_count_is_not_a_final_output_measurement(self):
        chunks = await self.run_stream(
            frame({"candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                   "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 1}}),
            frame({"candidates": [{"finishReason": "STOP"}]}), DONE, adapter=GeminiAdapter)
        usage, = [ch for ch in chunks if ch.kind == "usage"]
        self.assertEqual((usage.prompt_tokens, usage.completion_tokens), (8, 1))
        self.assertTrue(usage.usage_incomplete)
        self.assertTrue(chunks[-1].usage_incomplete)

    async def test_anthropic_caches_static_system_and_only_last_stable_history_block(self):
        messages = [
            {"role": "system", "content": "L1"}, {"role": "system", "content": "L2"},
            {"role": "user", "content": "first"}, {"role": "assistant", "content": "old"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]},
            {"role": "assistant", "content": " "},
            {"role": "assistant", "content": "partial", "reply_status": "interrupted"},
            {"role": "system", "content": "L4", "_ephemeral_tail": True},
            {"role": "user", "content": [{"type": "text", "text": "current"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]},
        ]
        tools = [{"name": str(n), "cache_control": {"type": "ephemeral"}} for n in range(5)]
        original = deepcopy((messages, tools))
        chunks = await self.run_stream(
            b":\n\n", frame({"message": {"usage": {"input_tokens": 4, "cache_read_input_tokens": 6,
                                                  "cache_creation_input_tokens": 9}}}, "message_start"),
            frame({"delta": {"type": "text_delta", "text": "ok"}}, "content_block_delta"),
            frame({"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}}, "message_delta"),
            frame({}, "message_stop"), adapter=AnthropicAdapter, messages=messages, model_id="claude-sonnet-4-6",
            thinking_mode="native_on", extra_body={"tools": tools, "reasoning_effort": "high"},
        )
        self.assertEqual(self.url, "https://example.invalid/v1/messages")
        self.assertNotIn("anthropic-beta", self.headers)
        self.assertEqual(self.payload["thinking"], {"type": "adaptive"})
        self.assertEqual(self.payload["output_config"], {"effort": "high"})
        ephemeral = {"type": "ephemeral"}
        self.assertEqual(self.payload["system"], [{"type": "text", "text": "L1\n\nL2", "cache_control": ephemeral}])
        turns = self.payload["messages"]
        self.assertEqual(turns[-2]["content"][1], {"type": "text", "text": "two", "cache_control": ephemeral})
        self.assertEqual(str(turns).count("cache_control"), 1)
        self.assertLessEqual(str(self.payload).count("cache_control"), 4)
        self.assertNotIn("cache_control", str(turns[-1]))
        self.assertIn("L4", str(turns[-1]))
        self.assertEqual((messages, tools), original)
        self.assertIn("queued", [s.phase for s in self.statuses])
        self.assertEqual(chunks[-1].finish_reason, "end_turn")
        usage = chunks[-2]
        self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.cache_write_tokens, usage.completion_tokens),
                         (19, 6, 9, 3))

    async def test_anthropic_manual_budget_and_explicit_beta_only(self):
        for budget in (1023, 1300, 1500):
            with self.subTest(budget=budget):
                await self.run_stream(DONE, adapter=AnthropicAdapter, model_id="claude-sonnet-4-5",
                                      thinking_mode="native_on", params=GenerationParams(max_tokens=1500),
                                      extra_body={"thinking": {"type": "enabled", "budget_tokens": budget}})
                self.assertEqual(self.payload["max_tokens"], 1500)
                self.assertNotIn("anthropic-beta", self.headers)
                if budget == 1300:
                    self.assertEqual(self.payload["thinking"], {"type": "enabled", "budget_tokens": 1300})
                else:
                    self.assertNotEqual(self.payload.get("thinking", {}).get("type"), "enabled")
        profile = ConnectionProfile("a", "a", provider_type="anthropic", extra_headers={"Anthropic-Beta": "feature"})
        resolved = replace(resolve_generation(profile, GenerationParams()), long_context_beta="explicit")
        await self.run_stream(DONE, adapter=AnthropicAdapter, params=GenerationParams(resolved=resolved))
        self.assertEqual(self.headers["anthropic-beta"], "feature,explicit")

    async def test_gemini_level_budget_and_usage(self):
        for mid, key in (("gemini-2.5-flash", "thinkingBudget"), ("gemini-3-flash", "thinkingLevel")):
            with self.subTest(model=mid):
                chunks = await self.run_stream(
                    frame({"type": "ping"}),
                    frame({"candidates": [{"content": {"parts": [{"text": "note", "thought": True}, {"text": "ok"}]},
                                            "finishReason": "STOP"}]}),
                    frame({"usageMetadata": {"cachedContentTokenCount": 4, "promptTokenCount": 10,
                                             "thoughtsTokenCount": 6, "candidatesTokenCount": 2}}),
                    adapter=GeminiAdapter, model_id=mid, thinking_mode="native_on",
                )
                config = self.payload["generationConfig"]["thinkingConfig"]
                self.assertEqual(set(config), {key, "includeThoughts"})
                self.assertTrue(config["includeThoughts"])
                self.assertTrue(self.url.endswith(f"/models/{mid}:streamGenerateContent?alt=sse"))
                self.assertIn("queued", [s.phase for s in self.statuses])
                self.assertEqual([c.kind for c in chunks], ["thought_delta", "content_delta", "usage", "done"])
                usage = chunks[-2]
                self.assertEqual((usage.cached_tokens, usage.completion_tokens, usage.reasoning_tokens), (4, 8, 6))

    async def test_native_refusals_are_blocked(self):
        for reason in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT"):
            chunks = await self.run_stream(frame({"candidates": [{"finishReason": reason}]}), adapter=GeminiAdapter)
            self.assertEqual(chunks[-1].error_code, "blocked")
        chunks = await self.run_stream(frame({"delta": {"stop_reason": "refusal"}}, "message_delta"),
                                       frame({}, "message_stop"), adapter=AnthropicAdapter)
        self.assertEqual(chunks[-1].error_code, "blocked")


class TurnStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.broker = SessionEventBroker()
        self.events = []

        def publish(event):
            self.events.append(event)
            self.broker._enqueue_nowait("s", event)

        ctx = SimpleNamespace(
            automatic=False, prepared_after="", turn_source="chat", turn_id=17, epoch=2, branch_id="b",
            asst_msg_id="m", asst_swipe_id="sw", swipe_index=0, playback_client="", track_playback=False,
            cancelled=lambda: False, publish=publish, cancel_ev=TurnCancelEvent(),
        )
        self.accept = Mock()
        self.speech = Mock(want_tts=False, dispatch=AsyncMock())
        self.speech.parser_options.return_value = {}
        self.profile = ConnectionProfile("fixture", "Fixture", base_url="http://localhost")
        bundle = {"config": {}, "preset": {}, "profile": self.profile, "on_model_accept": self.accept}
        self.stream = TurnStream(ctx)
        compiled = SimpleNamespace(messages=[{"role": "user", "content": "q"}], total_estimated_tokens=123)
        with patch.object(turn_runner, "TurnSpeech", return_value=self.speech), \
                patch.object(turn_runner, "get_profile_api_key", return_value=""):
            self.args = turn_runner._start_reply(self.stream, bundle, compiled)

    async def test_heartbeats_are_throttled_and_cannot_accept_or_speak(self):
        case = self

        class Waiting(LLMAdapter):
            async def _stream_chat(self, profile, api_key, messages, params):
                case.assertEqual(params.resolved.purpose, "chat")
                case.assertEqual(params.request_id, case.stream.request_id)
                case.assertRegex(params.request_id, r"^[a-f0-9]{24}$")
                yield StreamLifecycle("headers_received", elapsed_ms=20)
                for ms in (100, 1100, 4100, 5100):
                    yield StreamLifecycle("heartbeat", elapsed_ms=ms)
                yield StreamChunk(kind="usage", prompt_tokens=10, cache_write_tokens=5, reasoning_tokens=3)
                case.accept.assert_not_called()
                case.speech.dispatch.assert_not_awaited()
                snap = case.broker.current_reply("s")
                case.assertEqual((snap["waiting_phase"], snap["waiting_elapsed_ms"]), ("queued", 5100))
                yield StreamChunk(kind="thought_delta", text="note")
                case.accept.assert_called_once_with()
                case.assertNotIn("waiting_phase", case.broker.current_reply("s"))
                yield StreamChunk(kind="content_delta", text="ok")
                yield StreamChunk(kind="done", finish_reason="soft_limit", usage_incomplete=True)

        with patch.object(turn_runner, "get_llm_adapter", return_value=Waiting()):
            await turn_runner._receive_reply(*self.args)
        statuses = [e for e in self.events if e["type"] == "turn_status"]
        self.assertEqual([e["phase"] for e in statuses],
                         ["waiting_headers", "waiting_first_token", "queued", "queued", "reasoning"])
        self.assertEqual(statuses[-2], {"type": "turn_status", "phase": "queued", "elapsed_ms": 5100,
                                       "turn_id": 17, "epoch": 2, "branch_id": "b", "message_id": "m", "swipe_id": "sw"})
        self.accept.assert_called_once_with()
        self.assertEqual(self.stream.usage_info, {"prompt_tokens": 10, "cached_tokens": 0, "completion_tokens": 0})
        self.assertTrue(self.stream.usage_incomplete)
        self.assertEqual(self.stream.finish_reason, "soft_limit")
        self.stream.publish_cancelled()
        self.assertIsNone(self.broker.current_reply("s"))

    async def test_only_nonblank_model_output_or_legacy_done_alone_accepts(self):
        for chunks, expected in (
            ([StreamChunk("done")], 1),
            ([StreamChunk("usage", prompt_tokens=5), StreamChunk("done")], 0),
            ([StreamChunk("content_delta", text=" \r\n"), StreamChunk("thought_delta", text="\t"),
              StreamChunk("done")], 0),
            ([StreamChunk("content_delta", text="answer"), StreamChunk("done")], 1),
            ([StreamChunk("thought_delta", text="note"), StreamChunk("content_delta", text="answer"),
              StreamChunk("done")], 1),
        ):
            async def stream(*args):
                for chunk in chunks:
                    yield chunk

            with self.subTest(chunks=chunks), patch.object(turn_runner, "get_llm_adapter",
                                                          return_value=SimpleNamespace(stream_chat=stream)):
                self.accept.reset_mock()
                self.args[0].bundle["on_model_accept"] = self.accept
                self.stream.model_started = False
                await turn_runner._receive_reply(*self.args)
                self.assertEqual(self.accept.call_count, expected)

    async def test_usage_reaches_live_and_completed_events_without_extra_database_keys(self):
        class Metered(LLMAdapter):
            async def _stream_chat(self, *args):
                yield StreamChunk("content_delta", text="ok")
                yield StreamChunk("usage", prompt_tokens=16, cached_tokens=4, cache_write_tokens=2,
                                  usage_incomplete=True)
                yield StreamChunk("usage", prompt_tokens=16, cached_tokens=4, completion_tokens=9,
                                  cache_write_tokens=2, reasoning_tokens=5)
                yield StreamChunk("done")

        with patch.object(turn_runner, "get_llm_adapter", return_value=Metered()):
            await turn_runner._receive_reply(*self.args)
        stored = {"prompt_tokens": 16, "cached_tokens": 4, "completion_tokens": 9}
        public = {**stored, "cache_write_tokens": 2, "reasoning_tokens": 5}
        self.assertEqual(self.stream.usage_info, stored)
        self.assertFalse(self.stream.usage_incomplete)
        first, last = [e for e in self.events if e["type"] == "usage"]
        self.assertTrue(first["usage_incomplete"])
        self.assertEqual(first["usage"]["completion_tokens"], 0)
        self.assertEqual((last["turn_id"], last["message_id"], last["swipe_id"]), (17, "m", "sw"))
        self.assertEqual(last["usage"], public)
        self.assertEqual(self.broker.current_reply("s")["usage"], public)
        self.speech.speech_plan = []
        self.stream.complete(ReplyText("", "ok", "ok"), self.speech, None, "")
        self.assertEqual(self.events[-1]["type"], "turn_completed")
        self.assertEqual(self.events[-1]["usage"], public)
        self.assertFalse(self.events[-1]["usage_incomplete"])
        self.assertEqual(self.stream.usage_info, stored)

    async def test_partial_usage_survives_grace_but_cannot_train_calibration(self):
        class Partial(LLMAdapter):
            async def _stream_chat(self, *args):
                yield StreamChunk("content_delta", text="ok")
                yield StreamChunk("usage", prompt_tokens=23, cache_write_tokens=4, usage_incomplete=True)
                yield StreamLifecycle("tail_grace", grace_s=.2)
                await asyncio.Event().wait()

        with patch.object(turn_runner, "get_llm_adapter", return_value=Partial()):
            await turn_runner._receive_reply(*self.args)
        self.assertTrue(self.stream.usage_incomplete)
        self.assertEqual(self.stream.usage_info["prompt_tokens"], 23)
        reply = self.args[0]
        reply.ctx.rt = Mock()
        reply.ctx.rt.db.maintenance.connection.return_value = nullcontext()
        reply.ctx.restore_revision = reply.ctx.rt.db.maintenance.restore_revision
        self.assertTrue(turn_commit._calibrate(reply))
        reply.ctx.rt.memory_repo.record_token_calibration.assert_not_called()

    def test_request_uses_fitted_input_for_gateway_beta_and_falls_back_only_without_report(self):
        profile = replace(self.profile, provider_type="anthropic", vendor="anthropic",
                          capabilities=ModelCapabilities(long_context_mode="gateway_beta"))
        for layers, report, expected in ((150000, 200001, True), (220000, 200000, False), (220000, None, True)):
            with self.subTest(report=report), patch.object(turn_runner, "TurnSpeech", return_value=self.speech), \
                    patch.object(turn_runner, "get_profile_api_key", return_value=""):
                compiled = SimpleNamespace(total_estimated_tokens=layers,
                                           messages=[{"role": "user", "content": [
                                               {"type": "text", "text": "🍊" * 5000},
                                               {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]}])
                bundle = {"config": {}, "preset": {}, "profile": profile}
                if report is not None:
                    bundle["context_budget"] = {"estimated_input": report}
                _, _, params = turn_runner._start_reply(self.stream, bundle, compiled)
                self.assertEqual(bool(params.resolved.long_context_beta), expected)
                self.assertEqual("anthropic-beta" in params.resolved.extra_headers, expected)

    async def test_heartbeat_only_failure_logs_before_save_and_never_accepts(self):
        class Rejected(LLMAdapter):
            async def _stream_chat(self, *args):
                yield StreamLifecycle("headers_received")
                yield StreamLifecycle("heartbeat")
                yield StreamChunk(kind="error", error_code="limit", finish_reason="insufficient_system_resource",
                                  error_message="private upstream data")

        log = Mock()

        def save(*args):
            self.assertTrue(log.error.called)
            self.assertIn("elapsed_ms", str(log.error.call_args))
            self.assertNotIn("turn_error", [e["type"] for e in self.events])
            return "", []

        with patch.object(turn_runner, "get_llm_adapter", return_value=Rejected()), \
                patch.object(self.stream, "_save_interrupted_reply", side_effect=save) as writer:
            with self.assertRaises(RuntimeError) as caught:
                await turn_runner._receive_reply(*self.args)
            await self.stream.fail(caught.exception, log, Mock())
        self.accept.assert_not_called()
        self.speech.dispatch.assert_not_awaited()
        writer.assert_called_once()
        self.assertIsNone(self.broker.current_reply("s"))
        error, = [e for e in self.events if e["type"] == "turn_error"]
        self.assertEqual((error["code"], error["phase"], error["finish_reason"], error["retryable"]),
                         ("limit", "first_token", "insufficient_system_resource", True))
        self.assertNotIn("private upstream", str(log.mock_calls) + str(error))

    def test_keyless_loopback_vendor_and_per_profile_policy(self):
        remote = replace(self.profile, base_url="https://example.invalid")
        self.assertFalse(turn_runner._requires_key(self.profile, {"config": {}}))
        self.assertTrue(turn_runner._requires_key(remote, {"config": {}}))
        self.assertFalse(turn_runner._requires_key(replace(remote, requires_key=False), {"config": {}}))
        self.assertFalse(turn_runner._requires_key(replace(remote, vendor="ollama"), {"config": {}}))
        config = {"providers": [{"id": "other", "requires_key": True}, {"id": remote.id, "requires_key": False}]}
        self.assertFalse(turn_runner._requires_key(remote, {"config": config}))

    def test_remote_keyless_profile_can_start_but_required_profile_rejects_missing_key(self):
        remote = replace(self.profile, base_url="https://example.invalid", requires_key=False)
        bundle = {"config": {}, "preset": {}, "profile": remote}
        with patch.object(turn_runner, "TurnSpeech", return_value=self.speech), \
                patch.object(turn_runner, "get_profile_api_key", return_value=""):
            _, key, _ = turn_runner._start_reply(self.stream, bundle, self.args[0].compiled)
            self.assertEqual(key, "")
            bundle["profile"] = replace(remote, requires_key=True)
            with self.assertRaisesRegex(RuntimeError, "key_missing"):
                turn_runner._start_reply(self.stream, bundle, self.args[0].compiled)
