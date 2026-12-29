"""Offline endpoint and generation contract tests. No clients, credentials or model calls."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
import json
import unittest

from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.capabilities import resolve_capabilities
from backend.llm.contracts import ModelCapabilities
from backend.llm.endpoints import models_endpoint_candidates, resolve_endpoint
from backend.llm.generation import resolve_generation
from backend.llm.vendors import (
    SUPPORTED_DIALECTS, VENDOR_SPECS, get_vendor_spec, list_vendor_templates, resolve_dialect_id, resolve_vendor_id,
)


def profile(vendor, mid, mode="native_on", body=None, **kwargs):
    spec = VENDOR_SPECS[vendor]
    return ConnectionProfile(
        id="channel", name="test", vendor=vendor, model_id=mid, base_url=spec.default_base_url,
        provider_type=kwargs.pop("provider_type", spec.protocol), thinking_mode=mode, extra_body=body or {}, **kwargs,
    )


def generate(vendor, mid, mode="native_on", body=None, *, purpose="chat", length=2048, extra=None, **kwargs):
    params = GenerationParams(max_tokens=length, presence_penalty=.5, frequency_penalty=.3,
                              stop=["end"], purpose=purpose, extra_params=extra or {})
    return resolve_generation(profile(vendor, mid, mode, body, **kwargs), params)


class VendorTests(unittest.TestCase):
    def test_legacy_and_new_templates(self):
        templates = list_vendor_templates()
        groups = {"domestic": {"deepseek", "qwen", "doubao", "kimi", "zhipu", "minimax"},
                  "global": {"openai", "anthropic", "gemini", "xai"},
                  "aggregate_local": {"ollama", "lmstudio", "vllm", "openrouter", "siliconflow"},
                  "custom": {"custom"}}
        for group, vendors in groups.items():
            self.assertEqual({row["template"] for row in templates if row["group"] == group}, vendors)
        for row in templates:
            self.assertTrue({"template", "vendor", "name", "protocol", "base_url", "requires_key",
                             "default_models", "group", "dialect", "dialects", "key_console_url",
                             "description"} <= row.keys())
            self.assertEqual(row["template"], row["vendor"])
            self.assertEqual(row["requires_key"], row["vendor"] not in {"ollama", "lmstudio", "vllm"})
            self.assertEqual(resolve_dialect_id(row), row["dialect"])
            if row["base_url"]:
                self.assertEqual(resolve_vendor_id({"base_url": row["base_url"]}), row["vendor"])
        self.assertEqual(len(json.loads(json.dumps(templates))), 16)
        self.assertIs(get_vendor_spec("deepseek-official"), VENDOR_SPECS["deepseek"])
        self.assertIsNone(get_vendor_spec("other"))

    def test_template_copies_are_independent(self):
        with self.assertRaises(FrozenInstanceError):
            VENDOR_SPECS["custom"].dialect = "changed"
        rows = {r["template"]: r for r in list_vendor_templates()}
        rows["custom"]["dialects"][0]["id"] = "changed"
        rows["deepseek"]["default_models"][0]["enabled"] = False
        self.assertEqual(SUPPORTED_DIALECTS[0]["id"], "standard")
        self.assertTrue(VENDOR_SPECS["deepseek"].default_models[0]["enabled"])

    def test_custom_dialects_are_explicit_and_aggregators_stay_isolated(self):
        expected = {"standard", "deepseek", "openai", "qwen", "doubao", "kimi", "zhipu", "minimax", "xai",
                    "openrouter", "siliconflow", "vllm"}
        self.assertEqual({d["id"] for d in SUPPORTED_DIALECTS}, expected)
        for dialect in expected:
            self.assertEqual(resolve_dialect_id({"template": "custom", "vendor_dialect": dialect}), dialect)
        self.assertEqual(resolve_dialect_id({"template": "custom", "dialect": "unrecognized"}), "standard")
        for vendor in ("openrouter", "siliconflow"):
            self.assertEqual(resolve_dialect_id({"vendor": vendor, "model_id": "deepseek/deepseek-flash",
                                                 "vendor_dialect": "deepseek"}), vendor)
        self.assertEqual(resolve_vendor_id({"base_url": "https://api.deepseek.com.example.invalid"}), "custom")
        self.assertEqual(resolve_vendor_id({"base_url": "https://api.deepseek.com:443/v1"}), "deepseek")

    def test_each_custom_dialect_matches_its_vendor(self):
        models = dict(deepseek="deepseek-flash", openai="gpt-5", qwen="qwen-plus", doubao="doubao-2",
                      kimi="kimi-k3", zhipu="glm-4.5", minimax="MiniMax-M4", xai="grok-4",
                      openrouter="deepseek/deepseek-flash", siliconflow="Qwen/Qwen3", vllm="local")
        options = {"reasoning_effort": "high", "thinking_budget": 512}
        for dialect, mid in models.items():
            with self.subTest(dialect=dialect):
                direct = generate(dialect, mid, body=options)
                custom = generate("custom", mid, body=options, vendor_dialect=dialect)
                self.assertEqual(replace(direct, vendor="custom"), custom)
        plain = generate("custom", "deepseek-flash", body=options, vendor_dialect="standard")
        self.assertEqual(plain.vendor_body, {})


class EndpointTests(unittest.TestCase):
    def test_versioned_paths_have_no_extra_v1_or_fallback(self):
        for path in ("/v1", "/v1beta", "/v2", "/v3", "/v4", "/api/v3", "/api/paas/v4",
                     "/api/coding/paas/v4", "/compatible-mode/v1", "/api/v1"):
            root = "https://example.invalid" + path
            with self.subTest(path=path):
                self.assertEqual(resolve_endpoint("openai_compat", root + "/", "chat"), root + "/chat/completions")
                self.assertEqual(resolve_endpoint("openai_responses", root, "responses"), root + "/responses")
                self.assertEqual(models_endpoint_candidates("openai_compat", root), [root + "/models"])

    def test_domestic_template_paths(self):
        for vendor, url in (("doubao", "https://ark.cn-beijing.volces.com/api/v3"),
                            ("zhipu", "https://open.bigmodel.cn/api/paas/v4"),
                            ("qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1")):
            spec = VENDOR_SPECS[vendor]
            self.assertEqual(resolve_endpoint(spec.protocol, spec.default_base_url, "chat", vendor=vendor),
                             url + "/chat/completions")

    def test_unversioned_openai_root_and_responses(self):
        root = "https://api.deepseek.com"
        self.assertEqual(models_endpoint_candidates("openai_compat", root), [root + "/models", root + "/v1/models"])
        self.assertEqual(resolve_endpoint("openai_compat", root, "chat"), root + "/v1/chat/completions")
        self.assertEqual(resolve_endpoint("openai_compat", root, "responses"), root + "/v1/responses")
        self.assertEqual(resolve_endpoint("openai_responses", "https://api.openai.com/v1", "chat"),
                         "https://api.openai.com/v1/responses")

    def test_full_urls_are_idempotent_with_sibling_models(self):
        for protocol, operation, resource in (
            ("openai_compat", "chat", "chat/completions"), ("openai_responses", "responses", "responses"),
            ("anthropic", "chat", "messages"), ("gemini", "chat", "models/gemini-3:streamGenerateContent?alt=sse"),
        ):
            root = "https://gateway.invalid/a/v1/"
            full = root + resource
            with self.subTest(protocol=protocol):
                self.assertEqual(resolve_endpoint(protocol, full, operation), full)
                self.assertEqual(models_endpoint_candidates(protocol, full), [root + "models"])
                self.assertEqual(models_endpoint_candidates(protocol, root + "models"), [root + "models"])

    def test_anthropic_and_gemini_native(self):
        root = "https://api.anthropic.com"
        for url in (root, root + "/v1/"):
            self.assertEqual(resolve_endpoint("anthropic", url, "chat"), root + "/v1/messages")
            self.assertEqual(models_endpoint_candidates("anthropic", url), [root + "/v1/models"])
        root = "https://generativelanguage.googleapis.com/v1beta"
        full = resolve_endpoint("gemini", root, "chat", model_id="models/gemini-2.5-flash")
        self.assertEqual(full, root + "/models/gemini-2.5-flash:streamGenerateContent?alt=sse")
        self.assertEqual(models_endpoint_candidates("gemini", root), [root + "/models"])
        self.assertNotIn("?key=", resolve_endpoint("gemini", root, "chat", model_id="models/x?key=y"))

    def test_path_changes_preserve_query_and_reject_invalid_origins(self):
        self.assertEqual(resolve_endpoint("openai_compat", "https://example.invalid/v1?tenant=demo", "chat"),
                         "https://example.invalid/v1/chat/completions?tenant=demo")
        placeholder = "dummy-token"
        for invalid in ("", "file:///tmp/no", f"https://user:{placeholder}@invalid.example", "https://example.invalid?key=x"):
            with self.assertRaises(ValueError):
                resolve_endpoint("openai_compat", invalid, "chat")

    def test_full_unversioned_resources_remain_idempotent(self):
        root = "https://gateway.invalid/proxy/"
        for protocol, path in (("anthropic", "messages"), ("openai_compat", "chat/completions"),
                               ("openai_responses", "responses")):
            self.assertEqual(resolve_endpoint(protocol, root + path, "chat"), root + path)
            self.assertEqual(resolve_endpoint(protocol, root + path, "models"), root + "models")
        url = root + "alternate:streamGenerateContent?tenant=a&alt=sse"
        self.assertEqual(resolve_endpoint("gemini", url, "chat"), url)
        self.assertEqual(resolve_endpoint("gemini", url, "models"), root + "models?tenant=a")

    def test_full_url_uses_selected_protocol_and_model_and_keeps_gateway_query(self):
        root = "https://gateway.invalid/proxy/v1/"
        for source, protocol, target in (("responses", "openai_compat", "chat/completions"),
                                         ("chat/completions", "openai_responses", "responses")):
            self.assertEqual(resolve_endpoint(protocol, root + source + "/?tenant=a", "chat"),
                             root + target + "?tenant=a")
        for query in ("tenant=a", "tenant=a&alt=json", "alt=sse&tenant=a&alt=sse"):
            url = root + "models/modelA:streamGenerateContent?" + query
            self.assertEqual(resolve_endpoint("gemini", url, "chat", model_id="models/modelB"),
                             root + "models/modelB:streamGenerateContent?tenant=a&alt=sse")
            self.assertEqual(resolve_endpoint("gemini", url, "models"), root + "models?tenant=a")


class PurposeAndMergeTests(unittest.TestCase):
    def test_quick_and_configured_are_distinct(self):
        p = profile("deepseek", "deepseek-flash", body={"reasoning_effort": "max", "route": "a"},
                    extra_headers={"X-Session": "sticky"})
        params = GenerationParams(purpose="test_configured", max_tokens=500, extra_params={"route": "b"})
        quick = resolve_generation(p, params, purpose="test_quick")
        self.assertEqual((quick.max_output_tokens, quick.soft_content_char_limit), (200, 120))
        self.assertEqual(quick.extra_headers, {"X-Session": "sticky"})
        self.assertEqual(quick.vendor_body, {"thinking": {"type": "disabled"}})
        self.assertFalse(quick.deep_thinking)
        configured = resolve_generation(p, params)
        self.assertEqual(configured.max_output_tokens, 300)
        self.assertEqual(configured.vendor_body["reasoning_effort"], "max")
        self.assertTrue(configured.deep_thinking)
        self.assertEqual(configured.extra_body["route"], "b")
        for purpose in ("chat", "vision", "sleep", "summary", "test_configured", "test_quick"):
            result = resolve_generation(p, replace(params, max_tokens=99), purpose=purpose)
            self.assertEqual((result.purpose, result.max_output_tokens), (purpose, 99))

    def test_quick_never_disables_required_thinking(self):
        for vendor, mid, effort in (("deepseek", "deepseek-reasoner", "low"), ("openai", "gpt-5", "minimal"),
                                    ("openai", "o3-mini", "low"), ("zhipu", "glm-5", "low"),
                                    ("kimi", "kimi-k2.7", None), ("xai", "grok-4", "low")):
            with self.subTest(vendor=vendor, mid=mid):
                r = generate(vendor, mid, body={"thinking": {"type": "disabled"}, "reasoning_effort": "high"},
                             purpose="test_quick")
                self.assertTrue(r.thinking_enabled)
                self.assertNotIn("disabled", str(r.vendor_body))
                self.assertEqual(r.reasoning_effort, effort)
                self.assertEqual(r.reserved_output_tokens, 200)

    def test_one_length_field_after_overrides_and_limits(self):
        for alias in ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens"):
            with self.subTest(alias=alias):
                r = generate("openai", "gpt-5", body={"max_completion_tokens": 700},
                             extra={"extra_body": {alias: 888}})
                self.assertEqual((r.output_length_field, r.max_output_tokens), ("max_completion_tokens", 888))
                self.assertEqual(r.reserved_output_tokens, 888)
                keys = r.extra_body.keys() | r.vendor_body.keys()
                self.assertFalse({alias, "max_tokens", "max_completion_tokens"} & keys)
        r = generate("openai", "gpt-4o", body={"max_tokens": 300, "max_completion_tokens": 500},
                     output_token_limit=240)
        self.assertEqual((r.output_length_field, r.max_output_tokens, r.reserved_output_tokens),
                         ("max_tokens", 240, 240))

    def test_protected_fields_survive_all_protocols_without_mutation(self):
        reserved = {"messages", "input", "instructions", "contents", "system", "systemInstruction",
                    "model", "stream", "store"}
        attack = dict.fromkeys(reserved, "replace")
        for vendor, mid, protocol in (("deepseek", "deepseek-flash", "openai_compat"),
                                      ("openai", "gpt-5", "openai_responses"),
                                      ("anthropic", "claude-sonnet-4-5", "anthropic"),
                                      ("gemini", "gemini-3-flash", "gemini")):
            p = profile(vendor, mid, provider_type=protocol, body={**attack, "extra_body": {**attack, "route": 1}})
            params = GenerationParams(extra_params={
                **attack, "extra_body": {**attack, "route": 2, "extra_body": attack},
            })
            messages = [{"role": "user", "content": "original"}]
            before = deepcopy((p, params, messages))
            r = resolve_generation(p, params, messages=messages)
            self.assertFalse((reserved | {"extra_body"}) & (r.extra_body.keys() | r.vendor_body.keys()))
            self.assertEqual(r.extra_body, {"route": 2})
            self.assertEqual((p, params, messages), before)

    def test_explicit_capabilities_filter_sampling_and_limit_output(self):
        caps = ModelCapabilities(ignored_parameters=("top_p", "stop"), forced_parameters={"temperature": .25},
                                 output_token_limit=320, output_length_field="max_completion_tokens")
        r = generate("custom", "opaque", capabilities=caps, extra={"temperature": .9, "top_p": .6})
        self.assertEqual((r.temperature, r.top_p, r.stop), (.25, None, ()))
        self.assertEqual((r.output_length_field, r.reserved_output_tokens), ("max_completion_tokens", 320))


class ChatDialectTests(unittest.TestCase):
    def test_remote_effort_metadata_does_not_change_the_wire_dialect(self):
        for vendor, mid, expected in (
            ("openrouter", "deepseek/deepseek-flash", {"reasoning": {"effort": "high"}}),
            ("siliconflow", "qwen3", {"enable_thinking": True, "thinking_budget": 800}),
            ("qwen", "qwen-plus", {"enable_thinking": True, "thinking_budget": 800}),
            ("deepseek", "deepseek-flash", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ):
            with self.subTest(vendor=vendor):
                caps = resolve_capabilities({"vendor": vendor}, {"id": mid, "remote_capabilities": {
                    "thinking_control": "reasoning_effort", "supported_efforts": ["low", "high"],
                }})
                r = generate(vendor, mid, capabilities=caps, body={"reasoning_effort": "high", "thinking_budget": 800})
                self.assertEqual(r.vendor_body, expected)

    def test_explicit_dialect_on_unidentified_connection(self):
        p = ConnectionProfile("test", "test", model_id="qwen-plus", vendor_dialect="qwen", thinking_mode="native_on")
        r = resolve_generation(p, GenerationParams())
        self.assertEqual((r.vendor_dialect, r.vendor_body), ("qwen", {"enable_thinking": True}))

    def test_deepseek_auto_effort_off_and_invalid(self):
        body = {"reasoning_effort": "high", "temperature": .4, "presence_penalty": .2, "frequency_penalty": .7}
        r = generate("deepseek", "deepseek-flash", "auto", body)
        self.assertEqual(r.vendor_body, {"thinking": {"type": "enabled"}, "reasoning_effort": "high"})
        self.assertEqual((r.temperature, r.presence_penalty, r.frequency_penalty), (None, None, None))
        self.assertEqual(r.extra_body, {})
        off = generate("deepseek", "deepseek-flash", "native_off", body)
        self.assertEqual(off.vendor_body, {"thinking": {"type": "disabled"}})
        self.assertEqual(off.temperature, .4)
        self.assertNotIn("reasoning_effort", generate("deepseek", "deepseek-v4-pro",
                                                      body={"reasoning_effort": "medium"}).vendor_body)

    def test_openai_chat_filters_reasoning_and_non_reasoning(self):
        body = {"thinking": {"type": "enabled"}, "reasoning_effort": "high", "max_tokens": 600}
        for mid in ("gpt-5", "gpt-6", "o3-mini"):
            r = generate("openai", mid, body=body)
            self.assertEqual(r.vendor_body, {"reasoning_effort": "high"})
            self.assertEqual(r.output_length_field, "max_completion_tokens")
            self.assertEqual((r.temperature, r.top_p, r.presence_penalty, r.frequency_penalty, r.stop),
                             (None, None, None, None, ()))
        r = generate("openai", "gpt-4.1-mini", body=body)
        self.assertEqual(r.output_length_field, "max_completion_tokens")
        self.assertEqual((r.extra_body, r.vendor_body), ({}, {}))
        self.assertEqual(r.temperature, .85)

    def test_openai_default_reasoning_is_independent_of_support_for_none(self):
        body = {"logprobs": True, "extra_body": {"top_logprobs": 2}}
        for mid, mode, purpose, effort in (
                ("gpt-5.5", "auto", "chat", "medium"), ("gpt-5.6", "auto", "chat", "medium"),
                ("gpt-5.5-pro", "auto", "chat", "high"), ("gpt-5-pro", "auto", "test_quick", "high"),
                ("gpt-5.4", "native_on", "chat", "medium"), ("gpt-6.1-sol", "native_off", "chat", "low"),
                ("gpt-6.1-sol", "auto", "test_quick", "low")):
            with self.subTest(mid=mid, mode=mode, purpose=purpose):
                r = generate("openai", mid, mode, body, purpose=purpose)
                self.assertTrue(r.thinking_enabled)
                self.assertEqual(r.vendor_body, {"reasoning_effort": effort})
                self.assertEqual((r.temperature, r.top_p, r.presence_penalty, r.frequency_penalty, r.stop),
                                 (None, None, None, None, ()))
                self.assertEqual(r.extra_body, {})
        for mid, mode in (("gpt-5.4", "auto"), ("gpt-5.5", "native_off")):
            r = generate("openai", mid, mode, body)
            self.assertEqual(r.temperature, .85)
            self.assertEqual(r.extra_body, {"logprobs": True, "top_logprobs": 2})
        self.assertEqual(generate("openai", "gpt-5.5", "auto", {"reasoning_effort": "none"}).vendor_body,
                         {"reasoning_effort": "none"})

    def test_openai_auto_falls_back_to_an_advertised_reasoning_effort(self):
        body = {"temperature": .4, "top_p": .6, "logprobs": True, "extra_body": {"top_logprobs": 2}}
        for protocol in ("openai_compat", "openai_responses"):
            for efforts, expected in ((["none", "low", "high"], "low"), (["none", "minimal", "high"], "high"),
                                      (["none", "xhigh", "minimal"], "xhigh")):
                with self.subTest(protocol=protocol, efforts=efforts):
                    caps = resolve_capabilities({"vendor": "openai", "protocol": protocol}, {
                        "id": "gpt-5.5", "remote_capabilities": {"supported_efforts": efforts},
                    })
                    r = generate("openai", "gpt-5.5", "auto", body, provider_type=protocol, capabilities=caps)
                    self.assertTrue(r.thinking_enabled)
                    self.assertEqual(r.reasoning_effort, expected)
                    self.assertEqual((r.temperature, r.top_p, r.extra_body), (None, None, {}))
                    off = generate("openai", "gpt-5.5", "auto", {**body, "reasoning_effort": "none"},
                                   provider_type=protocol, capabilities=caps)
                    self.assertFalse(off.thinking_enabled)
                    self.assertEqual((off.temperature, off.top_p), (.4, .6))

    def test_responses_keeps_reasoning_nested(self):
        body = {"stream_options": {"include_usage": True}, "reasoning_effort": "high",
                "messages": [], "store": True, "max_completion_tokens": 540}
        r = generate("openai", "gpt-5", provider_type="openai_responses", body=body)
        self.assertEqual(r.output_length_field, "max_output_tokens")
        self.assertEqual(r.reserved_output_tokens, 540)
        self.assertEqual(r.extra_body, {})
        self.assertEqual(r.vendor_body, {"reasoning": {"effort": "high", "summary": "auto"}})
        self.assertEqual(r.stop, ())
        plain = generate("openai", "gpt-4o", provider_type="openai_responses", body=body)
        self.assertEqual((plain.extra_body, plain.vendor_body), ({}, {}))

    def test_qwen_and_custom_gateway(self):
        body = {"thinking_budget": 800, "reasoning_effort": "high", "thinking": {"type": "disabled"}}
        for vendor in ("qwen", "custom"):
            r = generate(vendor, "qwen3-plus", body=body, vendor_dialect="qwen")
            self.assertEqual(r.vendor_body, {"enable_thinking": True, "thinking_budget": 800})
            self.assertEqual(r.extra_body, {})
        off = generate("qwen", "qwen-plus", "native_off", body)
        self.assertEqual(off.vendor_body, {"enable_thinking": False})

    def test_qwen_budget_precedes_effort_and_only_separate_limits_are_additive(self):
        for mid, expected in (("qwen3-plus", 1312), ("qwen3-vl", 1312), ("qwen4-max", 512),
                              ("qwen4-35b-a3b", 1312)):
            for mode in ("native_on", "auto"):
                with self.subTest(mid=mid, mode=mode):
                    r = generate("qwen", mid, mode, {"reasoning_effort": "high"}, length=512,
                                 extra={"extra_body": {"thinking_budget": 800}})
                    self.assertEqual(r.vendor_body, {"enable_thinking": True, "thinking_budget": 800})
                    self.assertEqual((r.extra_body, r.reserved_output_tokens), ({}, expected))
        r = generate("qwen", "qwen4-max", "auto", {"reasoning_effort": "high"})
        self.assertEqual(r.vendor_body, {"enable_thinking": True, "reasoning_effort": "high"})
        off = generate("qwen", "qwen3", "native_off", {"thinking_budget": 800})
        self.assertEqual(off.reserved_output_tokens, off.max_output_tokens)

    def test_doubao_and_unknown_endpoint(self):
        self.assertEqual(generate("doubao", "doubao-seed-1.6").vendor_body, {"thinking": {"type": "enabled"}})
        self.assertEqual(generate("doubao", "doubao-2", "native_off").vendor_body, {"thinking": {"type": "disabled"}})
        self.assertEqual(generate("doubao", "ep-doubao-2").vendor_body, {})
        self.assertEqual(generate("doubao", "doubao-2", "auto").vendor_body, {})
        auto = {"thinking": {"type": "auto"}}
        self.assertEqual(generate("doubao", "doubao-2", "auto", auto).vendor_body, auto)
        no_auto = ModelCapabilities(thinking_control="thinking_toggle", supported_modes=("native_on", "native_off"))
        self.assertEqual(generate("doubao", "doubao-2", "auto", auto, capabilities=no_auto).vendor_body, {})

    def test_kimi_fixed_sampling_and_k3_effort(self):
        k3 = generate("kimi", "kimi-k3", body={"reasoning_effort": "high"})
        self.assertEqual(k3.vendor_body, {"reasoning_effort": "high"})
        for mid in ("kimi-k2.6", "kimi-k2.7-code", "kimi-k3", "kimi-k3.1-pro"):
            for mode, purpose in (("auto", "chat"), ("native_on", "chat"), ("native_off", "chat"),
                                  ("native_on", "test_quick")):
                with self.subTest(mid=mid, mode=mode, purpose=purpose):
                    r = generate("kimi", mid, mode, body={"n": 3, "reasoning_effort": "medium"}, purpose=purpose,
                                 extra={"temperature": .9, "top_p": .8, "presence_penalty": .4, "extra_body": {"n": 2}})
                    self.assertEqual((r.temperature, r.top_p, r.presence_penalty, r.frequency_penalty), (None,) * 4)
                    self.assertNotIn("n", {**r.extra_body, **r.vendor_body})
                    if mid.startswith("kimi-k3"):
                        self.assertTrue(r.thinking_enabled)
                        self.assertIn(r.vendor_body["reasoning_effort"], ("low", "high", "max"))
                    elif mid.startswith("kimi-k2.7") or (mode == "native_on" and purpose == "chat"):
                        self.assertEqual(r.vendor_body, {"thinking": {"type": "enabled"}})
                    elif mode == "native_off" or purpose == "test_quick":
                        self.assertEqual(r.vendor_body, {"thinking": {"type": "disabled"}})

    def test_remote_ignore_lists_can_only_extend_fixed_sampling_restrictions(self):
        fixed = {"temperature", "top_p", "presence_penalty", "frequency_penalty", "n"}
        for mid in ("kimi-k3", "kimi-k2.6", "kimi-k2.7-code"):
            for ignored in ([], ["top_p", "stop"]):
                with self.subTest(model=mid, ignored=ignored):
                    caps = resolve_capabilities({"vendor": "kimi"}, {
                        "id": mid, "remote_capabilities": {"ignored_parameters": ignored},
                    })
                    self.assertCountEqual(caps.ignored_parameters, fixed.union(ignored))
                    r = generate("kimi", mid, "native_off", capabilities=caps, extra={"extra_body": {"n": 3}})
                    self.assertEqual((r.temperature, r.top_p, r.presence_penalty, r.frequency_penalty), (None,) * 4)
                    self.assertNotIn("n", r.extra_body)
                    self.assertEqual(r.stop, () if "stop" in ignored else ("end",))

    def test_glm_toggle_and_required(self):
        r = generate("zhipu", "glm-4.5", body={"clear_thinking": False})
        self.assertEqual(r.vendor_body, {"thinking": {"type": "enabled", "clear_thinking": False}})
        required = generate("zhipu", "glm-5", "native_off", {"reasoning_effort": "high"})
        self.assertEqual(required.vendor_body, {"reasoning_effort": "low"})

    def test_minimax_and_grok(self):
        r = generate("minimax", "MiniMax-M4", body={"max_tokens": 700, "reasoning_effort": "high"})
        self.assertEqual((r.output_length_field, r.max_output_tokens), ("max_completion_tokens", 700))
        self.assertEqual(r.vendor_body, {"reasoning_effort": "high"})
        grok = generate("xai", "grok-4-fast-reasoning", body={"reasoning_effort": "low"})
        self.assertEqual(grok.vendor_body, {"reasoning_effort": "low"})
        self.assertEqual((grok.presence_penalty, grok.frequency_penalty, grok.stop), (None, None, ()))
        self.assertEqual(generate("xai", "grok-4-fast-non-reasoning").stop, ("end",))

    def test_openrouter_reasoning_shapes_are_exclusive(self):
        for mode, effort, expected in (("native_on", "high", {"effort": "high"}),
                                       ("native_on", None, {"enabled": True}),
                                       ("native_off", "high", {"enabled": False})):
            r = generate("openrouter", "deepseek/deepseek-flash", mode, {"reasoning_effort": effort})
            self.assertEqual(r.vendor_body, {"reasoning": expected})
            self.assertEqual(r.extra_body, {})

    def test_siliconflow_budget_is_additive_and_bounded(self):
        for requested, expected in ((1, 128), (4096, 4096), (50000, 32768), (None, 1024)):
            r = generate("siliconflow", "deepseek/deepseek-flash", body={"thinking_budget": requested},
                         extra={"max_tokens": 555})
            self.assertEqual(r.vendor_body, {"enable_thinking": True, "thinking_budget": expected})
            self.assertEqual(r.reserved_output_tokens, 555 + expected)
        off = generate("siliconflow", "model", "native_off", {"thinking_budget": 4096})
        self.assertEqual(off.reserved_output_tokens, off.max_output_tokens)
        self.assertEqual(off.vendor_body, {"enable_thinking": False})

    def test_vllm_kwargs_are_opt_in(self):
        for vendor in ("ollama", "lmstudio", "openai", "custom"):
            r = generate(vendor, "qwen3", body={"chat_template_kwargs": {"enable_thinking": True}})
            self.assertNotIn("chat_template_kwargs", {**r.extra_body, **r.vendor_body})
        r = generate("vllm", "local", "native_off", {"chat_template_kwargs": {"other": 1, "enable_thinking": True}})
        self.assertEqual(r.vendor_body, {"chat_template_kwargs": {"other": 1, "enable_thinking": False}})
        self.assertEqual(generate("vllm", "local", "auto").vendor_body, {})


class NativeDialectTests(unittest.TestCase):
    def test_anthropic_temperature_excludes_top_p_for_all_modes(self):
        for mode, purpose, temperature in (("auto", "chat", .6), ("native_off", "chat", .6),
                                            ("native_on", "test_quick", .6), ("native_on", "chat", 1.0)):
            r = generate("anthropic", "claude-sonnet-4-5", mode, {"temperature": .6}, purpose=purpose,
                         extra={"extra_body": {"top_p": .7}})
            self.assertEqual((r.temperature, r.top_p), (temperature, None))
            self.assertNotIn("top_p", r.extra_body)

    def test_claude_budget_is_strict_and_never_inflates_output(self):
        for length, budget, valid in ((256, 1024, False), (1024, 1024, False), (1025, 1024, True),
                                      (5000, 5000, False), (5000, 512, False), (5000, 4096, True)):
            with self.subTest(length=length, budget=budget):
                r = generate("anthropic", "claude-sonnet-4-5", length=length,
                             body={"thinking": {"type": "enabled", "budget_tokens": budget}, "top_p": .7})
                self.assertEqual(r.max_output_tokens, length)
                self.assertEqual(r.reserved_output_tokens, length)
                self.assertEqual(r.thinking_enabled, valid)
                if valid:
                    self.assertEqual(r.vendor_body, {"thinking": {"type": "enabled", "budget_tokens": budget}})
                    self.assertEqual((r.temperature, r.top_p), (1.0, None))
                else:
                    self.assertTrue(r.warnings)
                    self.assertNotIn("budget_tokens", r.vendor_body["thinking"])
        auto = generate("anthropic", "claude-sonnet-4-5", "auto", {"thinking_budget": 1024},
                        extra={"max_tokens": 256})
        self.assertFalse(auto.thinking_enabled)
        self.assertEqual(auto.reserved_output_tokens, 256)

    def test_adaptive_claude_effort_does_not_leak_legacy_budget_or_beta(self):
        p = profile("anthropic", "claude-opus-4-6", body={"reasoning_effort": "high", "thinking_budget": 1024})
        r = resolve_generation(p, GenerationParams(), estimated_input_tokens=500000)
        self.assertEqual(r.vendor_body, {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}})
        self.assertEqual((r.temperature, r.top_p), (1.0, None))
        self.assertIsNone(r.thinking_budget)
        self.assertIsNone(r.long_context_beta)
        self.assertNotIn("anthropic-beta", r.extra_headers)

    def test_gateway_beta_is_case_insensitive_and_thresholded(self):
        p = profile("anthropic", "claude-sonnet-4-5", extra_headers={"Anthropic-Beta": "test-beta", "X-Route": "a"})
        caps = resolve_capabilities(vars(p), {"id": p.model_id, "long_context_mode": "gateway_beta"})
        p = replace(p, capabilities=caps)
        self.assertIsNone(resolve_generation(p, GenerationParams(), estimated_input_tokens=200000).long_context_beta)
        r = resolve_generation(p, GenerationParams(), estimated_input_tokens=200001)
        self.assertEqual(r.long_context_beta, "context-1m-2025-08-07")
        self.assertEqual(r.extra_headers, {"anthropic-beta": "test-beta,context-1m-2025-08-07", "X-Route": "a"})
        again = resolve_generation(replace(p, extra_headers=r.extra_headers), GenerationParams(),
                                   estimated_input_tokens=250000)
        self.assertEqual(again.extra_headers, r.extra_headers)
        self.assertEqual(p.extra_headers["Anthropic-Beta"], "test-beta")

    def test_gemini_25_has_only_budget_and_pro_cannot_disable(self):
        for mid, mode, expected in (("gemini-2.5-pro", "native_off", 128), ("gemini-2.5-flash", "native_off", 0),
                                    ("gemini-2.5-flash", "native_on", 800)):
            r = generate("gemini", mid, mode, {"thinking_budget": 800, "thinking_level": "high"})
            tc = r.vendor_body["generationConfig"]["thinkingConfig"]
            self.assertEqual(tc["thinkingBudget"], expected)
            self.assertNotIn("thinkingLevel", tc)
            self.assertEqual(r.include_thoughts, bool(expected))
            self.assertEqual(tc.get("includeThoughts", False), bool(expected))
        pro = generate("gemini", "gemini-2.5-pro", "auto", {"thinking_budget": 0})
        self.assertGreater(pro.thinking_budget, 0)

    def test_gemini_3_has_only_level_and_lowest_for_quick(self):
        for mid, lowest in (("gemini-3-flash", "minimal"), ("gemini-3.1-pro", "low")):
            for purpose, expected in (("chat", "high"), ("test_quick", lowest)):
                r = generate("gemini", mid, purpose=purpose, body={"generationConfig": {
                    "thinkingConfig": {"thinkingLevel": "HIGH", "thinkingBudget": 512},
                }})
                self.assertEqual(r.vendor_body["generationConfig"]["thinkingConfig"],
                                 {"thinkingLevel": expected, "includeThoughts": True})
                self.assertIsNone(r.thinking_budget)
                self.assertEqual(r.thinking_level, expected)

    def test_gemini_partial_config_preserves_sampling_and_exact_reservation(self):
        r = generate("gemini", "gemini-2.5-flash", "auto",
                     {"generationConfig": {"topK": 22, "maxOutputTokens": 512}},
                     length=256, extra={"generationConfig": {"topP": .4, "maxOutputTokens": None}})
        config = r.vendor_body["generationConfig"]
        self.assertEqual((config["temperature"], config["topP"], config["topK"]), (.85, .4, 22))
        self.assertEqual(config["maxOutputTokens"], 512)
        self.assertEqual(r.output_length_field, "maxOutputTokens")
        self.assertEqual(r.reserved_output_tokens, 512)
        self.assertNotIn("generationConfig", r.extra_body)

    def test_gemini_partial_thinking_config_keeps_the_configured_budget(self):
        r = generate("gemini", "gemini-2.5-flash", "auto",
                     {"generationConfig": {"thinkingConfig": {"thinkingBudget": 768}}},
                     extra={"generationConfig": {"thinkingConfig": {"includeThoughts": True}}})
        config = r.vendor_body["generationConfig"]["thinkingConfig"]
        self.assertEqual(config, {"thinkingBudget": 768, "includeThoughts": True})


if __name__ == "__main__":
    unittest.main()
