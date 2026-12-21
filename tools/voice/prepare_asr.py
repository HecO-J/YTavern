"""准备或校验离线中文语音识别的识别、断句与标点三组 CPU 模型。"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from backend.core.paths import (ASR_MODEL_FILES as MODEL_FILES, ASR_SUBDIR, PUNC_SUBDIR, VAD_SUBDIR,
                                asr_has_install_script, nonempty_file)

MODEL_REVISIONS = {
    ASR_SUBDIR: "v2.0.4",
    VAD_SUBDIR: "v2.0.4",
    PUNC_SUBDIR: "v2.0.4",
}
CHECKSUMS_FILE = "sha256sums.json"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(2**20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_recorded_checksums(model_dir: Path, files: tuple[str, ...]) -> list[str]:
    manifest = model_dir / CHECKSUMS_FILE
    if not manifest.is_file():
        return []
    try:
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"{model_dir.name}/{CHECKSUMS_FILE}"]
    if not isinstance(recorded, dict):
        return [f"{model_dir.name}/{CHECKSUMS_FILE}"]
    corrupted = []
    for filename in files:
        expected = recorded.get(filename)
        if not expected:
            continue
        path = model_dir / filename
        if not path.is_file() or _sha256_file(path) != str(expected).lower():
            corrupted.append(f"{model_dir.name}/{filename}")
    return corrupted


def missing_files(root: Path) -> list[str]:
    missing = []
    for name, files in MODEL_FILES.items():
        for filename in files:
            path = root / name / filename
            if not nonempty_file(path):
                missing.append(f"{name}/{filename}")
        for corrupted in _verify_recorded_checksums(root / name, files):
            if corrupted not in missing:
                missing.append(corrupted)
    return missing


def _download_model(snapshot_download, model_id: str, source: Path, files: tuple[str, ...], revision: str) -> None:
    kwargs = {"model_id": model_id, "local_dir": str(source), "allow_patterns": list(files)}
    try:
        params = inspect.signature(snapshot_download).parameters
        if "revision" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["revision"] = revision
    except (TypeError, ValueError):
        pass
    snapshot_download(**kwargs)


def _write_checksums(model_dir: Path, files: tuple[str, ...]) -> None:
    sums = {filename: _sha256_file(model_dir / filename) for filename in files if (model_dir / filename).is_file()}
    (model_dir / CHECKSUMS_FILE).write_text(json.dumps(sums, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def prepare(target: Path) -> None:
    missing = set(missing_files(target))
    if not missing:
        return
    if any(f"{name}/{CHECKSUMS_FILE}" in missing for name in MODEL_FILES):
        raise ValueError("已有模型校验清单损坏，无法确定需要替换的文件。请检查清单或使用新的 --target-dir。")
    try:
        from modelscope import snapshot_download
    except ImportError as error:
        raise RuntimeError("下载模型需要选装离线识别依赖。请先运行 tools/setup_tavern.py --install-asr。") from error
    target.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target, prefix=".download-") as temp:
        staging = Path(temp)
        for name, files in MODEL_FILES.items():
            if not any(f"{name}/{filename}" in missing for filename in files):
                continue
            source, destination = staging / name, target / name
            if destination.is_symlink() or destination.resolve() != destination:
                raise ValueError(f"模型目录不是目标内的普通目录：{name}")
            print(f"正在下载 {name}", flush=True)
            _download_model(snapshot_download, f"iic/{name}", source, files, MODEL_REVISIONS[name])
            if any(not (source / f).is_file() or (source / f).stat().st_size == 0 for f in files):
                raise RuntimeError(f"下载结果缺少模型文件：{name}")
            _write_checksums(source, files)
            if not destination.exists():
                source.replace(destination)
                continue
            for filename in files:
                current = destination / filename
                if f"{name}/{filename}" in missing:
                    (source / filename).replace(current)
            _write_checksums(destination, files)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-dir", type=Path, help="三个模型的上级目录，默认 data/models/asr")
    parser.add_argument("--verify", action="store_true", help="仅读取本地文件，检查三组模型是否齐全")
    args = parser.parse_args(argv)
    requested = args.target_dir if args.target_dir is not None else ROOT / "data/models/asr"
    target = requested.resolve()
    try:
        if asr_has_install_script(target):
            raise ValueError("离线识别需要不含安装脚本 requirements.txt 的标准 FunASR 模型包")
        if not args.verify:
            if args.target_dir is None and target != requested and missing_files(target):
                raise ValueError("默认模型目录经链接重定向且模型不全。请用 --target-dir 明确指定要写入的模型目录。")
            prepare(target)
        missing = missing_files(target)
        if missing:
            print("缺少模型文件\n" + "\n".join(missing), file=sys.stderr)
            return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(f"准备失败：{error}", file=sys.stderr)
        return 1
    print("识别、断句和标点模型的必需文件均已就绪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
