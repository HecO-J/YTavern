"""Tests for offline discovery, tier routing, isolation and exit codes."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import run_checks as checks


class CheckRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in checks.QUICK:
            self.add_file(name)
        for name in ("tools/test_run_checks.py", "tools/test_example.py", "tools/voice/test_lora_utils.py",
                     "tools/test_api_smoke.py", "frontend/tests/example.test.mjs",
                     "frontend/tests/test_legacy.mjs", "tools/stage/test_thing.mjs",
                     "node_modules/mod/test_skip.py", ".runtime/test_skip.py", "user_data/test_skip.py",
                     "frontend/tests/support/browser.mjs"):
            self.add_file(name)

    def add_file(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def invoke(self, *args):
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            status = checks.main(args, root=self.root)
        return status, log.getvalue()

    def test_tiers_partition_all_and_listing_and_audit_never_launch(self):
        with patch.object(checks.subprocess, "run") as launch:
            code, output = self.invoke("--list")
            self.assertEqual(code, 0)
            self.assertIn("Python=7 Node=3 unassigned=0 selected=10", output)
            self.assertNotIn("skip", output)
            self.assertNotIn("support", output)
            self.assertEqual(self.invoke("--audit-coverage")[0], 0)
            launch.assert_not_called()
        with patch.object(checks, "run", return_value=True) as run:
            for tier in ("quick", "core", "integration"):
                self.assertEqual(self.invoke("--tier", tier)[0], 0)
            partition = [c.args[0].path for c in run.call_args_list]
            self.assertEqual(len(set(partition)), 10)
            run.reset_mock()
            self.assertEqual(self.invoke("--tier", "all")[0], 0)
            self.assertCountEqual(partition, [c.args[0].path for c in run.call_args_list])

    def test_unknown_suite_is_reported_even_when_listing_a_subset(self):
        for name in ("backend/tests/test_new.py", "new/extra.spec.js", "tests/more_test.py"):
            self.add_file(name)
        code, output = self.invoke("--tier", "quick", "--audit-coverage")
        self.assertEqual(code, 1)
        self.assertIn("unassigned=3", output)
        self.assertIn("UNASSIGNED new/extra.spec.js", output)
        self.assertIn("UNASSIGNED backend/tests/test_new.py", output)

    def test_launch_errors_and_failures_are_aggregated(self):
        with patch.object(checks, "run", side_effect=[OSError("private"), False, True, True]):
            code, output = self.invoke("--tier", "integration")
        self.assertEqual(code, 1)
        self.assertIn("passed=2 failed=2", output)

    def test_isolated_child_data_is_removed_and_legacy_override_is_absent(self):
        with (patch.dict(os.environ, YOUSATAVERN_USER_DATA="old", YTAVERN_USER_DATA="daily"),
              patch.object(checks.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as launch):
            self.assertEqual(self.invoke()[0], 0)
            self.assertEqual(launch.call_count, len(checks.QUICK))
            env = launch.call_args.kwargs["env"]
            self.assertNotIn("YOUSATAVERN_USER_DATA", env)
            self.assertNotEqual(env["YTAVERN_USER_DATA"], "daily")
            self.assertFalse(Path(env["YTAVERN_USER_DATA"]).exists())
            self.assertEqual(os.environ["YTAVERN_USER_DATA"], "daily")

    def test_quick_fails_if_a_required_file_is_missing(self):
        (self.root / "tools/test_turn_epoch_guard.py").unlink()
        for args in ((), ("--audit-coverage",), ("--list",)):
            code, output = self.invoke(*args)
            self.assertEqual(code, 1)
            self.assertIn("MISSING quick tools/test_turn_epoch_guard.py", output)

    def test_live_marker_never_overrides_default_or_active_profiles(self):
        for folder in ("user_data", "custom", "custom/nested", "isolated"):
            self.add_file(folder + "/" + checks.LIVE_MARKER)
        with (patch.dict(os.environ, YTAVERN_USER_DATA="custom"),
              patch.object(checks.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as launch,
              redirect_stdout(io.StringIO())):
            live = checks.classify(checks.LIVE)
            for folder in ("user_data", "custom", "custom/nested", "tools"):
                self.assertFalse(checks.run(live, self.root, self.root / folder))
                self.assertEqual(self.invoke("--live-data", str(self.root / folder))[0], 1)
            launch.assert_not_called()
            self.assertTrue(checks.run(live, self.root, self.root / "isolated"))
            self.assertEqual(launch.call_args.kwargs["env"]["YTAVERN_USER_DATA"], str(self.root / "isolated"))

    def test_commands_use_real_node_script_and_embedded_python_entry_points(self):
        def command(path):
            return checks.command(checks.classify(path), self.root)

        self.assertEqual(command("frontend/tests/test_legacy.mjs"), ["node", "--test", "frontend/tests/test_legacy.mjs"])
        self.assertEqual(command("tools/test_api_smoke.py")[-1], "tools/test_api_smoke.py")
        self.assertEqual(command("tools/test_example.py")[0], sys.executable)
        self.assertEqual(command("tools/voice/test_lora_utils.py")[0],
                         str(self.root / ".runtime/voice/python/python.exe"))
        self.assertEqual(command("tools/voice/test_lora_utils.py")[-1], "tools.voice.test_lora_utils")

    def test_zero_unittest_cases_fail_and_live_test_never_uses_daily_data(self):
        (self.root / "tools/__init__.py").touch()
        result = subprocess.run(checks.command(checks.classify("tools/test_example.py"), self.root),
                                cwd=self.root, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"No unittest cases", result.stderr)
        with patch.object(checks.subprocess, "run") as launch, redirect_stdout(io.StringIO()):
            self.assertFalse(checks.run(checks.classify(checks.LIVE), self.root, None))
            launch.assert_not_called()
