import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import process_tree
from backend.routes import songs
from backend.services import demucs_installer
from tools.songs.prepare_demucs import _lock_install, python_exe


class InstallerTests(unittest.TestCase):
    def test_failed_job_close_keeps_handle_for_retry(self):
        child = process_tree.GatedProcess(Mock(pid=123))
        child._job = object()
        job = child._job
        with (patch.object(process_tree.ctypes, "windll", create=True) as dll,
              patch.object(process_tree.ctypes, "WinError", create=True, return_value=OSError()),
              self.assertLogs(process_tree._LOG, level="ERROR")):
            close = dll.kernel32.CloseHandle
            close.side_effect = [False, True]
            with self.assertRaises(OSError):
                child.close()
            self.assertIs(child._job, job)
            self.assertFalse(child._closed)
            dll.kernel32.TerminateJobObject.assert_called_once_with(job, 1)
            child.close()
            self.assertEqual(close.call_count, 2)
            close.assert_called_with(job)
            self.assertIsNone(child._job)
            self.assertTrue(child._closed)

    def test_reader_timeout_closes_raw_pipe_and_retries_join(self):
        child = process_tree.GatedProcess(Mock(pid=123))
        child.process.poll.return_value = 0
        child._reader = Mock()
        child._reader.is_alive.side_effect = [True, True, False]
        with (patch.object(process_tree, "kill_process_tree"),
              self.assertLogs(process_tree._LOG, level="WARNING")):
            with self.assertRaises(TimeoutError):
                child.close()
            child.process.stdout.raw.close.assert_called_once()
            self.assertEqual(child._reader.join.call_count, 2)
            self.assertFalse(child._closed)
            child.close()
            self.assertTrue(child._closed)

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

    def test_registration_failure_never_releases_gate(self):
        marker = self.root / "ran"
        self.script.write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()", encoding="utf-8")
        with (patch.object(process_tree, "own_windows_tree", side_effect=OSError("private")),
              self.assertLogs(demucs_installer.__name__, level="ERROR") as logged):
            self.assertEqual(self.manager.start()["state"], "failed")
        self.assertFalse(marker.exists())
        self.assertNotIn("private", str(logged.output))

    def test_shared_gate_drains_large_pipe_and_close_is_idempotent(self):
        log = self.root / "child.log"
        self.script.write_text("import sys\nfor _ in range(2000): print('x' * 256)\n"
                               "print('finished', file=sys.stderr)\n", encoding="utf-8")
        child = process_tree.GatedProcess.start(self.script, [], cwd=self.root, env=None, log_path=log)
        self.addCleanup(child.close)
        self.wait(lambda: child.poll() is not None)
        self.assertEqual(child.poll(), 0)
        self.assertTrue(log.read_bytes().endswith(b"finished\n"))
        self.assertFalse(child._reader.is_alive())
        child.close()

    def test_tree_kill_escalates_with_bounded_wait_and_safe_diagnostics(self):
        child = Mock(pid=123, **{"poll.return_value": None})
        child.wait.side_effect = [subprocess.TimeoutExpired("private", 2), 0]
        with (patch.object(process_tree.subprocess, "run", side_effect=OSError("private")),
              patch.object(process_tree.os, "killpg", create=True, side_effect=OSError("private")),
              self.assertLogs(process_tree._LOG, level="WARNING") as logs):
            process_tree.kill_process_tree(child, None)
        child.kill.assert_called_once()
        self.assertEqual([c.kwargs["timeout"] for c in child.wait.call_args_list], [2, 2])
        self.assertNotIn("private", str(logs.output))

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
        from unittest.mock import Mock, patch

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

    def test_roformer_and_dereverb_pad_short_inputs_and_trim_every_output_at_its_own_rate(self):
        from types import SimpleNamespace
        import numpy as np
        import soundfile as sf
        from tools.songs.separate_vocals import _RoFormerBackend, _DereverbBackend

        source = self.root / "short.wav"
        voice = self.root / "vocals.flac"
        music = self.root / "instrumental.flac"
        model = SimpleNamespace(sample_rate=16000, is_roformer=True, model_data_cfgdict=SimpleNamespace(
            audio=SimpleNamespace(hop_length=160, sample_rate=16000), inference=SimpleNamespace(dim_t=201)))

        for backend_type in (_RoFormerBackend, _DereverbBackend):
            backend = object.__new__(backend_type)
            for frames in (8003, 16000, 20000):
                with self.subTest(worker=backend_type.__name__, frames=frames):
                    sf.write(source, np.full(frames, .25, dtype="float32"), 8000)
                    saved = source.read_bytes()

                    def separate(path):
                        data, sr = sf.read(path, dtype="float32")
                        self.assertGreaterEqual(len(data) / sr, 2)
                        self.assertEqual(Path(path) == source, frames >= 16000)
                        if frames < 16000:
                            self.assertTrue(np.all(data[frames:] == 0))
                        names = (["(Vocals).flac", "(Instrumental).flac"] if backend_type is _RoFormerBackend
                                 else ["(NoReverb).flac"])
                        for name in names:
                            sf.write(Path(model.output_dir) / name, np.repeat(data, 2), 16000)
                        return names

                    backend.separator = SimpleNamespace(model_instance=model, separate=separate)
                    backend.run(source, voice, music if backend_type is _RoFormerBackend else None, lambda _: None)
                    for track in ([voice, music] if backend_type is _RoFormerBackend else [voice]):
                        self.assertEqual(sf.info(track).frames, frames * 2)
                        self.assertEqual(sf.info(track).samplerate, 16000)
                    self.assertEqual(source.read_bytes(), saved)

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
