"""Responses wire format and completion semantics, with no network access."""
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

import httpx

from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.generation import resolve_generation
from backend.llm.openai_responses import OpenAIResponsesAdapter
from tools.test_model_stream_completion import Wire


def event(name, **fields):
    # Deliberately no type in the JSON. The SSE name must survive packet splits.
    return f"event: {name}\r\ndata: {json.dumps(fields)}\r\n\r\n".encode()


TEXT = event("response.output_text.delta", delta="answer")
DONE = event("response.completed", response={"usage": {
    "input_tokens": 100, "input_tokens_details": {"cached_tokens": 37},
    "output_tokens": 24, "output_tokens_details": {"reasoning_tokens": 12},
}})


class ResponsesTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, *events, messages=None, params=None, **overrides):
        profile = replace(ConnectionProfile(
            "fixture", "Fixture", provider_type="openai_responses", vendor="openai",
            base_url="https://example.invalid/gateway/v1/chat/completions", model_id="gpt-5",
        ), **overrides)
        wire = b"".join(events)
        self.statuses = []
        params = params or GenerationParams()
        params.on_status = self.statuses.append

        def respond(request):
            self.url = str(request.url)
            self.body = json.loads(request.content)
            self.headers = request.headers
            return httpx.Response(200, stream=Wire([wire[:7], wire[7:32], wire[32:]]))

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("backend.llm.openai_responses.build_async_client", return_value=client):
            return [c async for c in OpenAIResponsesAdapter().stream_chat(profile, "fixture-key", messages or [], params)]

    async def test_stateless_body_uses_only_leading_instructions_and_preserves_images(self):
        image = "data:image/png;base64,YQ=="
        messages = [
            {"role": "system", "content": "L1"},
            {"role": "system", "content": [{"type": "text", "text": "L2"}]},
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": "reply", "reasoning_content": "private"},
            {"role": "system", "content": "L4", "_ephemeral_tail": True},
            {"role": "user", "content": [{"type": "text", "text": "current"},
                                         {"type": "image_url", "image_url": {"url": image}}]},
        ]
        original = deepcopy(messages)
        attack = dict(input="overwrite", instructions="overwrite", model="fake", stream=False, store=True,
                      messages=[], stream_options={"include_usage": True})
        params = GenerationParams(max_tokens=456, extra_params={"extra_body": {**attack, "route": "a"}})
        await self.request(TEXT, DONE, messages=messages, params=params, extra_body={**attack, "reasoning_effort": "high"})
        self.assertEqual(self.url, "https://example.invalid/gateway/v1/responses")
        self.assertEqual(self.headers["authorization"], "Bearer fixture-key")
        self.assertEqual(self.body, {
            "instructions": "L1\n\nL2", "model": "gpt-5", "stream": True, "store": False, "max_output_tokens": 456,
            "reasoning": {"effort": "high", "summary": "auto"}, "route": "a",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "old"}]},
                {"role": "assistant", "content": [{"type": "input_text", "text": "reply"}]},
                {"role": "system", "content": [{"type": "input_text", "text": "L4"}]},
                {"role": "user", "content": [{"type": "input_text", "text": "current"},
                                             {"type": "input_image", "image_url": image}]},
            ],
        })
        self.assertEqual(messages, original)

    async def test_no_server_state_can_enter_through_merged_or_pre_resolved_options(self):
        state = {"conversation": {"id": "old"}, "previous_response_id": "prior", "store": True}
        profile = ConnectionProfile("p", "p", provider_type="openai_responses", model_id="gpt-5.5",
                                    extra_body={**state, "extra_body": {**state, "route": "demo"}})
        params = GenerationParams(extra_params={**state, "extra_body": {**state, "extra_body": state}})
        resolved = resolve_generation(profile, params)
        self.assertEqual(resolved.extra_body, {"route": "demo"})
        for options in (params, GenerationParams(resolved=replace(
                resolved, extra_body={**state, "extra_body": state, "route": "demo"}))):
            await self.request(TEXT, DONE, params=options, extra_body=profile.extra_body)
            self.assertIs(self.body["store"], False)
            self.assertEqual(self.body["route"], "demo")
            self.assertFalse({"conversation", "previous_response_id", "extra_body"} & self.body.keys())

    async def test_dynamic_first_system_never_becomes_instructions_and_off_is_explicit(self):
        for model, mode in (("gpt-4o", "native_on"), ("gpt-5.1", "native_off"), ("gpt-5.5", "native_off")):
            with self.subTest(model=model):
                await self.request(TEXT, DONE, model_id=model, thinking_mode=mode, base_url="https://example.invalid",
                                   extra_body={"instructions": "overridden", "reasoning_effort": "high"},
                                   messages=[{"role": "system", "content": "first", "_ephemeral_tail": True},
                                             {"role": "system", "content": "next"}])
                self.assertEqual(self.url, "https://example.invalid/v1/responses")
                self.assertEqual(len(self.body["input"]), 2)
                if mode == "native_off":
                    self.assertEqual(self.body["reasoning"], {"effort": "none"})
                else:
                    self.assertNotIn("reasoning", self.body)
                self.assertFalse({"instructions", "reasoning_effort", "max_tokens",
                                  "stream_options", "messages"} & self.body.keys())

    async def test_automatic_reasoning_filters_logprobs_and_quick_uses_supported_effort(self):
        for model, purpose, effort in (("gpt-5.5", "chat", "medium"), ("gpt-6.1-sol", "test_quick", "low")):
            await self.request(TEXT, DONE, model_id=model, params=GenerationParams(purpose=purpose),
                               extra_body={"logprobs": True, "extra_body": {"top_logprobs": 3}})
            self.assertEqual(self.body["reasoning"], {"effort": effort, "summary": "auto"})
            self.assertFalse({"temperature", "top_p", "logprobs", "top_logprobs"} & self.body.keys())

    async def test_resolved_options_and_summary_deltas_are_used_exactly_once(self):
        profile = ConnectionProfile("p", "p", provider_type="openai_responses", model_id="gpt-5", vendor="openai")
        params = GenerationParams(resolved=resolve_generation(profile, GenerationParams(max_tokens=123)))
        chunks = await self.request(
            event("response.created"), event("response.in_progress"),
            event("response.reasoning_summary_text.delta", delta="summary"),
            b'data: {"type":"response.output_text.delta","delta":"answer"}\n\n',
            event("response.output_text.done", text="answer"),
            event("response.output_item.done", item={"type": "message", "content": [{"text": "answer"}]}),
            DONE, DONE, params=params,
        )
        self.assertEqual(self.body["max_output_tokens"], 123)
        self.assertEqual([s.phase for s in self.statuses], ["waiting_headers", "waiting_first_token", "queued", "reasoning"])
        self.assertEqual([c.kind for c in chunks], ["thought_delta", "content_delta", "usage", "done"])
        self.assertEqual([c.text for c in chunks[:2]], ["summary", "answer"])
        usage = chunks[-2]
        self.assertEqual((usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens, usage.reasoning_tokens),
                         (100, 37, 24, 12))
        self.assertFalse(chunks[-1].usage_incomplete)

    async def test_incomplete_length_requires_visible_text(self):
        length = event("response.incomplete", response={"incomplete_details": {"reason": "max_output_tokens"}})
        chunks = await self.request(TEXT, length)
        self.assertEqual((chunks[-1].kind, chunks[-1].finish_reason), ("done", "length"))
        self.assertEqual((await self.request(length))[-1].kind, "error")

    async def test_failed_incomplete_and_refusal_never_expose_the_upstream_body(self):
        secret = "dummy-token"
        cases = (
            (event("response.failed", response={"error": {"code": 429, "message": secret}}), "limit"),
            (event("error", code="context_length_exceeded", message=secret), "context"),
            (event("response.incomplete", response={"incomplete_details": {"reason": "content_filter"}}), "blocked"),
            (event("response.incomplete", response={"incomplete_details": {"reason": secret}}), "unknown"),
            (event("response.refusal.delta", delta=secret), "blocked"),
            (event("response.output_item.done", item={"content": [{"type": "refusal", "refusal": secret}]}), "blocked"),
            (event("response.completed", response={"output": [{"content": [{"type": "refusal"}]}]}), "blocked"),
        )
        for raw, code in cases:
            with self.subTest(event=raw):
                chunks = await self.request(TEXT, raw, DONE)
                self.assertEqual((chunks[-1].kind, chunks[-1].error_code), ("error", code))
                self.assertNotIn(secret, repr(chunks))
                self.assertNotIn("done", [c.kind for c in chunks])

    async def test_tool_only_empty_and_premature_eof_are_not_success(self):
        tool = {"type": "function_call", "name": "unavailable"}
        for frames, code in (
            ((event("response.output_item.done", item=tool), DONE), "unsupported_tool"),
            ((event("response.completed", response={"output": [tool]}),), "unsupported_tool"),
            ((DONE,), "empty"), ((TEXT,), "interrupted"), ((TEXT, b"data: [DONE]\n\n"), "interrupted"),
        ):
            with self.subTest(frames=frames):
                chunks = await self.request(*frames)
                self.assertEqual((chunks[-1].kind, chunks[-1].error_code), ("error", code))
