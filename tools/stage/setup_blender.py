"""准备和验证可随项目或独立目录保存的 Windows 角色制作工具。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
import zlib
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
STAGE = APP / ".runtime/stage"
BLENDER = "blender-4.5.16-windows-x64"
MMD = "blender_mmd_tools-4.5.14"
OPENCC = "opencc_python_reimplemented-0.1.7-py2.py3-none-any.whl"
FFMPEG = "ffmpeg-win-x86_64-v7.1.exe"
IMAGEIO = "imageio_ffmpeg-0.6.0-py3-none-win_amd64.whl"
MMD_ZIP = "blender_mmd_tools-v4.5.14.zip"
ARCHIVES = {
    BLENDER + ".zip": ("https://download.blender.org/release/Blender4.5/" + BLENDER + ".zip",
                       "e258e90a1ebc14798ad65b3426bc5f11f5e0e013541c61cc7c3ee9bbf4ca0ce6"),
    MMD_ZIP: ("https://codeload.github.com/MMD-Blender/blender_mmd_tools/zip/refs/tags/v4.5.14",
              "5b982ad123834f56805ac14a3b1f369c246d8ccba752658146b047de820f24bb"),
    IMAGEIO: ("https://files.pythonhosted.org/packages/2c/c6/fa760e12a2483469e2bf5058c5faff664acf66cadb4df2ad6205b016a73d/" + IMAGEIO,
              "02fa47c83703c37df6bfe4896aab339013f62bf02c5ebf2dce6da56af04ffc0a"),
}
OPENCC_SHA = "41b3b92943c7bed291f448e9c7fad4b577c8c2eae30fcfe5a74edf8818493aa6"
FFMPEG_SHA = "2ce797a0f88d7f067180338fb227f7b1928ea727bd9a4d7a1d022f7c52af71a3"


def check_sha(file: Path, expected: str) -> None:
    digest = hashlib.sha256()
    with file.open("rb") as src:
        for data in iter(lambda: src.read(2**20), b""):
            digest.update(data)
    if digest.hexdigest() != expected:
        raise ValueError(f"SHA-256 不匹配，请核对文件 {file}")


def publish(staged: Path, target: Path) -> None:
    # 两次准备可并发完成同一下载或解压。Windows 上仅先完成的一次会创建目标。
    try:
        staged.rename(target)
    except FileExistsError:
        if not target.exists():
            raise


def get_archives(root: Path, scratch: Path, verify_only: bool) -> None:
    for name, (url, expected) in ARCHIVES.items():
        archive = root / name
        if archive.exists() or verify_only:
            check_sha(archive, expected)
            continue
        transient = scratch / name
        print(f"正在下载 {name}", file=sys.stderr, flush=True)
        request = urllib.request.Request(url, headers={"User-Agent": "YTavern-stage"})
        with urllib.request.urlopen(request, timeout=120) as remote, transient.open("wb") as output:
            shutil.copyfileobj(remote, output, length=2**20)
        check_sha(transient, expected)
        publish(transient, archive)
        check_sha(archive, expected)


def unpack(archive: Path, dest: Path, scratch: Path, prefix: str, verify_only: bool) -> None:
    if not dest.exists():
        if verify_only:
            raise FileNotFoundError(dest)
        staging = scratch / (dest.name + "-extract")
        staging.mkdir()
        with zipfile.ZipFile(archive) as package:
            package.extractall(staging)
        publish(staging / prefix, dest)
    # 归档 SHA 已校验。已安装的每个发布文件须与其原始长度、CRC 相符。
    with zipfile.ZipFile(archive) as package:
        for item in package.infolist():
            if item.is_dir():
                continue
            file = dest / Path(item.filename).relative_to(prefix)
            if file.stat().st_size != item.file_size:
                raise ValueError(f"制作工具文件长度与发布包不符 {file}")
            checksum = 0
            with file.open("rb") as handle:
                for block in iter(lambda: handle.read(2**20), b""):
                    checksum = zlib.crc32(block, checksum)
            if checksum != item.CRC:
                raise ValueError(f"制作工具文件校验失败 {file}")


def prepare_tools(root: Path, scratch: Path, verify_only: bool) -> None:
    get_archives(root, scratch, verify_only)
    unpack(root / (BLENDER + ".zip"), root / BLENDER, scratch, BLENDER, verify_only)
    unpack(root / MMD_ZIP, root / MMD, scratch, MMD, verify_only)
    wheel = root / MMD / "mmd_tools/wheels" / OPENCC
    check_sha(wheel, OPENCC_SHA)
    unpack(wheel, root / "addon-libs", scratch, "", verify_only)
    ffmpeg = root / FFMPEG
    if not ffmpeg.exists() and not verify_only:
        copy = scratch / FFMPEG
        with zipfile.ZipFile(root / IMAGEIO) as package:
            with package.open("imageio_ffmpeg/binaries/" + FFMPEG) as source, copy.open("wb") as dest:
                shutil.copyfileobj(source, dest)
        check_sha(copy, FFMPEG_SHA)
        publish(copy, ffmpeg)
    check_sha(ffmpeg, FFMPEG_SHA)


BLENDER_TEST = """
import sys
sys.dont_write_bytecode = True
import json, addon_utils, bpy
source, libs = sys.argv[sys.argv.index('--') + 1:]
sys.path[:0] = [libs, source]
from opencc import OpenCC
addon = addon_utils.enable('mmd_tools', default_set=False)
assert addon and addon.MMD_TOOLS_VERSION == '4.5.14'
assert bpy.app.version[:3] == (4, 5, 16)
assert bpy.ops.mmd_tools.import_model.get_rna_type().identifier
assert OpenCC('t2s').convert('繁體') == '繁体'
print('YOUSA_STAGE_OK ' + json.dumps([bpy.app.version_string, addon.MMD_TOOLS_VERSION]))
"""


def run_checks(root: Path, scratch: Path, ffprobe: Path) -> dict:
    env = os.environ.copy()
    for name in ("BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS", "BLENDER_USER_EXTENSIONS", "BLENDER_USER_DATAFILES"):
        env[name] = str(scratch / name)
    env.update(TMP=str(scratch), TEMP=str(scratch), PYTHONUTF8="1")
    blender, ffmpeg = root / BLENDER / "blender.exe", root / FFMPEG
    command = [str(blender), "--background", "--factory-startup", "--python-exit-code", "4",
               "--python-expr", BLENDER_TEST, "--", str(root / MMD), str(root / "addon-libs")]
    result = subprocess.run(command, cwd=scratch, env=env, capture_output=True, encoding="utf-8",
                            errors="replace", timeout=90)
    marker = next((line for line in result.stdout.splitlines() if line.startswith("YOUSA_STAGE_OK ")), "")
    if result.returncode or not marker:
        raise RuntimeError(f"Blender 导入器验证失败\n{result.stdout[-2000:]}\n{result.stderr[-1500:]}")
    versions = json.loads(marker.split(" ", 1)[1])
    sample = scratch / "encoder-test.mp4"
    subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=25",
                    "-frames:v", "2", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(sample)],
                   check=True, timeout=30)
    query = [str(ffprobe), "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,width,height,nb_frames", "-of", "json", str(sample)]
    stream = json.loads(subprocess.check_output(query, timeout=30))["streams"][0]
    if (stream["codec_name"], stream["width"], stream["height"], int(stream["nb_frames"])) != ("h264", 32, 32, 2):
        raise ValueError(f"FFprobe 返回了意外的视频信息 {stream}")
    return {"blender": str(blender), "blender_version": versions[0], "mmd_source": str(root / MMD),
            "mmd_tools_version": versions[1], "addon_libraries": str(root / "addon-libs"),
            "opencc_version": "0.1.7", "ffmpeg": str(ffmpeg), "ffmpeg_version": "7.1",
            "ffprobe": str(ffprobe), "encoder_test": stream}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=STAGE, help="制作工具目录，默认在项目 .runtime/stage")
    parser.add_argument("--verify", action="store_true", help="离线校验现有归档、工具及真实导入和编码")
    parser.add_argument("--ffprobe", help="已安装的 ffprobe.exe 路径，默认查找 PATH 及酒馆的便携后端")
    args = parser.parse_args()
    root = args.runtime.resolve()
    if sys.platform != "win32":
        parser.error("此固定版本使用 Windows x64 可执行程序。")
    gsv_ffprobe = None
    try:
        from backend.core.paths import discover_gsv_root
        gsv_root = discover_gsv_root(APP)
        if gsv_root is not None:
            gsv_ffprobe = gsv_root / "runtime/ffprobe.exe"
    except Exception:
        gsv_ffprobe = None
    probes = [args.ffprobe] if args.ffprobe else [shutil.which("ffprobe"), root / "ffprobe.exe",
             APP / "runtime_engine/runtime/ffprobe.exe", gsv_ffprobe]
    probe = next((Path(p).resolve() for p in probes if p and Path(p).is_file()), None)
    if probe is None:
        parser.error("编码复验需要 ffprobe.exe，请用 --ffprobe 指定其路径。")
    if not args.verify:
        root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".stage-setup-", dir=root) as temp:
        scratch = Path(temp)
        prepare_tools(root, scratch, args.verify)
        report = run_checks(root, scratch, probe)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
