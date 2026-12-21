import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routes import songs
from backend.services import demucs_installer
from tools.songs.prepare_demucs import _lock_install, python_exe


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.root / "runtime"
        self.script = self.root / "prepare.py"
        self.enterContext(patch.object(demucs_installer, "SETUP_SCRIPT", self.script))
        self.manager = demucs_installer.DemucsInstaller(self.runtime)
        self.addCleanup(self.manager.close)
        self.app = FastAPI()
        self.app.include_router(songs.router)
        self.app.state.song_installer = self.manager
        self.client = self.enterContext(TestClient(self.app, base_url="http://localhost:8000", client=("127.0.0.1", 1234)))
        self.url = "/api/songs/separation/install"
        self.headers = {"X-Tavern-Install": "1", "Origin": "http://localhost:8000"}

    def wait(self, condition):
        end = time.monotonic() + 5
        while not condition() and time.monotonic() < end:
            time.sleep(.02)
        self.assertTrue(condition())

    def test_only_explicit_local_post_downloads_and_retries_one_fixed_installer(self):
        self.assertEqual(self.client.get(self.url, headers=self.headers).json()["state"], "idle")
        self.assertFalse(self.runtime.exists())
        for extra in ({"Origin": "https://localhost:8000"}, {"Origin": "http://elsewhere.test"},
                      {"X-Tavern-Install": ""}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.client.post(self.url, headers=self.headers | extra).status_code, 403)
        with TestClient(self.app, base_url="http://localhost:8000", client=("192.0.2.1", 2345)) as remote:
            self.assertEqual(remote.post(self.url, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.post(self.url, headers=self.headers, json={"command": "other"}).status_code, 422)
        self.assertFalse(self.runtime.exists())
        exe = python_exe(self.runtime)
        self.script.write_text(f'''from pathlib import Path
import sys, time
root = Path({str(self.root)!r})
with (root / "runs").open("a") as f:
    f.write("run\\n")
time.sleep(.2)
if not (root / "retry").exists():
    sys.exit(1)
exe = Path({str(exe)!r})
exe.parent.mkdir(parents=True, exist_ok=True)
exe.touch()
(root / "runtime/ready").touch()
''', encoding="utf-8")
        for _ in range(2):
            self.assertEqual(self.client.post(self.url, headers=self.headers).json()["state"], "running")
        def state():
            return self.client.get(self.url, headers=self.headers).json()["state"]
        self.wait(lambda: state() == "failed")
        (self.root / "retry").touch()
        self.assertEqual(self.client.post(self.url, headers=self.headers).json()["state"], "running")
        self.wait(lambda: state() == "ready")
        self.assertEqual(self.client.post(self.url, headers=self.headers).json()["state"], "ready")
        self.assertEqual((self.root / "runs").read_text().splitlines(), ["run", "run"])

    def test_close_reaps_only_owned_installer_and_its_child(self):
        started, escaped = self.root / "started", self.root / "escaped"
        code = (f"from pathlib import Path; import time; Path({str(started)!r}).touch(); "
                f"time.sleep(.8); Path({str(escaped)!r}).touch()")
        self.script.write_text(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {code!r}])\n", encoding="utf-8")
        self.client.post(self.url, headers=self.headers).raise_for_status()
        self.wait(started.exists)
        self.manager.close()
        time.sleep(.85)
        self.assertFalse(escaped.exists())
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)

    def test_manual_install_and_other_servers_share_the_runtime_lock(self):
        self.runtime.mkdir()
        with (self.runtime / "install.lock").open("a+b") as manual:
            _lock_install(manual, wait=False)
            self.assertEqual(self.client.get(self.url, headers=self.headers).json()["state"], "running")
            self.assertEqual(self.client.post(self.url, headers=self.headers).json()["state"], "running")
            self.assertFalse((self.runtime / "install.log").exists())
        self.assertEqual(self.client.get(self.url, headers=self.headers).json()["state"], "idle")

    def test_windows_wait_lock_retries_past_contention_instead_of_deadlock(self):
        import errno
        import os
        from unittest.mock import patch

        if os.name != "nt":
            self.skipTest("Windows msvcrt locking only")
        self.runtime.mkdir(exist_ok=True)
        attempts = []
        def flaky_locking(_fd, mode, _nbytes):
            attempts.append(mode)
            if len(attempts) < 3:
                raise OSError(errno.EDEADLK, "Resource deadlock avoided")
        with (self.runtime / "install.lock").open("a+b") as fh:
            with patch("msvcrt.locking", side_effect=flaky_locking), patch("tools.songs.prepare_demucs.time.sleep"):
                _lock_install(fh, wait=True)
        self.assertEqual(len(attempts), 3)

    def test_legacy_htdemucs_ready_marker_reports_upgrade_available(self):
        from tools.songs.prepare_demucs import read_runtime_manifest

        exe = python_exe(self.runtime)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.touch()
        (self.runtime / "ready").write_text("htdemucs\ncpu\n", encoding="ascii")

        info = read_runtime_manifest(self.runtime)
        self.assertTrue(info["installed"])
        self.assertEqual(info["device"], "cpu")
        self.assertEqual(info["engines"], ["demucs"])
        self.assertTrue(info["upgrade_available"])

        status = self.manager.status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["engines"], ["demucs"])
        self.assertTrue(status["upgrade_available"])

    def test_installer_start_allows_upgrade_from_legacy_ready(self):
        exe = python_exe(self.runtime)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.touch()
        (self.runtime / "ready").write_text("htdemucs\ncpu\n", encoding="ascii")
        self.script.write_text(f'''import json
from pathlib import Path
rt = Path({str(self.runtime)!r})
(rt / "runtime_manifest.json").write_text(json.dumps({{
    "schema": 2, "device": "cuda", "engines": ["roformer", "demucs"],
    "roformer_model": "vocals_mel_band_roformer.ckpt", "lyrics_installed": False
}}), encoding="utf-8")
(rt / "ready").write_text("roformer\\ncuda\\n", encoding="ascii")
''', encoding="utf-8")

        # Default start without upgrade stays ready
        self.assertEqual(self.manager.start(upgrade=False)["state"], "ready")
        # Explicit upgrade runs installer and updates manifest
        started = self.manager.start(upgrade=True)
        self.assertIn(started["state"], ("running", "ready"))
        self.wait(lambda: not self.manager.status()["upgrade_available"] and self.manager.status()["state"] == "ready")
        final = self.manager.status()
        self.assertEqual(final["engines"], ["roformer", "demucs"])
        self.assertEqual(final["device"], "cuda")
        self.assertFalse(final["upgrade_available"])

    def test_separate_vocals_batch_stdio_protocol_reuses_model_once(self):
        import io
        import json
        from tools.songs import separate_vocals

        load_count = {"n": 0}
        class FakeBackend:
            model_name = "mel_band_roformer"
            def run(self, source: Path, vocals_out: Path, inst_out: Path, on_progress):
                on_progress(50)
                vocals_out.write_bytes(b"v")
                inst_out.write_bytes(b"i")
                on_progress(100)

        def fake_load(engine, device, models_dir):
            load_count["n"] += 1
            return FakeBackend()

        jobs = [
            {"id": "j1", "source": str(self.root / "a.wav"), "vocals_out": str(self.root / "v1.flac"), "instrumental_out": str(self.root / "i1.flac")},
            {"id": "j2", "source": str(self.root / "b.wav"), "vocals_out": str(self.root / "v2.flac"), "instrumental_out": str(self.root / "i2.flac")},
        ]
        stdin = io.StringIO("\n".join(json.dumps(j) for j in jobs) + "\n")
        stdout = io.StringIO()
        with patch.object(separate_vocals, "_load_backend", side_effect=fake_load):
            separate_vocals.run_batch_stdio("roformer", "cpu", self.runtime / "models", stdin=stdin, stdout=stdout)

        self.assertEqual(load_count["n"], 1)
        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        done_ids = [e["id"] for e in events if e.get("event") == "done"]
        self.assertEqual(done_ids, ["j1", "j2"])
        self.assertTrue((self.root / "v1.flac").is_file() and (self.root / "i2.flac").is_file())

    def test_separate_vocals_offline_hook_blocks_network(self):
        import subprocess
        import sys

        repo_root = str(Path(__file__).resolve().parents[1])
        script = (
            f"import socket, sys; sys.path.insert(0, {repo_root!r}); "
            "from tools.songs.separate_vocals import install_offline_hook; "
            "install_offline_hook(); socket.getaddrinfo('example.com', 80)"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("PermissionError", proc.stderr)

    def test_roformer_backend_classifies_model_named_outputs_and_updates_model_instance_dir(self):
        from tools.songs.separate_vocals import _RoFormerBackend

        backend = object.__new__(_RoFormerBackend)
        class FakeModelInstance:
            output_dir = str(self.root / "stale")
        class FakeSeparator:
            output_dir = str(self.root / "stale")
            model_instance = FakeModelInstance()
            def separate(self, _src, custom_output_names=None):
                out_dir = Path(self.model_instance.output_dir)
                v = out_dir / "track_(Vocals)_vocals_mel_band_roformer.flac"
                i = out_dir / "track_(Instrumental)_vocals_mel_band_roformer.flac"
                v.write_bytes(b"VOCAL-BYTES")
                i.write_bytes(b"INST-BYTES")
                return [v.name, i.name]

        backend.separator = FakeSeparator()
        v_out = self.root / "vocals.flac"
        i_out = self.root / "instrumental.flac"
        backend.run(self.root / "track.flac", v_out, i_out, lambda _p: None)
        self.assertEqual(v_out.read_bytes(), b"VOCAL-BYTES")
        self.assertEqual(i_out.read_bytes(), b"INST-BYTES")

    def test_batch_stdio_isolates_stray_library_prints_from_json_protocol(self):
        import io
        import json
        from tools.songs import separate_vocals

        class NoisyBackend:
            model_name = "mel_band_roformer"
            def run(self, source: Path, vocals_out: Path, inst_out: Path, on_progress):
                print("noisy library log that is not json!")
                vocals_out.write_bytes(b"v")
                inst_out.write_bytes(b"i")
                on_progress(100)

        job = {"id": "j1", "source": str(self.root / "a.wav"), "vocals_out": str(self.root / "v.flac"), "instrumental_out": str(self.root / "i.flac")}
        stdin = io.StringIO(json.dumps(job) + "\n")
        stdout = io.StringIO()
        with patch.object(separate_vocals, "_load_backend", return_value=NoisyBackend()):
            separate_vocals.run_batch_stdio("roformer", "cpu", self.runtime / "models", stdin=stdin, stdout=stdout)
        # Every single line on protocol stdout must be valid JSON
        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertTrue(any(e.get("event") == "done" and e.get("id") == "j1" for e in events))
