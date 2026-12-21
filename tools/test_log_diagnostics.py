"""Task 5 diagnostics contracts, using synthetic credentials and isolated log roots."""
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import log_diagnostics as diag
from backend.core import logging_setup
from backend.core.security import redact_text
from backend.routes.logs import router


class LogDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.logs = self.base / "data" / "logs"
        self.runtime = self.base / ".runtime" / "voice" / "logs"
        self.unity = self.base / "profile/AppData/LocalLow/YTavern/YousaStage"
        for directory in (self.logs, self.runtime, self.unity):
            directory.mkdir(parents=True)
        self.enterContext(patch.object(diag, "LOGS_DIR", self.logs))
        self.enterContext(patch.object(diag, "APP_ROOT", self.base))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.base / "profile/AppData/Local")))
        self.logger = logging.Logger("test.frontend")
        handler = logging_setup.rotating_log_handler(self.logs / "frontend-errors.log")
        self.addCleanup(handler.close)
        self.logger.addHandler(handler)
        self.enterContext(patch.object(diag, "client_logger", self.logger))
        self.enterContext(patch.object(diag, "_client_reports", diag.deque()))
        self.app = FastAPI(version="1.2.3")
        self.app.include_router(router)
        self.client = self.enterContext(TestClient(self.app, base_url="http://127.0.0.1",
                                                   client=("127.0.0.1", 1245)))
        self.key = "sk-" + "synthetic123456"
        self.home = "C:" + "/Users/" + "示例 Alice_1"


    def test_performance_cpu_delta_is_shared_and_resets_after_inactivity(self):
        from backend.core import performance
        monitor = performance.PerformanceMonitor()
        with patch.object(performance, "_cpu_totals", side_effect=[(50, 100), (65, 140), (100, 250)]), \
             patch.object(performance, "_memory", return_value=None), \
             patch.object(performance, "_gpu_readings", return_value=[]) as gpu, \
             patch.object(performance, "time") as clock:
            clock.monotonic.side_effect = [100, 100.3, 104, 130]
            clock.time.return_value = 1000
            first = monitor.sample()
            self.assertIsNone(first["cpu_percent"])
            self.assertIs(first, monitor.sample())
            self.assertEqual(monitor.sample()["cpu_percent"], 62.5)
            self.assertIsNone(monitor.sample()["cpu_percent"])
            self.assertEqual(gpu.call_count, 3)

    def test_performance_gpu_partial_readings_and_driver_absence(self):
        from backend.core import performance
        rows = "GPU A, 41, 256, 1024\nGPU B, [N/A], 10, 100\nGPU C, 0, N/A, N/A\n"
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, rows)):
            cards = performance._gpu_readings()
        self.assertEqual(cards[0], {"name": "GPU A", "percent": 41, "memory": {"used_bytes": 256 << 20, "total_bytes": 1024 << 20}})
        self.assertIsNone(cards[1]["percent"])
        self.assertIsNone(cards[2]["memory"])
        with patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(performance._gpu_readings(), [])

    def test_performance_endpoint_is_local_and_not_cached_by_browser(self):
        with patch("backend.routes.logs._monitor.sample", return_value={"cpu_percent": 21}):
            reply = self.client.get("/api/logs/performance")
            self.assertEqual(reply.json(), {"cpu_percent": 21})
            self.assertEqual(reply.headers["cache-control"], "no-store")
            foreign = self.client.get("/api/logs/performance", headers={"origin": "https://example.org"})
            self.assertEqual(foreign.status_code, 403)

    def test_child_output_rotates_while_running_and_masks_spoken_text(self):
        from backend.core.process_log import redirected_output
        path = self.logs / "server-7421.log"
        sentence = "TEST-SPOKEN-LINE"
        with redirected_output(path, max_bytes=256):
            for index in range(70):
                os.write(2, f"{index:04} ordinary diagnostic line with ample characters\n".encode())
            os.write(1, f"WARNING synthesis text {sentence} too short than prompt text REFERENCE\nsecond-voice-line\n".encode())
        files = list(path.parent.glob(path.name + "*"))
        self.assertEqual(len(files), 4)
        self.assertTrue(all(file.stat().st_size <= 256 for file in files))
        text = path.read_text(encoding="utf-8")
        self.assertIn("[REDACTED]", text)
        self.assertNotIn(sentence, text)
        self.assertNotIn("REFERENCE", text)
        self.assertNotIn("second-voice-line", text)

    def test_redaction_across_headers_json_and_tracebacks(self):
        sample = "test-value" + "12345"
        bearer = "Bearer " + sample
        session_pair = f"sid={sample}"
        fields = {"api_key": sample, "token": sample, "x-api-key": sample,
                  "Authorization": bearer, "Cookie": session_pair}
        raw = "\n".join([json.dumps(fields), f"Authorization: Bearer {sample}",
                         f"x-api-key: {sample}", f"api_key={sample}", "?key=" + sample,
                         "=".join(("SESSDATA", sample)), self.key, "ghp_" + sample.replace("-", ""),
                         "AIza" + sample, self.home + "/test", self.home.replace("/", "\\") + "\\x",
                         json.dumps(self.home.replace("/", "\\") + "\\x", ensure_ascii=False),
                         "/home/" + "sample user/path", "/Users/" + "sample user/path",
                         "%USERPROFILE%/work"])
        clean = redact_text(raw)
        for secret in (sample, sample.replace("-", ""), self.key, "示例", "Alice_1", "sample user", "%USERPROFILE%"):
            self.assertNotIn(secret, clean)
        self.assertGreaterEqual(clean.count("<USER_HOME>"), 6)
        self.assertEqual(clean, redact_text(clean))
        for raw in (json.dumps(json.dumps(fields)), 'api_key="' + sample,
                    "log " + bearer, f"failed (text={sample!r})"):
            self.assertNotIn(sample, redact_text(raw))

    def test_cleanup_age_budget_and_locked_file(self):
        now = time.time()
        files = {}
        for name, age in (("old.log", 16), ("locked.log", 15), ("tavern.log.1", 5),
                          ("server-123.log", 1), ("ignore.db", 20)):
            file = self.logs / name
            file.write_bytes(b"x" * 10)
            os.utime(file, (now - age * 86400,) * 2)
            files[name] = file
        unlink = Path.unlink

        def locked(path, **kw):
            if path.name == "locked.log":
                raise PermissionError()
            return unlink(path, **kw)

        with patch.object(Path, "unlink", locked):
            self.assertEqual(logging_setup.cleanup_old_logs(self.logs, max_total_bytes=20), 2)
        self.assertEqual({n for n, p in files.items() if p.exists()}, {"locked.log", "server-123.log", "ignore.db"})

    def populate(self):
        for directory, name in [(self.logs, n) for n in (
            "desktop-shell.log", "frontend-errors.log.1", "tavern.log", "server-1234.log",
            "yousa_stage_player.log", "gsv-launcher-12.log", "gsv-worker-12.log", "backend-worker-23.log"
        )] + [(self.runtime, "backend-worker-45.log"), (self.unity, "Player.log"), (self.unity, "Player-prev.log")]:
            (directory / name).write_text(f"[INFO] start\n[WARNING] retry\n[ERROR] failure {self.key} {self.home}/x {name}\n",
                                          encoding="utf-8")

    def test_cleanup_keeps_active_logger_and_counts_its_bytes(self):
        self.logger.error("active writer")
        path = self.logs / "frontend-errors.log"
        os.utime(path, (time.time() - 20 * 86400,) * 2)
        rotated = self.logs / "tavern.log.1"
        rotated.write_text("older backup", encoding="utf-8")
        with patch.object(logging_setup, "client_logger", self.logger):
            self.assertEqual(logging_setup.cleanup_old_logs(self.logs, max_total_bytes=1), 1)
        self.assertTrue(path.is_file())
        self.assertFalse(rotated.exists())

    def test_six_sources_counts_and_safe_health(self):
        self.populate()
        self.app.state.unity_stage = SimpleNamespace(stats=lambda: {
            "running": True, "ready": True, "quality_preset": "eco30", "player_stats": {"fps": 23.5},
            "error": self.home, "viewport": {"width": 1280, "height": 720}})
        result = self.client.get("/api/logs/sources").json()
        counts = {s["id"]: s["file_count"] for s in result["sources"]}
        self.assertEqual(counts, {"desktop": 1, "frontend": 1, "backend": 2, "stage": 1,
                                  "voice_gsv": 2, "voice_cosyvoice": 1})
        for s in result["sources"]:
            self.assertTrue(s["exists"] and s["total_bytes"] and s["last_updated"] and s["recent_errors"])
        self.assertEqual(result["services"]["stage"]["fps"], 23.5)
        self.assertNotIn(self.home, json.dumps(result, ensure_ascii=False))

    def test_filtered_tail_pagination_and_source_validation(self):
        self.populate()
        (self.logs / "backend-worker-24.log").write_text("[ERROR] failure second process\n", encoding="utf-8")
        params = {"source": "voice_cosyvoice", "level": "WARN", "keyword": "FAILURE", "limit": 1}
        url = "/api/logs/entries"
        entry = self.client.get(url, params=params).json()["entries"][0]
        self.assertEqual((entry["level"], entry["source"]), ("ERROR", "voice_cosyvoice"))
        self.assertNotIn(self.key, entry["message"])
        self.assertNotIn("Alice_1", entry["message"])
        page = self.client.get(url, params={**params, "offset": 1}).json()["entries"]
        self.assertEqual(len(page), 1)
        self.assertNotEqual(page[0]["message"], entry["message"])
        for source in ("../../tavern.db", "system", str(self.logs)):
            self.assertEqual(self.client.get(url, params={"source": source}).status_code, 400)

    def test_only_new_bytes_in_current_profile_by_default_even_when_logs_rotate(self):
        path = self.logs / "tavern.log"
        path.write_text("[ERROR] old-session-sentinel\n", encoding="utf-8")
        (self.unity / "Player.log").write_text("[ERROR] system-profile-sentinel\n", encoding="utf-8")
        (self.runtime / "backend-worker-99.log").write_text("[ERROR] shared-voice-sentinel\n", encoding="utf-8")
        with patch.object(diag, "_START_SIZES", diag._start_sizes()):
            with path.open("a", encoding="utf-8") as out:
                out.write("[ERROR] current-session-sentinel " + self.key + "\n")
            path.rename(self.logs / "tavern.log.1")
            for history in (False, True):
                params = {"history":"true"} if history else {}
                rows = self.client.get("/api/logs/entries", params=params)
                self.assertEqual(rows.headers["cache-control"], "no-store")
                zip_data = self.client.post("/api/logs/export", params=params)
                with zipfile.ZipFile(io.BytesIO(zip_data.content)) as archive:
                    bundle = "\n".join(archive.read(n).decode() for n in archive.namelist())
                for content in (rows.text, bundle):
                    self.assertIn("current-session-sentinel", content)
                    self.assertEqual("old-session-sentinel" in content, history)
                    self.assertNotIn("system-profile-sentinel", content)
                    self.assertNotIn("shared-voice-sentinel", content)
                    self.assertNotIn(self.key, content)

    def test_client_limits_redaction_and_single_line_output(self):
        url = "/api/logs/client"
        entry = {"module": "stage", "level": "ERROR", "message": self.key + "\n" + self.home + "/x",
                 "detail": "\x00stack\r\n" + "x" * 5200}
        self.assertEqual(self.client.post(url, json=entry).json(), {"ok": True})
        data = (self.logs / "frontend-errors.log").read_text(encoding="utf-8")
        self.assertIn("stack", data)
        self.assertEqual(len(data.splitlines()), 1)
        self.assertLess(len(data), 5000)
        for value in (self.key, "Alice_1", "\x00"):
            self.assertNotIn(value, data)
        self.assertEqual(self.client.post(url, json={"message": "x"*8192}).status_code, 413)
        for payload in ({"message": []}, {"message": "x", "path": "z"}, {"level": "INFO"}):
            self.assertEqual(self.client.post(url, json=payload).status_code, 422)
        for _ in range(diag.CLIENT_REPORT_LIMIT - 1):
            self.assertEqual(self.client.post(url, json={"message": "ok"}).status_code, 200)
        self.assertEqual(self.client.post(url, json={"message": "again"}).status_code, 429)

    def test_archive_only_contains_safe_bounded_members(self):
        self.populate()
        for name in ("config.json", "tavern.db", "chat.log", "weights.pt", "server-1.log.db"):
            (self.logs / name).write_bytes(b"private material")
        try:
            os.link(self.logs / "config.json", self.logs / "server-99.log")
        except OSError:
            pass
        (self.logs / "tavern.log").write_bytes(b"x" * 500000 + b"private partial line\n[INFO] good tail\n")
        (self.logs / "backend-worker-23.log").write_text(
            "[WARNING] synthesis text private material too short than prompt text spoken-reference\nsecond-voice-line\n", encoding="utf-8")
        entries = self.client.get("/api/logs/entries", params={"source": "voice_cosyvoice"}).json()["entries"]
        self.assertNotIn("spoken-reference", str(entries))
        (self.logs / "gsv-worker-12.log").write_text("[ERROR] failed (text='private material')", encoding="utf-8")
        (self.logs / "server-88.log").write_bytes(b"SQLite format 3\x00private material")
        for method in ("GET", "POST"):
            response = self.client.request(method, "/api/logs/export")
            self.assertEqual(response.headers["content-type"], "application/zip")
            self.assertIn("ytavern-diagnostics-", response.headers["content-disposition"])
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                self.assertEqual(set(archive.namelist()), {
                    *(f"logs/{s}.log" for s in ("backend", "frontend", "desktop", "stage", "voice_gsv", "voice_cosyvoice")),
                    "diagnostics_summary.json", "environment_summary.json"})
                combined = b"\n".join(archive.read(n) for n in archive.namelist()).decode()
                for value in (self.key, "sk-", self.home, "private material", "private partial line", "spoken-reference", "second-voice-line", "Alice_1"):
                    self.assertNotIn(value, combined)
                self.assertIn("good tail", combined)
                self.assertIn("services", json.loads(archive.read("diagnostics_summary.json")))

    def test_loopback_and_origin_required(self):
        for url in ("sources", "entries", "export", "client"):
            response = self.client.request("POST" if url == "client" else "GET", "/api/logs/" + url,
                                           headers={"Origin": "https://example.org"})
            self.assertEqual(response.status_code, 403)
        with TestClient(self.app, base_url="http://127.0.0.1", client=("192.0.2.1", 1234)) as remote:
            self.assertEqual(remote.get("/api/logs/sources").status_code, 403)

    def test_real_app_startup_cleans_once_and_writes_redacted_tracebacks(self):
        old = self.logs / "server-99.log"
        old.touch()
        os.utime(old, (time.time() - 16 * 86400,) * 2)
        script = """
from backend.main import app
from backend.core.logging_setup import get_logger
from fastapi.testclient import TestClient
import os
from pathlib import Path
with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 4321)) as c:
    r = c.post('/api/logs/client', json={'message': 'from installed router'})
    assert r.status_code == 200, r.text
    assert 'from installed router' in c.get('/api/logs/entries?source=frontend').text
    try:
        raise ValueError(os.environ['TEST_DIAG_VALUE'])
    except ValueError:
        get_logger('startup-test').exception('traceback sample')
    old = Path(os.environ['YTAVERN_USER_DATA']) / 'logs/server-99.log'
    assert not old.exists()
    old.touch()
    os.utime(old, (1_000_000_000,) * 2)
    get_logger('already-initialized')
    assert old.exists()
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], env={
            **os.environ, "YTAVERN_USER_DATA": str(self.logs.parent), "YTAVERN_SKIP_TTS": "1",
            "TEST_DIAG_VALUE": self.key}, capture_output=True, text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = (self.logs / "tavern.log").read_text(encoding="utf-8")
        self.assertIn("Traceback", data)
        self.assertNotIn(self.key, data + result.stderr)
