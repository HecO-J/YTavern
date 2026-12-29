"""Offline checks for provider transactions, catalogue refresh and bounded connection probes."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from backend.core import config_manager as config, security
from backend.core.model_selection import ModelSelectionError
from backend.llm import registry
from backend.llm.base import LLMAdapter
from backend.memory import summarizer
from backend.remote.auth import classify_remote_route, remote_settings_view
from backend.routes import chat, providers, system
from backend.services import sleep_scheduler, turn_runner
from backend.services.connection_resolver import get_llm_adapter, resolve_connection_from_config, resolve_session_connection


BASE = {"id": "example", "name": "Example", "base_url": "https://service.invalid/gateway/v1"}
MODEL = {"id": "deepseek-reasoner", "name": "Reasoner", "enabled": True,
         "thinking_mode": "native_on", "reasoning_effort": "high"}
OPTIONS = {"proxy_url": "http://127.0.0.1:9999", "timeout_s": 57.5, "extra_headers": {"X-Route": "demo"},
           "extra_body": {"route": "demo"}, "supports_stream_usage": False,
           "supports_system_role": False, "strip_history_reasoning": False}


def example_config(**overrides):
    row = {**BASE, **OPTIONS, "template": "custom", "vendor_dialect": "deepseek", "protocol": "openai_compat",
           "models": [dict(MODEL)], **overrides}
    return {"active_provider_id": BASE["id"], "active_model_id": MODEL["id"], "providers": [row]}


class ProviderWriteTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = folder / "config.json"
        stack.enter_context(patch.object(config, "USER_CONFIG_FILE", self.path))
        stack.enter_context(patch.object(security, "SECRETS_FILE", folder / "keys.json"))
        app = FastAPI()
        app.include_router(providers.router)
        app.include_router(system.router)
        self.client = stack.enter_context(TestClient(app))

    def save(self, **changes):
        response = self.client.post("/api/providers", json={**BASE, **changes})
        self.assertEqual(response.status_code, 200, response.text[:160])
        result = response.json()
        self.assert_snapshot(result)
        return result

    def assert_snapshot(self, result):
        self.assertTrue({"providers", "active_provider_id", "active_model_id", "summarizer_provider_id",
                         "summarizer_model_id", "vision_settings", "revision"} <= result.keys())
        self.assertRegex(result["revision"], r"^[a-f0-9]{16}$")
        for row in result["providers"]:
            self.assertTrue(row["vendor"] and row["vendor_dialect"])
            for model in row["models"]:
                self.assertIn("vision", model["capabilities"])

    def test_update_preserves_omitted_catalogue_and_supports_delta_null_and_clear(self):
        first = self.save(models=[{**MODEL, "vision_override": False, "context_window_override": 8192},
                                  {"id": "remove"}], vendor_dialect="deepseek", enabled=False)
        original = first["providers"][-1]
        for change in ({"name": "Renamed"}, {"models": None}):
            saved = self.save(**change)["providers"][-1]
            self.assertEqual(saved["models"], original["models"])
            self.assertEqual(saved["vendor_dialect"], "deepseek")
            self.assertFalse(saved["enabled"])
        updated = self.save(
            model_changes=[{"id": MODEL["id"], "vision_override": None, "context_window_override": None},
                           {"id": "added", "name": "Added"}, {"id": "added", "vision_override": True}],
            remove_model_ids=["remove", "absent"],
        )
        kept, added = updated["providers"][-1]["models"]
        self.assertNotIn("context_window_override", kept)
        self.assertNotIn("vision_override", kept)
        self.assertEqual(kept["reasoning_effort"], "high")
        self.assertEqual(kept["capabilities"]["context_window"], 128000)
        self.assertEqual((added["id"], added["name"], added["capabilities"]["vision"]), ("added", "Added", "supported"))
        self.assertEqual(self.save(models=[])["providers"][-1]["models"], [])
        self.assert_snapshot(self.client.delete("/api/providers/example").json())

    def test_revision_is_public_canonical_and_never_saved_with_runtime_capabilities(self):
        raw = [{**BASE, "models": [MODEL]}]
        copy = deepcopy(raw)
        revision = config.compute_providers_revision(raw)
        same = dict(reversed(list(raw[0].items())))
        same.update(api_key="DUMMY_HIDDEN", has_api_key=True, key_hint="hidden", models=[{**MODEL, "capabilities": {}}])
        self.assertEqual(revision, config.compute_providers_revision([same]))
        self.assertEqual(raw, copy)
        initial = self.client.get("/api/config").json()
        self.assertTrue(initial["show_model_setup"])
        self.assertEqual(initial["providers_revision"], config.compute_providers_revision(initial["providers"]))
        echo = {"providers": initial["providers"], "providers_revision": initial["providers_revision"]}
        self.assertTrue(self.client.patch("/api/config", json=echo).json()["show_model_setup"])
        saved = self.save(models=[MODEL], vendor_dialect="deepseek")
        stale = self.client.patch("/api/config", json=echo)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["revision"], saved["revision"])
        cfg = self.client.get("/api/config").json()
        self.assertEqual(saved["revision"], cfg["providers_revision"])
        self.assertEqual(saved["revision"], self.client.get("/api/providers").json()["revision"])
        self.assertEqual(cfg["providers"][-1]["models"][0]["capabilities"]["thinking"], "required")
        self.save(models=saved["providers"][-1]["models"])
        response = self.client.patch("/api/config", json={"providers": saved["providers"]})
        self.assertEqual(response.status_code, 200)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("providers_revision", data)
        self.assertNotIn('"capabilities"', json.dumps(data["providers"]))

    def test_concurrent_updates_with_one_revision_commit_once_including_the_key(self):
        version = self.save(models=[MODEL])["revision"]
        barrier = Barrier(2)

        def change(name):
            barrier.wait(5)
            return self.client.post("/api/providers", json={
                **BASE, "name": name, "api_key": "DUMMY_KEY_" + name, "expected_revision": version,
            })

        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(change, ("one", "two")))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        current = self.client.get("/api/providers").json()
        winner = current["providers"][-1]["name"]
        self.assertNotEqual(version, current["revision"])
        self.assertEqual(security.get_profile_api_key("example"), "DUMMY_KEY_" + winner)
        stale = next(r for r in responses if r.status_code == 409)
        self.assertEqual(stale.json()["revision"], current["revision"])
        self.assertNotIn("DUMMY_", stale.text)
        self.assertEqual(self.client.delete("/api/providers/example", params={"expected_revision": version}).status_code, 409)

    def test_old_revision_cannot_delete_an_identical_recreated_provider(self):
        url = "/api/providers/example"
        for key in ("", "DUMMY_STORED"):
            with self.subTest(keyed=bool(key)):
                first = self.save(models=[MODEL], api_key=key)
                initial_seq = config.load_user_config()["providers_mutation_seq"]
                expected = {"expected_revision": first["revision"]}
                removed = self.client.delete(url, params=expected)
                self.assertEqual(removed.status_code, 200)
                self.assertEqual(config.load_user_config()["providers_mutation_seq"], initial_seq + 1)
                restored = self.save(models=[MODEL], api_key=key, expected_revision=removed.json()["revision"])
                self.assertEqual(config.load_user_config()["providers_mutation_seq"], initial_seq + 2)
                self.assertEqual(first["providers"], restored["providers"])
                stale = self.client.delete(url, params=expected)
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(stale.json()["revision"], restored["revision"])
                self.assertEqual(self.client.get("/api/config").json()["providers_revision"], restored["revision"])
                self.assertEqual(self.client.get("/api/providers").json()["providers"], restored["providers"])
                self.assertEqual(security.get_profile_api_key("example"), key)
                fresh = self.client.delete(url, params={"expected_revision": restored["revision"]})
                self.assertEqual(fresh.status_code, 200)

    def test_key_only_writes_advance_the_public_revision_and_guard_deletes(self):
        start = self.save(models=[MODEL])
        start_seq = config.load_user_config()["providers_mutation_seq"]
        version = start["revision"]
        barrier = Barrier(2)

        def rotate(key):
            barrier.wait(5)
            return self.client.post("/api/providers", json={**BASE, "api_key": key, "expected_revision": version})

        keys = ("DUMMY_FIRST", "DUMMY_SECOND")
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(rotate, keys))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        winner = next(i for i, r in enumerate(responses) if r.status_code == 200)
        current = responses[winner].json()
        self.assertEqual(security.get_profile_api_key("example"), keys[winner])
        self.assertEqual(current["revision"], responses[1 - winner].json()["revision"])
        expected = start["providers"]
        expected[-1]["key_revision"] = 1
        self.assertEqual(current["revision"], config.compute_providers_revision(expected, start_seq + 1))
        self.assertNotEqual(version, current["revision"])
        self.assertNotIn("DUMMY_", self.path.read_text(encoding="utf-8"))
        # A full legacy echo cannot reset the server-owned counter.
        expected[-1].pop("key_revision")
        echoed = self.client.patch("/api/config", json={"providers": expected}).json()
        self.assertEqual(echoed["providers_revision"], current["revision"])
        legacy = self.client.post("/api/profiles", json={**BASE, "model_id": MODEL["id"], "api_key": keys[winner]})
        self.assertEqual(legacy.status_code, 200)
        latest = self.client.get("/api/providers").json()
        self.assertEqual(latest["providers"][-1]["key_revision"], 2)
        self.assertEqual(config.load_user_config()["providers_mutation_seq"], start_seq + 2)
        stale = self.client.delete("/api/providers/example", params={"expected_revision": current["revision"]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["revision"], latest["revision"])
        cleared = self.save(base_url="https://other.invalid", expected_revision=latest["revision"])
        self.assertEqual(cleared["providers"][-1]["key_revision"], 3)
        self.assertEqual(config.load_user_config()["providers_mutation_seq"], start_seq + 3)
        self.assertFalse(security.get_profile_api_key("example"))
        deleted = self.client.delete("/api/providers/example", params={"expected_revision": cleared["revision"]})
        self.assertEqual(deleted.status_code, 200)

    def test_parallel_incremental_updates_keep_both_edits(self):
        self.save(models=[MODEL])
        barrier = Barrier(2)

        def add(mid):
            barrier.wait(5)
            return self.client.post("/api/providers", json={**BASE, "model_changes": [{"id": mid}]})

        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(add, ("a", "b")))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        rows = config.load_user_config()["providers"][-1]["models"]
        self.assertEqual({m["id"] for m in rows}, {MODEL["id"], "a", "b"})

    def test_catalogue_drops_credential_echoes_before_storage_and_remote_display(self):
        key = "DUMMY_9a7b5c3d1e"
        self.save(api_key=key)
        unsafe = [key, "prefix-" + key[-8:], key[:8] + " " + key[8:], "AUTHORIZATION: Basic private",
                  "Bearer private", "https://example.invalid/?key=private", "https://" + "user:private@example.invalid"]
        rows = [{"id": "owner/safe:latest", "name": "Safe"}]
        for i, value in enumerate(unsafe):
            rows.extend([{"id": value}, {"id": f"safe-{i}", "name": value}])
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": rows})))
        with patch.object(registry, "build_async_client", return_value=client):
            response = self.client.post("/api/providers/example/fetch_models")
        self.assertEqual(response.status_code, 200)
        models = response.json()["models"]
        self.assertEqual([(m["id"], m["name"]) for m in models],
                         [("owner/safe:latest", "Safe")] + [(f"safe-{i}", f"safe-{i}") for i in range(len(unsafe))])
        # Alternate fetch implementations still pass the persistence boundary.
        with patch.object(providers, "fetch_remote_models", AsyncMock(return_value=rows)):
            self.assertEqual(self.client.post("/api/providers/example/fetch_models").status_code, 200)
        stored = self.path.read_text(encoding="utf-8")
        # Even legacy data written before the ingestion check must be filtered on read.
        legacy = example_config(models=rows)
        legacy.update(active_model_id="owner/safe:latest", summarizer_model_id=unsafe[-1],
                      vision_settings={"vision_model_id": unsafe[-2]})
        view = remote_settings_view(legacy, full_control=False)
        self.assertEqual((view["active_provider_id"], view["active_model_id"]), ("example", "owner/safe:latest"))
        self.assertEqual(view["providers"][0]["models"][0]["name"], "Safe")
        for text in (response.text, stored, json.dumps(view)):
            for forbidden in (*unsafe, "private", "Bearer", "AUTHORIZATION"):
                self.assertNotIn(forbidden, text)

    def test_disabled_or_emptied_catalogues_block_pinned_chat_and_both_probe_routes(self):
        pid, mid = BASE["id"], MODEL["id"]
        session = {"character_id": "", "profile_id": f"{pid}::{mid}"}
        rt = SimpleNamespace(sessions=Mock())
        rt.sessions.get_session.return_value = session
        config.update_user_config(example_config())
        for changes in ({"enabled": False}, {"model_changes": [{"id": mid, "enabled": False}]},
                        {"remove_model_ids": [mid]}, {"models": []}):
            with self.subTest(changes=changes), patch.object(providers, "get_llm_adapter") as adapter:
                self.save(enabled=True, models=[MODEL])
                self.save(**changes)
                cfg = config.load_user_config()
                if not cfg["providers"][0]["models"]:
                    self.assertIs(cfg["providers"][0]["catalog_emptied"], True)
                with self.assertRaises(ModelSelectionError):
                    resolve_connection_from_config(cfg)
                with self.assertRaises(ModelSelectionError):
                    chat._require_active_session(rt, "session", check_model=True)
                self.assertEqual(self.client.post(f"/api/providers/{pid}/test", json={"model_id": mid}).status_code, 404)
                self.assertEqual(self.client.post(f"/api/profiles/{pid}::{mid}/test").status_code, 404)
                adapter.assert_not_called()
        self.assertNotIn("catalog_emptied", self.save(model_changes=[MODEL])["providers"][0])
        cleared = self.client.patch("/api/config", json={"providers": example_config(models=[])["providers"]})
        self.assertTrue(cleared.json()["providers"][0]["catalog_emptied"])
        self.assertTrue(self.save(name="Still empty")["providers"][0]["catalog_emptied"])
        with patch.object(providers, "fetch_remote_models", AsyncMock(return_value=[MODEL])):
            restored = self.client.post("/api/providers/example/fetch_models").json()
        self.assertNotIn("catalog_emptied", restored["providers"][0])
        self.assertEqual(resolve_session_connection(config.load_user_config(), session)[1].model_id, mid)

    def test_new_empty_catalogue_still_accepts_explicit_models(self):
        for pid, url in (("ollama", "http://127.0.0.1:11434/v1"), ("custom", BASE["base_url"])):
            self.save(id=pid, enabled=True, base_url=url, models=[])
            selection = {"active_provider_id": pid, "active_model_id": "manual"}
            response = self.client.patch("/api/config", json=selection)
            self.assertEqual(response.status_code, 200)
            cfg = config.load_user_config()
            self.assertEqual(resolve_connection_from_config(cfg)[1].model_id, "manual")
            self.assertEqual(resolve_session_connection(cfg, {"profile_id": pid + "::manual"})[1].model_id, "manual")
            self.save(id=pid, enabled=False, base_url=url)
            self.assertEqual(self.client.patch("/api/config", json=selection).status_code, 400)

    def test_config_selection_cannot_reopen_a_cleared_catalogue(self):
        selection = {"active_provider_id": BASE["id"], "active_model_id": "manual"}
        marked = {"providers": [{**BASE, "models": [], "catalog_emptied": True}]}
        self.assertEqual(self.client.patch("/api/config", json={**marked, **selection}).status_code, 400)
        self.save(models=[MODEL])
        empty = {"providers": [{**BASE, "models": []}]}
        self.assertEqual(self.client.patch("/api/config", json={**empty, **selection}).status_code, 400)
        self.save(models=[])
        for payload in (selection, {**empty, **selection}):
            self.assertEqual(self.client.patch("/api/config", json=payload).status_code, 400)
        self.assertTrue(config.load_user_config()["providers"][-1]["catalog_emptied"])

    def test_catalogue_refresh_merges_against_latest_explicit_overrides(self):
        self.save(models=[MODEL, {"id": "local"}, {"id": "removed"}], vendor_dialect="deepseek")
        remote = {"supports_vision": True, "context_window": 20000, "output_token_limit": 512}

        async def refresh(**kwargs):
            self.assertEqual(kwargs["vendor"], "custom")
            def edit(cfg):
                cfg["providers"][-1]["models"].pop()
                cfg["providers"][-1]["models"][0].update(
                    context_window_override=4000, vision_override=False, enabled=False, name="Local rename")
            config.mutate_user_config(edit)
            return [{"id": MODEL["id"], "name": "Remote", "enabled": True, "thinking_mode": "auto", "context_window": 20000,
                     "remote_capabilities": remote}, {"id": "new", "remote_capabilities": {}}, {"id": "removed"}]

        with patch.object(providers, "fetch_remote_models", refresh):
            response = self.client.post("/api/providers/example/fetch_models")
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assert_snapshot(result)
        self.assertEqual(result["fetched_count"], 3)
        self.assertEqual(result["models"], result["providers"][-1]["models"])
        model, new, local = result["models"]
        self.assertEqual(model["name"], "Local rename")
        self.assertEqual((new["id"], local["id"]), ("new", "local"))
        self.assertEqual(model["capabilities"]["vision"], "unsupported")
        self.assertEqual(model["capabilities"]["context_window"], 4000)
        self.assertEqual(model["capabilities"]["output_token_limit"], 512)
        self.assertEqual(model["remote_capabilities"], remote)
        self.assertNotIn("context_window", model)
        self.assertFalse(model["enabled"])
        self.assertEqual((model["thinking_mode"], model["reasoning_effort"]), ("native_on", "high"))
        self.assertEqual(config.load_user_config()["providers"][-1]["models"][0]["remote_capabilities"], remote)
        self.assertNotIn("capabilities", config.load_user_config()["providers"][-1]["models"][0])

    def test_local_rename_survives_a_newer_refresh_and_later_remote_label_changes(self):
        url = "/api/providers/example/fetch_models"
        self.save(models=[MODEL])
        started, release = Event(), Event()

        async def refresh(**kwargs):
            if not started.is_set():
                started.set()
                self.assertTrue(await asyncio.to_thread(release.wait, 5))
            return [MODEL]

        with patch.object(providers, "fetch_remote_models", refresh), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.client.post, url)
            try:
                self.assertTrue(started.wait(5))
                self.save(model_changes=[{"id": MODEL["id"], "name": "Local"}])
                newer = self.client.post(url)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).status_code, 409)
        self.assertEqual(newer.json()["models"][0]["name"], "Local")

        def fetch_label(name):
            with patch.object(providers, "fetch_remote_models", AsyncMock(return_value=[{**MODEL, "name": name}])):
                return self.client.post(url).json()["models"][0]["name"]

        self.assertEqual(fetch_label("Remote 2"), "Local")
        # Returning to the remote name resumes normal label updates.
        self.save(model_changes=[{"id": MODEL["id"], "name": "Remote 2"}])
        self.assertEqual(fetch_label("Remote 3"), "Remote 3")

    def test_newest_refresh_wins_in_both_completion_orders(self):
        url = "/api/providers/example/fetch_models"
        for order in ((1, 0), (0, 1)):
            # Start each race with a fresh row, not a local rename of the previous winner.
            self.save(models=[])
            self.save(models=[MODEL])
            started, release = [Event(), Event()], [Event(), Event()]

            async def fetch(**kwargs):
                index = int(started[0].is_set())
                started[index].set()
                self.assertTrue(await asyncio.to_thread(release[index].wait, 5))
                return [{"id": MODEL["id"], "name": ("Earlier", "Latest")[index],
                         "remote_capabilities": {"context_window": (8192, 65536)[index]}}]

            with (self.subTest(order=order), patch.object(providers, "fetch_remote_models", fetch),
                  ThreadPoolExecutor(2) as pool):
                requests = []
                for ready in started:
                    requests.append(pool.submit(self.client.post, url))
                    self.assertTrue(ready.wait(5))
                for index in order:
                    release[index].set()
                    response = requests[index].result(timeout=5)
                    self.assertEqual(response.status_code, 200 if index else 409)
                row, = config.load_user_config()["providers"][-1]["models"]
                self.assertEqual((row["name"], row["remote_capabilities"]["context_window"]), ("Latest", 65536))

    def test_catalogue_refresh_rejects_a_changed_destination_dialect_or_key(self):
        for key, value in (("base_url", "https://changed.invalid"), ("protocol", "gemini"),
                           ("proxy_url", "http://localhost:1234"), ("vendor_dialect", "qwen"), ("api_key", "next")):
            with self.subTest(key=key):
                config.update_user_config(example_config())
                async def refresh(**kwargs):
                    if key == "api_key":
                        security.set_profile_api_key("example", value, base_url=BASE["base_url"])
                    else:
                        config.mutate_user_config(lambda cfg: cfg["providers"][0].update({key: value}))
                    return [{"id": "stale"}]
                with patch.object(providers, "fetch_remote_models", refresh):
                    response = self.client.post("/api/providers/example/fetch_models")
                self.assertEqual(response.status_code, 409)
                self.assertNotIn("stale", self.path.read_text(encoding="utf-8"))

    def test_invalid_keys_cannot_replace_stored_credentials_on_any_path(self):
        original = "DUMMY_STORED"
        self.save(api_key=f"  {original}  ")
        for key in ("value\n", "\rvalue", "\x00", "\t", "a\x7fb", " ••••1234 ", "****", "***", "DUMMY_***234"):
            with self.subTest(key=repr(key)):
                for route, body in (("providers", BASE), ("profiles", {**BASE, "model_id": "chat"})):
                    response = self.client.post("/api/" + route, json={**body, "api_key": key})
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn(original, response.text)
                with self.assertRaises(ValueError):
                    security.set_profile_api_key("example", key)
                self.assertEqual(security.get_profile_api_key("example"), original)
        self.save(api_key="")
        security.set_profile_api_key("example", " ")
        self.assertEqual(security.get_profile_api_key("example"), original)
        security.delete_profile_api_key("example")
        self.assertEqual(security.get_profile_api_key("example"), "")

    def test_active_selection_rejects_missing_disabled_and_unregistered_destinations(self):
        self.save(models=[MODEL, {"id": "inactive", "enabled": False}])
        for pid, mid in (("example", "missing"), ("missing", MODEL["id"]), ("example", "inactive"),
                         ("example", ""), ("", MODEL["id"])):
            response = self.client.patch("/api/config", json={"active_provider_id": pid, "active_model_id": mid})
            self.assertEqual(response.status_code, 400)
        for changes in ({"enabled": False}, {"protocol": "unregistered"}):
            config.update_user_config({"providers": example_config(**changes)["providers"]})
            response = self.client.patch("/api/config", json={"active_provider_id": "example", "active_model_id": MODEL["id"]})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(config.load_user_config()["active_provider_id"], "deepseek")
        with patch.object(providers, "get_llm_adapter") as factory:
            response = self.client.post("/api/providers/example/test").json()
            self.assertFalse(response["ok"])
            self.assertEqual(response["code"], "unsupported_protocol")
            self.assertIn("不支持的模型协议", response["error"])
            factory.assert_not_called()

    def test_both_probe_routes_use_typed_generation_and_safe_failures(self):
        config.update_user_config(example_config())
        adapter = AsyncMock()
        adapter.complete_once.return_value = {"content": "ok"}
        with patch.object(providers, "get_llm_adapter", return_value=adapter):
            for mode in ("quick", "configured"):
                response = self.client.post("/api/providers/example/test", json={"mode": mode, "model_id": MODEL["id"]})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["ok"])
                self.assertEqual(response.json()["mode"], mode)
                profile, _, _, params = adapter.complete_once.await_args.args
                self.assertEqual(profile.proxy_url, OPTIONS["proxy_url"])
                self.assertEqual(params.resolved.extra_headers, OPTIONS["extra_headers"])
                self.assertEqual(params.resolved.extra_body["route"], "demo")
                self.assertEqual(params.resolved.purpose, "test_" + mode)
                self.assertTrue(params.resolved.thinking_enabled)
                self.assertNotIn("disabled", str(params.resolved.vendor_body))
                self.assertEqual(params.resolved.reasoning_effort, "low" if mode == "quick" else "high")
            self.assertEqual(self.client.post("/api/providers/example/test", json={"mode": "invalid"}).status_code, 422)
            adapter.complete_once.return_value = {"content": "  \u200b", "thought": "internal"}
            result = self.client.post("/api/profiles/example::deepseek-reasoner/test").json()
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "empty")
            adapter.complete_once.side_effect = RuntimeError("HTTP 401 private-upstream-error")
            result = self.client.post("/api/providers/example/test").json()
            self.assertEqual(result["code"], "credential")
            self.assertNotIn("private-upstream-error", str(result))
            adapter.complete_once.side_effect = HTTPException(502, "private-upstream-error")
            self.assertNotIn("private-upstream-error", self.client.post("/api/providers/example/test").text)

    def test_required_thinking_probe_on_the_wire_keeps_gateway_options(self):
        config.update_user_config(example_config(extra_body={"route": "demo", "thinking": {"type": "disabled"}}))
        requests = []

        def reply(request):
            requests.append(request)
            content = 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, text=content)

        for mode, effort in (("quick", "low"), ("configured", "high")):
            client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
            with patch("backend.llm.openai_compat.build_async_client", return_value=client) as connect:
                result = self.client.post("/api/providers/example/test", json={"mode": mode}).json()
            self.assertTrue(result["ok"], result)
            connect.assert_called_once_with(OPTIONS["timeout_s"], OPTIONS["proxy_url"])
            request = requests[-1]
            self.assertEqual(request.url.path, "/gateway/v1/chat/completions")
            self.assertEqual(request.headers["X-Route"], "demo")
            payload = json.loads(request.content)
            self.assertEqual(payload["route"], "demo")
            self.assertNotIn("disabled", str(payload))
            self.assertEqual(payload["reasoning_effort"], effort)
            self.assertNotIn("stream_options", payload)


class CatalogueTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_protocols_reject_auth_in_remote_ids_and_names(self):
        key = "DUM%2BKEY"
        for protocol, id_key, name_key in (("openai_compat", "id", "name"), ("openai_responses", "id", "name"),
                                          ("anthropic", "id", "display_name"), ("gemini", "name", "displayName")):
            gemini = protocol == "gemini"
            prefix = "models/" if gemini else ""
            rows = [{id_key: prefix + key}, {id_key: prefix + key.replace("%", "%25")},
                    {id_key: prefix + "safe", name_key: "Bearer private"}]
            payload = {"models" if gemini else "data": rows}
            client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))
            with self.subTest(protocol=protocol), patch.object(registry, "build_async_client", return_value=client):
                result = await registry.fetch_provider_models(protocol, BASE["base_url"], key)
                self.assertEqual([(m["id"], m["name"]) for m in result], [("safe", "safe")])

    async def fetch(self, protocol, respond, vendor=""):
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch.object(registry, "build_async_client", return_value=client):
            return await registry.fetch_provider_models(
                protocol, "https://service.invalid/gateway/v1/models?region=demo", vendor=vendor,
            )

    async def test_cursor_pagination_keeps_gateway_query_and_normalizes_remote_metadata(self):
        for protocol in ("anthropic", "gemini"):
            calls = []
            def respond(request):
                calls.append(request)
                self.assertEqual(request.url.path, "/gateway/v1/models")
                self.assertEqual(request.url.params["region"], "demo")
                second = len(calls) == 2
                token = "opaque+&=cursor"
                ids = ["one", "two"] if second else ["one"]
                if second:
                    self.assertEqual(request.url.params["pageToken" if protocol == "gemini" else "after_id"], token)
                if protocol == "gemini":
                    rows = [{"name": "models/" + mid, "supportedGenerationMethods": ["generateContent"],
                             "inputTokenLimit": 4096} for mid in ids]
                    return httpx.Response(200, json={"models": rows, "nextPageToken": "" if second else token})
                return httpx.Response(200, json={"data": [{"id": mid, "max_input_tokens": 4096} for mid in ids],
                                                 "has_more": not second, "last_id": token})

            with self.subTest(protocol=protocol):
                rows = await self.fetch(protocol, respond)
                self.assertEqual(len(calls), 2)
                self.assertEqual([row["id"] for row in rows], ["one", "two"])
                self.assertEqual(rows[0]["remote_capabilities"], {"input_token_limit": 4096})
                for key in ("vision_override", "supports_vision", "reasoning_effort"):
                    self.assertNotIn(key, rows[0])

        rows = await self.fetch("openai_compat", lambda _: httpx.Response(200, json={"data": [{
            "id": "custom", "architecture": {"input_modalities": ["image", "text"]},
            "effort": {"supported_levels": ["low", "high"]}, "untrusted": "private",
        }]}), vendor="openrouter")
        self.assertEqual(rows[0]["remote_capabilities"],
                         {"thinking_control": "reasoning", "supported_efforts": ["low", "high"], "supports_vision": True})
        self.assertNotIn("reasoning_effort", rows[0])
        self.assertNotIn("vision_override", rows[0])

    async def test_page_byte_and_deadline_caps_cover_the_whole_catalogue(self):
        calls = []
        def endless(request):
            calls.append(request)
            return httpx.Response(200, json={"models": [], "nextPageToken": str(len(calls))})

        with self.assertRaisesRegex(RuntimeError, "过大"):
            await self.fetch("gemini", endless)
        self.assertEqual(len(calls), 10)
        calls.clear()
        self.assertEqual(registry._CATALOGUE_BYTES, 16 * 1024 * 1024)
        with patch.object(registry, "_CATALOGUE_BYTES", 40), self.assertRaisesRegex(RuntimeError, "过大"):
            await self.fetch("gemini", endless)
        self.assertEqual(len(calls), 2)
        async def stalled(request):
            await asyncio.Event().wait()
        deadline = registry.timeout
        with patch.object(registry, "timeout", side_effect=lambda _: deadline(.04)) as timer:
            with self.assertRaises(TimeoutError):
                await self.fetch("anthropic", stalled)
        timer.assert_called_once_with(30)


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    def test_registry_advertises_responses_and_preserves_extension_protocols(self):
        self.assertEqual(len(registry.PROVIDER_TEMPLATES), 16)
        for template in registry.PROVIDER_TEMPLATES:
            self.assertTrue({"vendor", "group", "dialect", "dialects", "description", "key_console_url"} <= template.keys())
        specs = {spec["protocol"]: spec for spec in registry.list_protocol_specs()}
        self.assertTrue({"openai_compat", "openai_responses", "anthropic", "gemini"} <= specs.keys())
        for spec in specs.values():
            self.assertIs(type(spec["available"]), bool)
            self.assertIn("auto", spec["supported_modes"])
            self.assertIs(type(spec["supports_effort"]), bool)
        for protocol in ("openai_compat", "openai_responses", "anthropic", "gemini"):
            self.assertTrue(specs[protocol]["available"])
            self.assertEqual(get_llm_adapter(protocol).capabilities.protocol, protocol)
        with patch.dict(registry._ADAPTER_REGISTRY):
            @registry.register_llm_adapter("extension")
            class Extension(LLMAdapter):
                pass
            self.assertIsInstance(get_llm_adapter("extension"), Extension)
            _, profile = resolve_connection_from_config(example_config(protocol="extension"))
            self.assertEqual(profile.provider_type, "extension")
        for call in (lambda: registry.get_llm_adapter("bad"), lambda: get_llm_adapter("bad"),
                     lambda: resolve_connection_from_config(example_config(protocol="bad"))):
            with self.assertRaisesRegex(ValueError, "不支持的模型协议: bad"):
                call()

    def test_session_preserves_options_and_unknown_vision_is_off(self):
        model = {"id": "mystery-vision", "remote_capabilities": {
            "context_window": 16000, "input_token_limit": 8000, "output_token_limit": 600,
        }}
        snapshot, profile = resolve_session_connection(example_config(models=[model]), {"profile_id": "example::mystery-vision"})
        self.assertEqual((profile.vendor, profile.vendor_dialect), ("custom", "deepseek"))
        self.assertIsNone(profile.capabilities.supports_vision)
        self.assertFalse(profile.supports_vision)
        self.assertEqual((profile.context_window, profile.input_token_limit, profile.output_token_limit), (16000, 8000, 600))
        for key, value in OPTIONS.items():
            self.assertEqual(snapshot[key], value)
            self.assertEqual(getattr(profile, key), value)
        model["vision_override"] = True
        _, profile = resolve_connection_from_config(example_config(models=[model]), "example", "mystery-vision")
        self.assertTrue(profile.supports_vision)

    async def test_probe_deadline_and_disconnect_wait_for_upstream_cleanup(self):
        self.assertEqual(providers._TEST_TIMEOUT_S, 20)
        for disconnect in (False, True):
            started, cleaned = asyncio.Event(), asyncio.Event()
            async def stalled(*args):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    cleaned.set()
            async def receive():
                await started.wait()
                return {"type": "http.disconnect"}
            with (self.subTest(disconnect=disconnect),
                  patch.object(providers, "load_user_config", return_value=example_config()),
                  patch.object(providers, "get_profile_api_key", return_value=""),
                  patch.object(providers, "get_llm_adapter", return_value=SimpleNamespace(complete_once=stalled)),
                  patch.object(providers, "_TEST_TIMEOUT_S", 20 if disconnect else .15)):
                if disconnect:
                    request = Request({"type": "http"}, receive=receive)
                    with self.assertRaises(HTTPException) as caught:
                        await asyncio.wait_for(providers.test_provider_connection("example", request=request), 2)
                    self.assertEqual(caught.exception.status_code, 499)
                else:
                    result = await asyncio.wait_for(providers.test_provider_connection("example"), 2)
                    self.assertFalse(result["ok"])
                    self.assertEqual((result["code"], result["mode"]), ("timeout", "quick"))
                self.assertTrue(started.is_set())
                self.assertTrue(cleaned.is_set())

    async def test_keyless_lan_and_loopback_policies_survive_the_summary_snapshot(self):
        for url, required, effective in (("http://192.168.1.40:8000/v1", False, False),
                                         ("http://127.0.0.1:8000/v1", True, False), (BASE["base_url"], True, True)):
            cfg = example_config(base_url=url, requires_key=required)
            snapshot, profile = resolve_connection_from_config(cfg)
            self.assertIs(profile.requires_key, effective)
            self.assertIs(snapshot["requires_key"], effective)
            self.assertIs(turn_runner._requires_key(profile, {"config": cfg}), effective)
            adapter = AsyncMock()
            adapter.complete_once.return_value = {"content": "done"}
            memory = Mock()
            memory.commit_capsule_if_snapshot_valid.return_value = "capsule"
            with (patch.object(summarizer, "get_profile_api_key", return_value=""),
                  patch.object(summarizer, "create_llm_adapter", return_value=adapter)):
                result = await summarizer.summarize_block_async(memory, snapshot, "session", "branch", [
                    {"role": "user", "seq": 1, "id": "1", "raw_content": "fixture"},
                ])
            self.assertEqual(result, None if effective else "capsule")
            self.assertEqual(adapter.complete_once.await_count, 0 if effective else 1)

    async def test_sleep_uses_the_same_keyless_lan_profile(self):
        _, profile = resolve_connection_from_config(example_config(base_url="http://192.168.1.40:8000/v1",
                                                                  requires_key=False))
        scheduler = sleep_scheduler.SleepScheduler(Mock())
        selected = ([], (1,), profile, [], False, False, 8192)
        adapter = AsyncMock()
        adapter.complete_once.return_value = {"content": "done"}

        async def consolidate(*args, complete_json, **kwargs):
            return await complete_json("summary", "instructions", {}) == "done"

        with (patch.object(scheduler, "_prepare", return_value=selected),
              patch.object(sleep_scheduler, "read_calibration", return_value=(1, 0)),
              patch.object(sleep_scheduler, "get_profile_api_key", return_value=""),
              patch.object(sleep_scheduler, "get_llm_adapter", return_value=adapter),
              patch.object(sleep_scheduler.SleepConsolidator, "consolidate", consolidate)):
            self.assertTrue(await scheduler.run_due("session", "branch", "manual"))
        self.assertEqual(adapter.complete_once.await_args.args[:2], (profile, ""))

    async def test_legacy_summary_strips_forced_tools_from_every_wire_request(self):
        body = {"tools": [{"type": "function"}], "tool_choice": "required", "route": "demo",
                "extra_body": {"functions": [{"name": "lookup"}], "function_call": "auto",
                               "parallel_tool_calls": True, "tool_choice": "required", "seed": 5}}
        snapshot, _ = resolve_connection_from_config(example_config(extra_body=body, requires_key=False))
        original = deepcopy(snapshot)
        requests = []

        def reply(request):
            requests.append(json.loads(request.content))
            data = {"choices": [{"delta": {"content": "summary"}, "finish_reason": "stop"}]}
            return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")

        def client(*args):
            return httpx.AsyncClient(transport=httpx.MockTransport(reply))

        memory = Mock()
        memory.commit_capsule_if_snapshot_valid.return_value = "capsule"
        block = [{"role": "user", "seq": i, "id": str(i), "raw_content": "fixture"} for i in range(34)]
        with (patch.object(summarizer, "get_profile_api_key", return_value=""),
              patch("backend.llm.openai_compat.build_async_client", side_effect=client)):
            result = await summarizer.summarize_block_async(memory, snapshot, "session", "branch", block)
        self.assertEqual(result, "capsule")
        self.assertEqual(snapshot, original)
        self.assertEqual(len(requests), 3)
        tool_fields = {"tools", "functions", "tool_choice", "function_call", "parallel_tool_calls"}
        for payload in requests:
            self.assertFalse(tool_fields & payload.keys())
            self.assertEqual((payload["route"], payload["seed"]), ("demo", 5))

    async def test_old_summary_keeps_transport_and_resolves_every_chunk(self):
        model = {**MODEL, "context_window_override": 21000}
        snapshot, selected = resolve_connection_from_config(example_config(models=[model]))
        adapter = AsyncMock()
        adapter.complete_once.return_value = {"content": '{"summary": "done", "keywords": []}'}
        memory = Mock()
        memory.commit_capsule_if_snapshot_valid.return_value = "capsule"
        block = [{"role": "user", "seq": i, "id": str(i), "raw_content": "fixture"} for i in range(34)]
        with (patch.object(summarizer, "get_profile_api_key", return_value="fixture"),
              patch.object(summarizer, "create_llm_adapter", return_value=adapter)):
            result = await summarizer.summarize_block_async(memory, snapshot, "session", "branch", block)
        self.assertEqual(result, "capsule")
        memory.release_summarize.assert_called_once_with("branch")
        self.assertEqual(adapter.complete_once.await_count, 3)
        for call in adapter.complete_once.await_args_list:
            profile, _, _, params = call.args
            self.assertEqual(profile.context_window, 21000)
            self.assertEqual(profile, selected)
            for key in OPTIONS:
                self.assertEqual(getattr(profile, key), getattr(selected, key))
            self.assertEqual((params.purpose, params.resolved.purpose), ("summary", "summary"))
            self.assertEqual(params.resolved.extra_headers, OPTIONS["extra_headers"])
            self.assertEqual(params.resolved.extra_body["route"], "demo")

    def test_chat_summary_is_typed_and_has_no_private_nested_data(self):
        bad = {"base_url": "private", "proxy_url": "private", "has_api_key": True, "key_hint": "private",
               "remote_capabilities": {"key": "private"}, "extra_headers": {"X-Route": "private"}}
        caps = {"vision": "supported", "thinking": "required", "cache": "automatic", "context_window": 4096,
                "input_token_limit": 2048, "supported_efforts": ["low", "high"]}
        model = {"id": "model", **bad, "enabled": bad, "name": bad, "context_window": bad,
                 "capabilities": {**bad, **caps, "output_token_limit": True,
                                  "supported_efforts": ["low", bad, "high", "private", "https://private/"]}}
        cfg = {"providers": [{"id": "example", "name": bad, **bad, "models": [model]}]}
        with patch("backend.remote.auth.load_secrets", return_value={"providers": {}, "profiles": {}}):
            view = remote_settings_view(cfg, full_control=False)
        self.assertEqual(view["providers"], [{"id": "example", "models": [{"id": "model", "capabilities": caps}]}])
        for field in (*bad, "private"):
            self.assertNotIn(field, str(view))
        self.assertEqual(classify_remote_route("GET", "/api/providers"), "full_control")
        self.assertEqual(classify_remote_route("GET", "/api/sessions"), "chat_only")
        self.assertEqual(classify_remote_route("POST", "/api/sessions"), "chat_only")


if __name__ == "__main__":
    unittest.main()
