"""Build release attachments from an audited framework export and its web bundle."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from backend.services import update_package as updates


def build(source: Path, web_zip: Path, output: Path, audit: Path | None = None) -> dict:
    source, output = source.resolve(), output.resolve()
    if output.exists() or output.is_relative_to(source):
        raise ValueError("请指定导出目录之外的全新输出目录。")
    if output.is_relative_to(ROOT) and output.relative_to(ROOT).parts[0].casefold() not in {"release-assets", "dist"}:
        raise ValueError("仓库内只允许输出到 release-assets 或 dist 的新子目录。")
    report = json.loads((audit or source.with_name(source.name + ".audit.json")).read_text(encoding="utf-8"))
    if (report.get("format") != "open-framework-export-v1" or report.get("destination") != str(source)
            or report.get("gates") != {"size": "passed", "audit": "passed", "runtime": "passed"}):
        raise ValueError("需要与导出目录配套、通过全部门禁的审计报告。")
    files = {}
    for name, digest in report["file_hashes"].items():
        if not updates.allowed_member(name) or name.startswith("frontend_dist/"):
            continue
        path = source / name
        if path.resolve() != path or not path.is_file():
            raise ValueError("导出文件缺失或为链接。")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("导出源码已经改动，请重新执行导出门禁。")
        files[name] = data

    assets = json.loads(files["assets_manifest.json"])
    web = next(row for row in assets["bundles"] if row["id"] == "frontend_dist")
    files.update(updates.read_zip(web_zip, web["sha256"], prefix="frontend_dist/"))
    tag, repo = assets["tag"], assets["release_repo"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        staging = Path(directory) / "attachments"
        staging.mkdir()
        archive = staging / updates.ARCHIVE_NAME
        with zipfile.ZipFile(archive, "x") as target:
            for name, data in sorted(files.items()):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                target.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
        manifest = {
            "format": 1, "tag": tag, "release_repo": repo,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "requirements": updates.requirements(source),
        }
        updates.verify_package(source, archive, manifest, tag, repo)
        (staging / updates.MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        staging.rename(output)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="通过全部门禁的框架导出目录")
    parser.add_argument("--web-zip", type=Path, required=True, help="同一版本的 frontend_dist.zip")
    parser.add_argument("--output", type=Path, required=True, help="新的输出目录")
    parser.add_argument("--audit", type=Path, help="自定义导出审计报告路径")
    args = parser.parse_args()
    try:
        print(json.dumps(build(args.source, args.web_zip, args.output, args.audit), indent=2))
    except (OSError, KeyError, ValueError, StopIteration) as exc:
        parser.error(f"更新包构建失败，请检查导出报告、仓库绑定和网页资产。{exc}")
