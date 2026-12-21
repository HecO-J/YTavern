"""Exercise the release builder, standalone validator and rollback on a disposable installation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from backend.services import update_package as updates
from tools.build_update_package import build


REPO = "example/framework"
TAG = "v0.2.0-beta.3"
RECEIPT = ".runtime/asset-cache/installed/frontend_dist.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


class PackageTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.root = self.base / "app"
        self.archive = self.base / updates.ARCHIVE_NAME
        self.web = self.base / "frontend_dist.zip"
        self.web_files = {"index.html": b"new", "assets/ui.js": b"application"}
        with zipfile.ZipFile(self.web, "w") as target:
            for name, value in self.web_files.items():
                target.writestr(name, value)
        self.assets = {
            "version": 1, "tag": TAG, "release_repo": REPO,
            "bundles": [{"id": "frontend_dist", "target_dir": "frontend_dist",
                         "sha256": digest(self.web.read_bytes()), "files": list(self.web_files)}],
        }
        existing = {**self.assets, "tag": "v0.1.0"}
        self.source = {
            "assets_manifest.json": json.dumps(self.assets).encode(),
            "requirements-core.txt": b"demo\n",
            "tools/voice/requirements-win-cu121.txt": b"optional\n",
            "backend/main.py": b"print(1)",
            "backend/services/new.py": b"pass",
            "frontend/package.json": b"{}",
        }
        for name, data in self.source.items():
            if "requirements-" in name:
                write(self.root, name, data)
        write(self.root, "assets_manifest.json", json.dumps(existing).encode())
        write(self.root, "backend/main.py", b"print(0)")
        write(self.root, "frontend_dist/index.html", b"old")
        write(self.root, RECEIPT, b"{}")
        for name in ("user_data/tavern.db", "user_data/secrets.local.json", "data/settings.json",
                     "characters/custom/pack.json", ".venv/helper.py", ".runtime/voice/file"):
            write(self.root, name, b"untouched")
        self.before = snapshot(self.root)
        self.members = {**self.source, **{"frontend_dist/" + k: v for k, v in self.web_files.items()}}

    def package(self, tag=TAG):
        with zipfile.ZipFile(self.archive, "w") as target:
            for name, data in self.members.items():
                target.writestr(name, data)
        manifest = {"format": 1, "tag": tag, "release_repo": REPO, "sha256": digest(self.archive.read_bytes()),
                    "requirements": {k: digest(v) for k, v in self.source.items() if "requirements-" in k}}
        return self.root, self.archive, manifest, tag, REPO

    def test_audited_build_then_apply(self):
        export = self.base / "framework"
        hashes = {}
        for name, data in self.source.items():
            hashes[name] = digest(write(export, name, data).read_bytes())
        write(export, "backend/unlisted.py", b"ignored")
        audit = {"format": "open-framework-export-v1", "destination": str(export), "file_hashes": hashes,
                 "gates": {"size": "passed", "audit": "passed", "runtime": "passed"}}
        write(self.base, "framework.audit.json", json.dumps(audit).encode())
        output = self.base / "release"
        manifest = build(export, self.web, output)
        self.assertEqual(json.loads((output / updates.MANIFEST_NAME).read_bytes()), manifest)
        args = self.root, output / updates.ARCHIVE_NAME, manifest, TAG, REPO
        updates.verify_package(*args)
        self.assertEqual(snapshot(self.root), self.before)
        updates.apply_package(*args, lambda: self.assertEqual((self.root / "backend/main.py").read_bytes(), b"print(1)"))
        receipt = json.loads((self.root / RECEIPT).read_bytes())
        self.assertEqual(receipt["files"]["frontend_dist/index.html"], digest(b"new"))
        self.assertEqual(snapshot(self.root), {**self.before, **self.members, RECEIPT: (self.root / RECEIPT).read_bytes()})
        write(export, "backend/main.py", b"edited")
        with self.assertRaisesRegex(ValueError, "导出源码"):
            build(export, self.web, self.base / "second")

    def test_bad_sha_or_wrong_release_rejected_before_publish(self):
        args = self.package()
        with self.assertRaisesRegex(updates.PackageError, "仓库"):
            updates.verify_package(*args[:-1], "example/other")
        self.archive.write_bytes(self.archive.read_bytes() + b"changed")
        with self.assertRaisesRegex(updates.PackageError, "SHA256"):
            updates.apply_package(*args, self.fail)
        self.assertEqual(snapshot(self.root), self.before)

    def test_version_order_and_invalid_tags(self):
        key = updates.version_key
        self.assertLess(key("v0.1.0-beta.2"), key("v0.1.0-beta.10"))
        self.assertLess(key("v0.1.0-rc.10"), key("0.1.0"))
        self.assertEqual(key("0.1.0+build.7"), key("v0.1.0"))
        for invalid in ("0.1", "v01.1.0", "0.1.0-01", "v0.1.0-beta_2", "0.1.0-beta..1", "0.1.0#x"):
            self.assertIsNone(key(invalid))

    def test_changed_or_hidden_dependencies_require_manual_install(self):
        for path in ["requirements-core.txt", "requirements-added.txt", "tools/voice/requirements-win-cu121.txt"]:
            with self.subTest(path=path):
                self.members[path] = b"changed"
                with self.assertRaises(updates.ManualUpdate):
                    updates.verify_package(*self.package())
                self.members.update(self.source)
                self.members.pop("requirements-added.txt", None)
        write(self.root, "requirements-local.txt", b"extra")
        with self.assertRaises(updates.ManualUpdate):
            updates.verify_package(*self.package())

    def test_downgrade_or_major_change_is_never_applied(self):
        for tag in ("v1.0.0", "v0.1.0", "v0.1.0-beta.1"):
            self.members["assets_manifest.json"] = json.dumps({**self.assets, "tag": tag}).encode()
            with self.assertRaises(updates.ManualUpdate):
                updates.apply_package(*self.package(tag), self.fail)
        self.assertEqual(snapshot(self.root), self.before)

    def test_missing_web_or_character_index(self):
        del self.members["frontend_dist/assets/ui.js"]
        with self.assertRaisesRegex(updates.PackageError, "网页"):
            updates.verify_package(*self.package())
        current = json.loads(self.before["assets_manifest.json"])
        current["bundles"].append({"id": "extra", "character_id": "custom"})
        write(self.root, "assets_manifest.json", json.dumps(current).encode())
        with self.assertRaisesRegex(updates.ManualUpdate, "角色发行索引"):
            updates.verify_package(*self.package())

    def test_disallowed_paths_and_links(self):
        for name in ("../backend/main.py", "backend/../user_data/secrets.local.json", "backend/main.py:stream",
                     "backend/CON.py", "/frontend_dist/index.html", "frontend/src/./view.ts",
                     "frontend/src/avatar/WarudoPointer.ts", "backend/avatar/warudo_curves.py",
                     "tools/stage/conversation_motion.py", "tools/stage/test_warudo_pointer.mjs",
                     "user_data/secrets.local.json", "characters/custom/pack.json", "data/example.json",
                     ".venv/site.py", ".runtime/voice/worker.py", RECEIPT, "frontend_dist/assets/UI.js"):
            with self.subTest(name=name):
                self.members[name] = b"unexpected"
                with self.assertRaises(updates.PackageError):
                    updates.apply_package(*self.package(), self.fail)
                del self.members[name]
        link = zipfile.ZipInfo("backend/link.py")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.members[link] = b"../private"
        with self.assertRaises(updates.PackageError):
            updates.verify_package(*self.package())
        self.assertEqual(snapshot(self.root), self.before)

    def test_local_link_or_profile_at_destination(self):
        with patch.dict(os.environ, {"YTAVERN_USER_DATA": str(self.root / "backend")}):
            with self.assertRaises(updates.PackageError):
                updates.verify_package(*self.package())
        os.link(self.root / "backend/main.py", self.base / "other.py")
        with self.assertRaises(updates.PackageError):
            updates.verify_package(*self.package())
        self.assertEqual(snapshot(self.root), self.before)

    def test_failure_mid_install_restores_every_file(self):
        replace = os.replace

        def fail_once(source, dest):
            if dest == self.root / "assets_manifest.json":
                raise PermissionError
            return replace(source, dest)

        with patch.object(os, "replace", side_effect=fail_once):
            with self.assertRaises(PermissionError):
                updates.apply_package(*self.package(), self.fail)
        self.assertEqual(snapshot(self.root), self.before)

    def test_failed_restart_restores_every_file(self):
        def failed_probe():
            self.assertEqual((self.root / "frontend_dist/index.html").read_bytes(), b"new")
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            updates.apply_package(*self.package(), failed_probe)
        self.assertEqual(snapshot(self.root), self.before)

    def test_locked_file_during_rollback_preserves_original_backup(self):
        replace = os.replace

        def block_rollback(source, dest):
            if dest == self.root / "backend/main.py" and source.name == "main.py":
                raise PermissionError
            return replace(source, dest)

        with patch.object(os, "replace", side_effect=block_rollback):
            with self.assertRaises(updates.RollbackError):
                updates.apply_package(*self.package(), lambda: self.fail("restart failed"))
        backup, = self.root.glob(".ytavern-update-*/backup/backend/main.py")
        self.assertEqual(backup.read_bytes(), self.before["backend/main.py"])


if __name__ == "__main__":
    unittest.main()
