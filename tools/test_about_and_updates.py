"""Offline checks for About, permissions, auto checks, backups and the restart handoff."""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI

from backend.core import config_manager
from backend.core.character_pack import CharacterPack
from backend.core.config_defaults import DEFAULT_CONFIG
from backend.core.security import public_settings, validate_public_settings
from backend.remote.auth import RemoteAccessMiddleware
from backend.routes import about, system
from backend.services import update_helper as helper, update_package as package, update_releases as releases, updates
from backend.storage.db import TavernDB
from tools import test_update_package as fixtures


class AboutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.PackageTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root, archive, self.manifest, self.tag, self.repo = fixture.package()
        self.archive = archive.read_bytes()
        self.folder = helper.workspace(self.root)
        self.profile = fixture.base / "profile"
        self.pack = CharacterPack(id="sample", display_name="旧名称", source="user",
                                  pack_root=self.profile / "characters/sample", user_data_dir=self.profile)
        self.rt = SimpleNamespace(active_pack=self.pack)
        self.manager = updates.UpdateManager(self.rt, DEFAULT_CONFIG["update_settings"], self.root)
        self.app = FastAPI(version="1.2.3")
        self.app.include_router(about.router)
        self.app.include_router(system.router)
        self.app.state.updates = self.manager
        self.app.state.request_shutdown = Mock()
        self.app.state.update_port = 18790
        self.app.state.shutdown_token = ""
        auth = Mock()
        auth.verify_token.side_effect = lambda *a, **kw: SimpleNamespace(permission=self.permission)
        self.app.add_middleware(RemoteAccessMiddleware, auth_store_getter=lambda: auth)
        self.requests = []
        self.reply = [{"tag_name": self.tag, "body": "新功能", "prerelease": True,
                       "assets": [{"name": package.MANIFEST_NAME}, {"name": package.ARCHIVE_NAME}]}]
        self.enabled = {"channel": "beta", "auto_check_enabled": True, "auto_update_enabled": True}
        self.client_patch = patch.object(releases, "github_client", side_effect=self.github)
        self.client_mock = self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        idle = patch.object(updates, "is_idle", return_value=True)
        self.idle = idle.start()
        self.addCleanup(idle.stop)

    def github(self):
        def respond(request):
            self.requests.append(request.url)
            if isinstance(self.reply, Exception):
                raise self.reply
            if request.url.host == "api.github.com":
                return httpx.Response(200, json=self.reply)
            if request.url.path.endswith(package.MANIFEST_NAME):
                return httpx.Response(200, json=self.manifest)
            if request.url.path.endswith(package.ARCHIVE_NAME):
                return httpx.Response(200, content=self.archive)
            raise AssertionError(request.url)
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    def client(self, remote=False):
        async def route(scope, receive, send):
            scope["tavern_remote_listener"] = remote
            await self.app(scope, receive, send)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=route), base_url="http://localhost",
                                 headers={"Authorization": "Bearer " + secrets.token_urlsafe()} if remote else {})

    async def test_local_info_unbound_and_dynamic_pack(self):
        self.manager.repo = package.repository("<owner>/example")
        self.assertEqual(self.manager.repo, "")
        self.assertFalse(package.repository("example/framework/../../elsewhere"))
        async with self.client() as client:
            info = (await client.get("/api/about")).json()
            self.assertEqual((info["version"], info["repository"], info["api_version"]), ("v0.1.0", "", "1.2.3"))
            self.assertTrue(info["local"])
            self.assertEqual(info["license"], "PolyForm Noncommercial 1.0.0")
            self.assertIn("Preact · 网页界面，MIT 许可证。", info["credits"])
            self.assertEqual(info["character"]["name"], "旧名称")
            fields = {"display_name": "新名称", "id": self.pack.id, "version": "1.0", "update_repo": "example/extra"}
            fixtures.write(self.pack.pack_root, "pack.json", json.dumps(fields).encode())
            info = (await client.get("/api/about")).json()
            self.assertEqual(info["character"]["name"], "新名称")
            self.assertEqual(info["pack_updates"][0]["update_repo"], "example/extra")
            self.assertIn("尚未绑定", (await client.post("/api/about/check-update")).json()["message"])
            self.client_mock.assert_not_called()

    async def test_permissions_even_on_loopback(self):
        for self.permission in ("chat_only", "full_control"):
            async with self.client(remote=True) as client:
                response = await client.get("/api/about")
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()["local"])
                for endpoint in ("check-update", "apply-update"):
                    self.assertEqual((await client.post("/api/about/" + endpoint)).status_code, 403)
                for fields in ({}, self.enabled):
                    result = await client.patch("/api/config", json={"update_settings": fields})
                    self.assertEqual(result.status_code, 403)
            self.client_mock.assert_not_called()

    async def test_strict_config_and_partial_writes(self):
        path = self.profile / "config.json"
        section = "update_settings"
        defaults = {"channel": "stable", "auto_check_enabled": False, "auto_update_enabled": False}
        self.assertEqual(DEFAULT_CONFIG[section], defaults)
        validate_public_settings({section: self.enabled})
        self.assertEqual(public_settings({section: self.enabled})[section], self.enabled)
        invalid = {"channel": "nightly", "auto_check_enabled": "true", "auto_update_enabled": 1}
        with patch.object(config_manager, "USER_CONFIG_FILE", path):
            saved = config_manager.update_user_config({section: invalid})
            self.assertEqual(saved[section], defaults)
            async with self.client() as client:
                for key, value in invalid.items():
                    result = await client.patch("/api/config", json={section: {key: value}})
                    self.assertEqual(result.status_code, 400)
                for key, value in self.enabled.items():
                    response = await client.patch("/api/config", json={section: {key: value}})
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(config_manager.load_user_config()[section], self.enabled)
                self.assertEqual((await client.get("/api/about")).json()[section], self.enabled)

    async def test_defaults_no_network_and_stable_beta_selection(self):
        await self.manager.tick()
        self.manager.configure({**self.enabled, "auto_check_enabled": False})
        await self.manager.tick()
        self.client_mock.assert_not_called()
        self.assertFalse(self.folder.exists())
        rows = [*self.reply, {"tag_name": "v1.0.0", "draft": True}, {"tag_name": "v0.1.1"},
                {"tag_name": "v0.1.9-beta.2"}, {"tag_name": "invalid"}, {"tag_name": "v0.1.10"}]
        self.assertEqual(releases.select_release(rows, "stable")["tag_name"], "v0.1.10")
        self.assertEqual(releases.select_release(rows, "beta")["tag_name"], self.tag)
        self.manager.current = self.tag
        self.manager.configure(DEFAULT_CONFIG["update_settings"])
        self.reply = rows
        self.assertEqual((await self.manager.check())["state"], "latest")

    async def test_offline_timeout_rate_limit_and_persistent_throttle(self):
        self.manager.configure(self.enabled)
        for failure, text in [(httpx.ConnectError("offline"), "网络"), (httpx.ReadTimeout("slow"), "超时")]:
            self.reply = failure
            result = await self.manager.check()
            self.assertIn(text, result["message"])
        with patch.object(releases, "github_client", return_value=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda r: httpx.Response(429)))):
            self.assertIn("限制", (await self.manager.check())["message"])
        other = updates.UpdateManager(self.rt, self.enabled, self.root)
        await other.tick()
        self.assertEqual(len(self.requests), 2)
        with patch("time.time", return_value=updates.time.time() + updates.INTERVAL + 1):
            await other.tick()
            self.assertEqual(len(self.requests), 3)

    async def test_cross_major_dependency_change_and_sha_failure(self):
        self.manager.configure(self.enabled)
        original = self.reply
        self.reply = [{"tag_name": "v1.0.0", "body": "重大变化"}]
        result = await self.manager.check()
        self.assertEqual((result["state"], result["notes"]), ("manual", "重大变化"))
        self.assertEqual(len(self.requests), 1)
        self.reply = original
        with patch.dict(self.manifest["requirements"], {"requirements-extra.txt": "0" * 64}):
            self.assertEqual((await self.manager.check())["state"], "manual")
        self.archive += b"bad"
        self.assertEqual((await self.manager.check())["state"], "available")
        await self.manager.prepare()
        self.assertIn("SHA256", self.manager.status()["message"])
        self.assertFalse((self.folder / package.ARCHIVE_NAME).exists())
        self.app.state.request_shutdown.assert_not_called()

    async def test_idle_preparation_and_restart_requires_snapshot(self):
        self.manager.configure(self.enabled)
        self.idle.return_value = False
        await self.manager.tick()
        self.assertEqual(self.manager.status()["state"], "available")
        self.assertEqual(len(self.requests), 2)
        self.idle.return_value = True
        await self.manager.tick()
        self.assertEqual(self.manager.status()["state"], "ready")
        self.assertEqual(len(self.requests), 3)
        self.rt.db = TavernDB(self.profile / "tavern.db")
        with patch.object(updates, "_launch") as launch:
            with patch.object(updates.DatabaseBackups, "create_manual", side_effect=OSError()):
                with self.assertRaisesRegex(updates.UpdateConflict, "备份失败"):
                    await self.manager.apply(self.app.state)
            launch.assert_not_called()
            self.app.state.request_shutdown.assert_not_called()
            result = await self.manager.apply(self.app.state)
            self.assertEqual(result["state"], "applying")
            self.assertEqual(len(updates.DatabaseBackups(self.rt.db).list_snapshots()), 1)
            launch.assert_called_once()
            self.app.state.request_shutdown.assert_called_once()
        state = updates.read_object(self.folder / "state.json")
        restart = Mock(side_effect=[RuntimeError(), None])
        helper.install(self.root, self.folder, state, restart)
        self.assertEqual(restart.call_count, 2)
        self.assertEqual(self.manager.status()["state"], "error")
        self.assertEqual((self.root / "backend/main.py").read_bytes(), b"print(0)")
        self.assertEqual((self.root / "user_data/tavern.db").read_bytes(), b"untouched")

    async def test_channel_change_prevents_applying_and_tamper_rechecked(self):
        self.manager.configure(self.enabled)
        await self.manager.tick()
        self.manager.configure(DEFAULT_CONFIG["update_settings"])
        with self.assertRaises(updates.UpdateConflict):
            await self.manager.apply(self.app.state)
        self.manager.configure(self.enabled)
        (self.folder / package.ARCHIVE_NAME).write_bytes(b"changed")
        self.assertEqual((await self.manager.apply(self.app.state))["state"], "error")
        self.app.state.request_shutdown.assert_not_called()
        self.assertFalse((self.folder / package.ARCHIVE_NAME).exists())

    async def test_interruption_recovery_respects_the_live_process_lock(self):
        self.manager.configure(self.enabled)
        await self.manager.check()
        state = updates.read_object(self.folder / "state.json")
        state["state"] = "downloading"
        helper.write_state(self.folder, state)
        archive = self.folder / package.ARCHIVE_NAME
        archive.write_bytes(b"partial")
        with helper.exclusive(self.folder):
            second = updates.UpdateManager(self.rt, self.enabled, self.root)
            self.assertEqual(second.status()["state"], "downloading")
            self.assertTrue(archive.exists())
        recovered = updates.UpdateManager(self.rt, self.enabled, self.root)
        self.assertEqual(recovered.status()["state"], "error")
        self.assertFalse(archive.exists())

    async def test_new_activity_during_handoff_cancels_restart(self):
        self.manager.configure(self.enabled)
        await self.manager.tick()
        self.rt.db = TavernDB(self.profile / "tavern.db")
        with patch.object(updates, "_launch") as launch:
            self.idle.side_effect = [True, True, False]
            with self.assertRaisesRegex(updates.UpdateConflict, "新任务"):
                await self.manager.apply(self.app.state)
            launch.return_value.write.assert_not_called()
        self.assertEqual(self.manager.status()["state"], "ready")
        self.app.state.request_shutdown.assert_not_called()

    async def test_release_redirects_cannot_select_an_untrusted_host(self):
        def redirect(request):
            self.requests.append(request.url)
            return httpx.Response(302, headers={"Location": "https://example.invalid/"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
            with self.assertRaisesRegex(releases.ReleaseError, "地址"):
                await releases.discover(self.repo, "stable", "v0.1.0", lambda: None, client)
        self.assertEqual(len(self.requests), 1)

    async def test_desktop_shutdown_checks_replacement_identity(self):
        from tools.desktop_app import DesktopAppController, APP_ROOT

        ctrl = DesktopAppController(18790, self.profile, [])
        ctrl.post = Mock(return_value={"ok": True})
        ctrl.get_json = Mock(return_value={"instance_id": "another-app"})
        ctrl._shutdown_replacement()
        ctrl.post.assert_not_called()
        ctrl.get_json.return_value = {"instance_id": updates.instance_id(APP_ROOT, self.profile)}
        ctrl._shutdown_replacement()
        ctrl.post.assert_called_once_with("/api/system/shutdown", token=ctrl.shutdown_token)

    async def test_github_proxy_resolution_and_error_message(self):
        self.assertEqual(
            releases._parse_windows_proxy_server("127.0.0.1:7897"),
            {"http": "127.0.0.1:7897", "https": "127.0.0.1:7897"},
        )
        self.assertEqual(
            releases._parse_windows_proxy_server("http=127.0.0.1:7897;https=127.0.0.1:7897;socks=127.0.0.1:7898;"),
            {"http": "127.0.0.1:7897", "https": "127.0.0.1:7897", "socks": "socks4://127.0.0.1:7898"},
        )
        # Loopback NO_PROXY (set by local offline voice runtime) must not mask OS system proxy.
        with patch.object(releases.urllib.request, "getproxies_environment",
                          return_value={"no": "127.0.0.1,localhost,::1"}), \
                patch.object(releases, "_system_proxies", return_value={"https": "127.0.0.1:7897"}):
            self.assertEqual(releases.resolve_github_proxy(), "http://127.0.0.1:7897")
        # Explicit GitHub NO_PROXY bypasses both env and system proxy.
        with patch.object(releases.urllib.request, "getproxies_environment",
                          return_value={"no": "github.com", "https": "http://127.0.0.1:8888"}), \
                patch.object(releases, "_system_proxies", return_value={"https": "127.0.0.1:7897"}):
            self.assertIsNone(releases.resolve_github_proxy())
        # Env proxy overrides system proxy without querying OS settings.
        with patch.object(releases.urllib.request, "getproxies_environment",
                          return_value={"https": "http://127.0.0.1:8888"}), \
                patch.object(releases, "_system_proxies") as sys_proxy:
            self.assertEqual(releases.resolve_github_proxy(), "http://127.0.0.1:8888")
            sys_proxy.assert_not_called()
        # SOCKS-only proxy without socksio must not raise ImportError.
        real_client = self.client_patch.temp_original
        with patch.object(releases, "find_spec", return_value=None), \
                patch.object(releases.urllib.request, "getproxies_environment",
                             return_value={"all": "socks5://127.0.0.1:7898"}), \
                patch.object(releases, "_system_proxies", return_value={}):
            self.assertIsNone(releases.resolve_github_proxy())
            async with real_client() as client:
                self.assertFalse(client._trust_env)
        # Resolved HTTP proxy is passed directly into AsyncClient with trust_env kept False.
        with patch.object(releases, "resolve_github_proxy", return_value="http://127.0.0.1:7897"):
            async with real_client() as client:
                self.assertFalse(client._trust_env)
                transport = client._transport_for_url(httpx.URL("https://api.github.com"))
                self.assertIn("AsyncHTTPProxy", repr(transport._pool))
        # ProxyError yields a clear message pointing users to their proxy settings.
        self.manager.configure(self.enabled)
        self.reply = httpx.ProxyError("proxy refused")
        result = await self.manager.check()
        self.assertIn("代理", result["message"])
