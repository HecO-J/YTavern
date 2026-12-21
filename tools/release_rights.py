"""Generate a private evidence checklist or check it against the release manifest."""
from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import sys


TIERS = ("minimal", "standard", "full")
FIELDS = ("source", "version", "holder", "license", "evidence", "scope", "attribution", "reviewer", "reviewed_on")


def inventory(manifest: dict, profile: str, wheels: Path | None = None) -> dict:
    """Bind member approvals to the exact archive hash. No implicit grant, even for code."""
    items = {}

    def add(name, digest):
        if name in items or not isinstance(digest, str) or not re.fullmatch("[0-9a-fA-F]{64}", digest):
            raise ValueError("清单中有重复文件或无效 SHA256")
        items[name] = {"package_sha256": digest.lower(), **dict.fromkeys(FIELDS, ""), "approved": False}

    for row in manifest["bundles"]:
        if TIERS.index(row["tier"]) > TIERS.index(profile):
            continue
        if not isinstance(row["files"], list) or not row["files"]:
            raise ValueError("每个安装包都要提供完整文件清单")
        for member in row["files"]:
            add(f"{row['filename']}/{member}", row["sha256"])
    if not items or not str(manifest["tag"]).strip():
        raise ValueError("未找到发行版本或待核准文件")
    if wheels is not None:
        archives = sorted(p for p in wheels.glob("*.whl") if p.is_file())
        if not archives:
            raise ValueError("依赖目录内没有 wheel")
        for path in archives:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            add(f"wheels/{path.name}", digest.hexdigest())
    return {"tag": manifest["tag"], "profile": profile, "items": dict(sorted(items.items()))}


def problems(expected: dict, reviewed: dict) -> list[str]:
    if not isinstance(reviewed, dict) or not isinstance(reviewed.get("items"), dict):
        return ["核准表结构无效"]
    issues = []
    if any(expected[key] != reviewed.get(key) for key in ("tag", "profile")):
        issues.append("发行版本或安装档位已变更")
    records = reviewed["items"]
    for name, item in expected["items"].items():
        entry = records.get(name)
        if not isinstance(entry, dict) or entry.get("package_sha256") != item["package_sha256"]:
            issues.append(f"{name} 缺少记录或包内容已变更")
            continue
        missing = [k for k in FIELDS if not isinstance(entry.get(k), str) or not entry[k].strip()]
        if "reviewed_on" not in missing:
            try:
                if date.fromisoformat(entry["reviewed_on"]) > date.today():
                    missing.append("reviewed_on")
            except ValueError:
                missing.append("reviewed_on")
        if entry.get("approved") is not True:
            missing.append("approved")
        if missing:
            issues.append(f"{name} 待核准 " + ", ".join(missing))
    issues.extend(f"{name} 超出本次发行清单" for name in sorted(records.keys() - expected["items"].keys()))
    return issues


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("assets_manifest.json"))
    parser.add_argument("--profile", choices=TIERS, default="full")
    parser.add_argument("--wheels-dir", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--init", type=Path, help="新建私有核准表，拒绝覆盖已有记录")
    mode.add_argument("--check", type=Path, help="只检查核准表覆盖范围和字段完整性")
    args = parser.parse_args(argv)
    try:
        data = inventory(json.loads(args.manifest.read_text(encoding="utf-8-sig")), args.profile, args.wheels_dir)
        count = len(data["items"])
        if args.init:
            args.init.parent.mkdir(parents=True, exist_ok=True)
            with args.init.open("x", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            print(f"已生成 {count} 条待核准记录，尚未授权任何文件。")
            return 0
        issues = problems(data, json.loads(args.check.read_text(encoding="utf-8-sig")))
        if issues:
            for issue in issues:
                print(issue, file=sys.stderr)
            print(f"核准表未通过，共 {len(issues)} 项待复核。", file=sys.stderr)
            return 1
        print(f"{count} 条核准记录字段齐全，授权范围和证据真实性仍需人工确认。")
        return 0
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"无法处理核准表。{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
