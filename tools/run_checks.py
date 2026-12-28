"""Inventory and execute repository checks with only the Python standard library."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TIERS = ("quick", "core", "integration", "all")
QUICK = {
    "tools/test_run_checks.py", "tools/test_shutdown_lifecycle.py",
    "tools/test_turn_epoch_guard.py", "tools/stage/test_stage_protocol.py",
}
LIVE = "tools/test_e2e_heartbeat.py"
LIVE_MARKER = ".ytavern-test-profile"
STAGE = "tools/stage/test_stage_motion_smoke.py"
SCRIPTS = {
    LIVE, STAGE, "tools/test_api_smoke.py", "tools/test_sprint_r_stage_a.py",
    "tools/test_stage_b.py", "tools/test_tts_transition.py", "tools/test_v3_features.py",
    "tools/test_voice_breathing.py",
}
VOICE = {
    "tools/test_stage_b.py", "tools/voice/test_cosyvoice3_lora_wiring.py",
    "tools/voice/test_lora_training_pipeline.py", "tools/voice/test_lora_utils.py",
}
INTEGRATION = SCRIPTS | VOICE | {
    "tools/test_demucs_installer.py", "tools/test_lyrics_pipeline.py",
    "tools/test_remote_api_and_stage.py", "tools/test_remote_runtime.py",
    "tools/stage/test_installed_stage_assets.py", "tools/stage/test_unity_stage_process.py",
}
IGNORE = {"node_modules", "__pycache__", "venv", "dist", "build", "frontend_dist",
          "user_data", "output", "release-assets", "Library", "Temp"}
NODE = {".mjs", ".js", ".cjs", ".ts", ".mts", ".cts", ".tsx", ".jsx"}
TEST_NAME = re.compile(r"^(?:test(?:[_.-].*)?|.*[_.-](?:test|spec))$", re.I)


@dataclass(frozen=True)
class Check:
    path: str
    tier: str
    kind: str


def discover(root: Path) -> list[str]:
    """Audit beyond the known suite roots, including newly added test folders."""
    paths = []

    def fail(error):
        raise error

    for directory, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = [d for d in dirs if d not in IGNORE and not d.startswith(".")
                   and not (Path(directory) / d).is_symlink()]
        for filename in files:
            path = Path(filename)
            if path.suffix not in NODE and path.suffix != ".py":
                continue
            relative = (Path(directory) / filename).relative_to(root)
            if TEST_NAME.fullmatch(path.stem) or (
                path.suffix in NODE and relative.parent.as_posix() == "frontend/tests"
            ):
                paths.append(relative.as_posix())
    return sorted(paths)


def classify(path: str) -> Check | None:
    if path.endswith(".py") and path.startswith("tools/"):
        tier = "quick" if path in QUICK else "integration" if path in INTEGRATION else "core"
        return Check(path, tier, "script" if path in SCRIPTS else "unittest")
    if Path(path).suffix in NODE and path.startswith(("frontend/tests/", "tools/stage/")):
        return Check(path, "integration" if path.startswith("frontend/") else "core", "node")
    return None


def inventory(root: Path) -> tuple[list[Check], list[str]]:
    found = discover(root)
    checks = [check for path in found if (check := classify(path)) is not None]
    covered = {check.path for check in checks if check.tier in TIERS[:-1]}
    return checks, sorted(set(found) - covered)


# Embedded voice Python ignores PYTHONPATH. A missing unittest suite must fail,
# otherwise a new standalone test could silently pass with zero tests.
_UNIT = """import sys, unittest
sys.path.insert(0, '.')
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv.pop())
if not suite.countTestCases():
    sys.exit('No unittest cases found; register standalone scripts in SCRIPTS')
sys.exit(not unittest.TextTestRunner().run(suite).wasSuccessful())
"""
_SCRIPT = """import runpy, sys
sys.path.insert(0, '.')
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def command(check: Check, root: Path) -> list[str]:
    if check.kind == "node":
        return ["node", "--test", check.path]
    python = str(root / ".runtime/voice/python/python.exe") if check.path in VOICE else sys.executable
    args = [python, "-B", "-X", "utf8", "-c"]
    if check.kind == "script":
        return [*args, _SCRIPT, check.path]
    return [*args, _UNIT, check.path[:-3].replace("/", ".")]


def isolated_live_profile(root: Path, live_data: Path | None) -> bool:
    if live_data is None:
        return False
    candidate = live_data.resolve()
    roots = {root.resolve(), ROOT.resolve()}
    if os.environ.get("YTAVERN_ROOT"):
        roots.add(Path(os.environ["YTAVERN_ROOT"]).resolve())
    protected = {(base / "user_data").resolve() for base in roots}
    for key in ("YTAVERN_USER_DATA", "YOUSATAVERN_USER_DATA", "USER_DATA_DIR", "YTAVERN_DATA_DIR"):
        value = os.environ.get(key, "").strip()
        if value:
            protected.update((base / value).resolve() for base in roots | {Path.cwd()})
    if any(candidate.is_relative_to(path) or path.is_relative_to(candidate) for path in protected):
        return False
    marker = candidate / LIVE_MARKER
    return candidate.is_dir() and marker.is_file() and not marker.is_symlink()


def run(check: Check, root: Path, live_data: Path | None) -> bool:
    print(f"[{check.tier}] {check.path}", flush=True)
    if check.path == LIVE and not isolated_live_profile(root, live_data):
        print(f"BLOCKED: --live-data must be a separate test profile containing {LIVE_MARKER}.")
        return False
    if check.path == STAGE:
        if os.name != "nt" or subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "if (Get-Process -Name YousaStage -ErrorAction SilentlyContinue) { exit 1 }"],
            cwd=root, timeout=15,
        ).returncode:
            print("BLOCKED: stage smoke requires an idle Windows player.")
            return False
    with tempfile.TemporaryDirectory(prefix="ytavern-check-") as tmp:
        data = str(live_data.resolve()) if check.path == LIVE else tmp
        env = dict(os.environ, PYTHONPATH=str(root), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
                   YTAVERN_USER_DATA=data, YTAVERN_DATA_DIR=data, USER_DATA_DIR=data)
        env.pop("YTAVERN_ROOT", None)
        env.pop("YOUSATAVERN_USER_DATA", None)
        return subprocess.run(command(check, root), cwd=root, env=env).returncode == 0


def main(argv=None, *, root=ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tier", choices=TIERS, help="default quick, or all when listing")
    parser.add_argument("--list", action="store_true", help="show check files without executing them")
    parser.add_argument("--audit-coverage", action="store_true", help="fail for unassigned test files")
    parser.add_argument("--live-data", type=Path, help=f"separate live API profile containing {LIVE_MARKER}")
    args = parser.parse_args(argv)
    if args.live_data is not None and not isolated_live_profile(root, args.live_data):
        print(f"BLOCKED: --live-data must be a separate test profile containing {LIVE_MARKER}.", file=sys.stderr)
        return 1
    checks, gaps = inventory(root)
    missing = QUICK.difference(c.path for c in checks)
    if missing:
        for path in sorted(missing):
            print(f"MISSING quick {path}", file=sys.stderr)
        return 1
    tier = args.tier or ("all" if args.list or args.audit_coverage else "quick")
    selected = [c for c in checks if tier == "all" or c.tier == tier]
    if args.list:
        for check in selected:
            print(f"{check.tier:12} {check.kind:9} {check.path}")
    if args.audit_coverage or args.list or gaps:
        counts = Counter(c.kind for c in checks)
        print(f"Inventory: Python={counts['unittest'] + counts['script']} Node={counts['node']} "
              f"unassigned={len(gaps)} selected={len(selected)}")
        for path in gaps:
            print(f"UNASSIGNED {path}")
        if gaps or args.audit_coverage or args.list:
            return int(bool(gaps) or not checks)
    if not selected:
        print("No checks selected.", file=sys.stderr)
        return 1
    failures = []
    for check in selected:
        try:
            passed = run(check, root, args.live_data)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Cannot run {check.path} ({type(exc).__name__})", file=sys.stderr)
            passed = False
        if not passed:
            failures.append(check.path)
    print(f"Files: {len(selected)} passed={len(selected) - len(failures)} failed={len(failures)}")
    for path in failures:
        print(f"FAILED {path}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
