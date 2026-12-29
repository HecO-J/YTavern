"""Offline tests for model discovery, family matching and per-field provenance."""
from dataclasses import fields, replace
import json
import unittest

from backend.llm.base import ConnectionProfile, GenerationParams
from backend.llm.capabilities import calibration_key, extract_remote_capabilities, resolve_capabilities
from backend.llm.catalog import lookup_catalog_entry
from backend.llm.contracts import ModelCapabilities
from backend.llm.generation import resolve_generation
from backend.llm.vendors import VENDOR_SPECS
from backend.services.connection_resolver import add_provider_capabilities, resolve_connection_from_config


def capabilities(vendor, mid, **model):
    return resolve_capabilities({"vendor": vendor, "protocol": VENDOR_SPECS[vendor].protocol}, {"id": mid, **model})


class RemoteMetadataTests(unittest.TestCase):
    def test_deepseek_metadata_cannot_create_user_settings(self):
        raw = {"context_window": "1048576", "max_output_tokens": 65536, "input_modalities": ["text", "image"],
               "effort": {"supported_levels": ["low", 1, "high", "high"]},
               "reasoning_effort": "low", "vision_override": False, "api_key": "dummy-token"}
        self.assertEqual(extract_remote_capabilities("openai_compat", "deepseek", raw), {
            "context_window": 1048576, "output_token_limit": 65536, "supports_vision": True,
            "thinking_control": "thinking_toggle", "supported_efforts": ["low", "high"],
        })

    def test_openrouter_honors_provider_metadata(self):
        raw = {"context_length": 123456, "architecture": {"input_modalities": ["text"]},
               "top_provider": {"max_completion_tokens": "987"}, "supported_parameters": ["reasoning", "top_p"]}
        data = extract_remote_capabilities("openai_compat", "openrouter", raw)
        self.assertEqual(data["thinking_control"], "reasoning")
        self.assertEqual(data["context_window"], 123456)
        self.assertEqual(data["output_token_limit"], 987)
        self.assertFalse(data["supports_vision"])
        self.assertIn("temperature", data["ignored_parameters"])
        self.assertNotIn("top_p", data["ignored_parameters"])
        data = extract_remote_capabilities("openai_compat", "openrouter", {"supported_parameters": ["stop"]})
        caps = capabilities("openrouter", "deepseek/deepseek-flash", remote_capabilities=data)
        self.assertEqual(caps.thinking_control, "none")
        self.assertNotIn("native_on", caps.supported_modes)
        self.assertEqual(caps.supported_efforts, ())

    def test_native_limits_are_distinct(self):
        self.assertEqual(extract_remote_capabilities("anthropic", "anthropic", {
            "context_window": 200000, "max_tokens": 6000,
        }), {"context_window": 200000, "output_token_limit": 6000})
        self.assertEqual(extract_remote_capabilities("gemini", "gemini", {
            "inputTokenLimit": 1048576, "outputTokenLimit": 8192,
        }), {"input_token_limit": 1048576, "output_token_limit": 8192})

    def test_invalid_metadata_cannot_buy_context_or_inject_a_request(self):
        for value in (None, True, False, 0, -1, 12.5, "big", "-3", {}, ["5"], "1" * 5000):
            with self.subTest(value=type(value)):
                self.assertEqual(extract_remote_capabilities("openai_compat", "custom", {
                    "id": "vision", "context_window": value, "max_output_tokens": value,
                    "input_modalities": "image", "effort": True, "supports_vision": 1,
                    "forced_parameters": {"messages": [], "model": "other", "max_tokens": 90000},
                }), {})

    def test_untrusted_strings_do_not_become_capabilities(self):
        self.assertEqual(extract_remote_capabilities("openai_compat", "custom", {
            "effort": {"supported_levels": ["https://example.invalid", None]},
            "thinking_required": "false", "cache_mode": ["automatic"], "output_length_field": "messages",
            "input_modalities": ["bogus"],
        }), {})


class ResolutionTests(unittest.TestCase):
    def test_context_precedence_and_source_map(self):
        for user, remote, old, expected, source in (
            ("2048", 4096, 8192, 2048, "user"), (None, 4096, 8192, 4096, "remote"),
            (False, "bad", 8192, 8192, "remote"), (0, None, -1, 1048576, "catalog"),
        ):
            with self.subTest(expected=expected):
                caps = capabilities("deepseek", "deepseek-flash", context_window_override=user,
                                    remote_capabilities={"context_window": remote}, context_window=old)
                self.assertEqual((caps.context_window, caps.sources["context_window"]), (expected, source))
                self.assertEqual(set(caps.sources), {f.name for f in fields(ModelCapabilities)} - {"sources"})
        unknown = capabilities("custom", "mystery")
        self.assertIsNone(unknown.context_window)
        self.assertEqual(unknown.sources["context_window"], "fallback")

    def test_mixed_sources_and_explicit_false(self):
        caps = capabilities("deepseek", "deepseek-flash", context_window_override=12000, vision_override=False,
                            remote_capabilities={"supports_vision": True, "output_token_limit": 1000,
                                                 "supported_efforts": ["high"], "output_includes_reasoning": False})
        self.assertEqual(caps.sources["context_window"], "user")
        self.assertIs(caps.supports_vision, False)
        self.assertEqual(caps.sources["supports_vision"], "user")
        self.assertEqual(caps.supported_efforts, ("high",))
        self.assertEqual(caps.sources["output_token_limit"], "remote")
        self.assertIs(caps.output_includes_reasoning, False)
        self.assertEqual(caps.sources["cache_mode"], "catalog")
        self.assertEqual(caps.sources["input_token_limit"], "fallback")

    def test_vision_is_tristate_and_legacy_explicit_switch_survives(self):
        for value in (False, True):
            with self.subTest(value=value):
                legacy = capabilities("custom", "opaque", supports_vision=value)
                self.assertIs(legacy.supports_vision, value)
                self.assertEqual(legacy.sources["supports_vision"], "user")
                remote = capabilities("deepseek", "deepseek-flash", supports_vision=not value,
                                      remote_capabilities={"supports_vision": value})
                self.assertIs(remote.supports_vision, value)
                self.assertEqual(remote.sources["supports_vision"], "remote")
        for vendor in ("custom", "anthropic", "gemini", "openrouter", "ollama"):
            caps = capabilities(vendor, "opaque-vision-vl-gpt-5")
            self.assertIsNone(caps.supports_vision)
            self.assertEqual(caps.to_public_dict()["vision"], "unknown")
        self.assertTrue(capabilities("deepseek", "deepseek-flash", vision_override=None).supports_vision)

    def test_legacy_gemini_window_is_input_only(self):
        caps = capabilities("gemini", "gemini-2.5-flash", context_window=20000)
        self.assertIsNone(caps.context_window)
        self.assertEqual((caps.input_token_limit, caps.sources["input_token_limit"]), (20000, "remote"))
        caps = capabilities("gemini", "gemini-2.5-flash", context_window_override=18000,
                            remote_capabilities={"input_token_limit": 20000})
        self.assertIsNone(caps.context_window)
        self.assertEqual((caps.input_token_limit, caps.sources["input_token_limit"]), (18000, "user"))

    def test_protocol_specific_lengths_cannot_leak_between_apis(self):
        for protocol, vendor, model, expected in (
            ("openai_responses", "openai", "gpt-5", "max_output_tokens"),
            ("gemini", "gemini", "gemini-3-flash", "maxOutputTokens"),
            ("anthropic", "anthropic", "claude-opus-5", "max_tokens"),
        ):
            caps = resolve_capabilities({"protocol": protocol, "vendor": vendor}, {
                "id": model, "remote_capabilities": {"output_length_field": "max_completion_tokens"},
            })
            self.assertEqual(caps.output_length_field, expected)

    def test_per_field_controls_and_modes(self):
        remote = dict(thinking_control="thinking_toggle", thinking_required=True, supported_efforts=["low"],
                      output_length_field="max_completion_tokens", ignored_parameters=["top_p"],
                      forced_parameters={"temperature": 1}, cache_mode="automatic")
        caps = capabilities("doubao", "ep-123", remote_capabilities=remote, long_context_mode="gateway_beta",
                            capability_overrides={"cache_mode": "explicit"})
        self.assertEqual(caps.sources["thinking_control"], "remote")
        self.assertEqual(caps.sources["long_context_mode"], "user")
        self.assertEqual(caps.cache_mode, "explicit")
        self.assertEqual(caps.sources["cache_mode"], "user")
        self.assertTrue(caps.thinking_required)
        self.assertNotIn("native_off", caps.supported_modes)
        self.assertEqual(caps.ignored_parameters, ("top_p",))
        self.assertEqual(caps.forced_parameters, {"temperature": 1})
        self.assertEqual(caps.output_length_field, "max_completion_tokens")

    def test_changed_thinking_metadata_updates_dependent_choices(self):
        optional = capabilities("openai", "gpt-5", remote_capabilities={"thinking_required": False})
        self.assertIn("native_off", optional.supported_modes)
        self.assertEqual(optional.sources["supported_modes"], "remote")
        promoted = capabilities("openai", "gpt-4o", remote_capabilities={
            "thinking_control": "reasoning_effort", "supported_efforts": ["low"],
        })
        self.assertIn("native_on", promoted.supported_modes)
        disabled = capabilities("openai", "gpt-5", remote_capabilities={"thinking_control": "none"})
        self.assertFalse(disabled.thinking_required)
        self.assertEqual(disabled.supported_efforts, ())
        self.assertNotIn("native_on", disabled.supported_modes)

    def test_model_lookup_by_id_and_safe_output(self):
        provider = {"template": "custom", "vendor_dialect": "deepseek", "models": [
            {"id": "other"}, {"id": "deepseek-flash", "vision_override": False},
        ]}
        caps = resolve_capabilities(provider, model_id="deepseek-flash")
        self.assertEqual(caps.context_window, 1048576)
        self.assertIs(caps.supports_vision, False)
        self.assertEqual(json.loads(json.dumps(caps.to_public_dict()))["vision"], "unsupported")

    def test_kimi_native_thinking_exposes_toggle_and_filters_sampling(self):
        model = dict(id="kimi-k2.5", thinking_mode="native_on")
        provider = dict(id="bound", vendor="kimi", protocol="openai_compat", models=[model])
        add_provider_capabilities([provider])
        public = model["capabilities"]
        self.assertEqual(provider["vendor_dialect"], "kimi")
        self.assertEqual(public["thinking"], "optional")
        self.assertEqual(public["thinking_control"], "thinking_toggle")
        self.assertIn("native_on", public["supported_modes"])
        self.assertEqual(public["ignored_parameters"], [])
        _, profile = resolve_connection_from_config({"providers": [provider]}, provider["id"], model["id"])
        params = GenerationParams(temperature=0.8, top_p=0.9, frequency_penalty=0.2, presence_penalty=0.1)
        resolved = resolve_generation(profile, params)
        self.assertTrue(resolved.thinking_enabled)
        for key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
            self.assertIsNone(getattr(resolved, key), key)

    def test_calibration_key_is_unambiguous_and_connection_specific(self):
        profile = ConnectionProfile(id="a/b", name="channel", model_id="c", vendor="custom", vendor_dialect="standard")
        cases = (profile, replace(profile, provider_type="openai_responses"), replace(profile, vendor="openai"),
                 replace(profile, vendor_dialect="qwen"), replace(profile, id="a", model_id="b/c"),
                 replace(profile, model_id="c/d"), replace(profile, id="c"))
        self.assertEqual(len({calibration_key(p) for p in cases}), len(cases))
        self.assertEqual(calibration_key(profile), calibration_key(replace(profile, name="new display name")))


class CatalogTests(unittest.TestCase):
    def test_required_and_optional_reasoning_families_are_distinct(self):
        for model in ("gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-sol", "gpt-5.5-pro", "gpt-5.3-codex", "gpt-5-pro"):
            with self.subTest(model=model):
                caps = capabilities("openai", model)
                self.assertTrue(caps.thinking_required)
                self.assertNotIn("none", caps.supported_efforts)
                self.assertNotIn("native_off", caps.supported_modes)
        for model in ("gpt-5.4", "gpt-5.5", "gpt-5.6-sol", "gpt-6-sol", "gpt-6.1-terra"):
            caps = capabilities("openai", model)
            self.assertFalse(caps.thinking_required)
            self.assertIn("none", caps.supported_efforts)
        for model in ("kimi-k3", "Kimi-K3.1-pro"):
            caps = capabilities("kimi", model)
            self.assertTrue(caps.thinking_required)
            self.assertEqual(caps.supported_efforts, ("low", "high", "max"))

    def test_qwen_output_limit_scope(self):
        for model in ("qwen3", "Qwen3-VL-Plus", "qwen-plus", "qwen4-35b-a3b"):
            caps = capabilities("qwen", model)
            self.assertEqual(caps.thinking_control, "enable_thinking")
            self.assertFalse(caps.output_includes_reasoning)
        self.assertTrue(capabilities("qwen", "qwen4-max").output_includes_reasoning)

    def test_series_use_prefixes_and_case_insensitive_matching(self):
        for vendor, series, window, control in (
            ("deepseek", ("deepseek-flash", "deepseek-v4-pro", "DeepSeek-V4.1-Flash"), 1048576, "thinking_toggle"),
            ("openai", ("gpt-5-mini", "gpt-6-pro"), 1048576, "reasoning_effort"),
            ("openai", ("gpt-4.1-mini",), 1048576, "none"),
            ("openai", ("gpt-4o-mini",), 128000, "none"),
            ("openai", ("o1", "o3-mini", "o4-mini"), 200000, "reasoning_effort"),
            ("anthropic", ("claude-opus-5", "claude-sonnet-5", "claude-sonnet-4-6", "claude-opus-4-6"),
             1048576, "adaptive"),
            ("anthropic", ("claude-sonnet-4-5", "claude-sonnet-4", "claude-3-7-sonnet"), 200000, "thinking_budget"),
            ("qwen", ("qwen-plus", "qwen-flash", "qwen-long"), 1048576, "enable_thinking"),
            ("qwen", ("Qwen3-32b", "qwen-max"), 262144, "enable_thinking"),
            ("doubao", ("doubao-seed-1.6", "doubao-1.5", "doubao-2"), 262144, "thinking_toggle"),
            ("kimi", ("kimi-k3",), 1048576, "reasoning_effort"),
            ("kimi", ("kimi-k2.6", "kimi-k2.7", "kimi-k2"), 262144, "thinking_toggle"),
            ("kimi", ("moonshot-v1-128k",), 128000, "none"),
            ("zhipu", ("glm-5",), 262144, "reasoning_effort"),
            ("zhipu", ("glm-4.5", "GLM-4"), 262144, "thinking_toggle"),
            ("minimax", ("MiniMax-M4", "MiniMax-M2"), 1048576, "reasoning_effort"),
            ("minimax", ("MiniMax-Text-01",), 1048576, "none"),
            ("xai", ("grok-4-fast",), 2097152, "reasoning_effort"),
            ("xai", ("grok-3-mini",), 1048576, "reasoning_effort"),
        ):
            for mid in series:
                with self.subTest(vendor=vendor, model=mid):
                    caps = capabilities(vendor, mid + "-snapshot")
                    self.assertEqual((caps.context_window, caps.thinking_control), (window, control))

    def test_family_specific_flags(self):
        ds = capabilities("deepseek", "deepseek-flash")
        self.assertEqual(ds.supported_efforts, ("low", "high", "max"))
        self.assertEqual(ds.cache_mode, "automatic")
        self.assertTrue(ds.supports_vision)
        self.assertTrue(capabilities("deepseek", "deepseek-reasoner").thinking_required)
        self.assertEqual(capabilities("deepseek", "deepseek-chat").thinking_control, "none")
        for vendor, mid in (("qwen", "Qwen3-VL-Plus"), ("zhipu", "glm-4.5v"), ("zhipu", "GLM-4V"),
                            ("openai", "gpt-5"), ("gemini", "models/gemini-3-pro")):
            self.assertTrue(capabilities(vendor, mid).supports_vision)
        claude = capabilities("anthropic", "claude-opus-4-6")
        self.assertEqual((claude.long_context_mode, claude.cache_mode), ("native_1m", "explicit"))
        self.assertFalse(capabilities("siliconflow", "opaque").output_includes_reasoning)

    def test_aggregators_and_opaque_endpoint_ids_do_not_inherit_official_rules(self):
        for vendor in ("openrouter", "siliconflow", "ollama", "lmstudio", "vllm"):
            for mid in ("deepseek/deepseek-flash", "claude/claude-opus-5", "gpt-5"):
                caps = capabilities(vendor, mid)
                self.assertIsNone(caps.context_window)
                self.assertIsNone(caps.supports_vision)
                self.assertNotEqual(caps.thinking_control, "thinking_toggle")
        self.assertIsNone(lookup_catalog_entry("doubao", "doubao", "openai_compat", "ep-doubao-seed-1m"))
        self.assertIsNone(capabilities("doubao", "ep-doubao-2").context_window)
        self.assertEqual(capabilities("doubao", "ep-test", context_window_override=35000).context_window, 35000)


if __name__ == "__main__":
    unittest.main()
