"""Offline authoring assistant. Run from the YTavern root with python -m tools.character_lab."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from backend.core.instance import user_data_path
from .project import ROOT, ingest, init, require


def arguments():
    cli = argparse.ArgumentParser(description="YTavern 本地角色工坊。各命令均不启动模型服务，不修改活动角色。")
    commands = cli.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("profile", "查看本次命令解析出的用户资料目录"),
        ("init", "创建空白角色和私有素材台账"),
        ("demo", "创建并离线验证原创示例"),
        ("ingest", "将 TXT、SRT 或 VTT 导为候选笔记，提供录音时生成待核听的片段表"),
        ("check", "试装到临时目录，验证记忆、提示词和媒体引用"),
        ("build", "在指定目录生成全新的角色子目录"),
        ("install", "在用户资料中安装新 ID，拒绝覆盖"),
        ("voice", "切分人工核对过的语音，分开训练、参考与留出集"),
        ("blind", "为每道题独立随机编号并生成本地盲听页"),
        ("score", "用本轮私有对照表汇总盲听页保存的打分"),
    ):
        cmd = commands.add_parser(name, help=help_text, description=help_text)
        if name not in {"profile", "blind", "score"}:
            cmd.add_argument("--work", type=Path, required=True, help="私人项目目录")
        if name == "init":
            cmd.add_argument("--id", required=True)
            cmd.add_argument("--name", required=True)
        if name == "ingest":
            cmd.add_argument("--source", required=True, help="已登记的来源 ID")
            cmd.add_argument("--file", required=True, help="相对 inputs 的文件名")
            cmd.add_argument("--audio", help="与字幕对齐的单声道 WAV，相对 inputs")
            cmd.add_argument("--audio-start", type=float, help="录音开头在原字幕时间线上的秒数，默认 0")
        if name in {"demo", "check", "build", "install"}:
            cmd.add_argument("--hybrid", action="store_true", help="再启用本地 ONNX 向量索引，失败时禁止降级")
        if name == "check":
            cmd.add_argument("--explain", action="store_true", help="在本机显示问题分词和记忆候选的评分明细")
        if name in {"ingest", "build", "voice", "blind"}:
            cmd.add_argument("--out", type=Path, required=True)
        if name == "voice":
            cmd.add_argument("--ref-only", action="store_true", help="仅提取推理参考音，不准备训练集")
            cmd.add_argument("--clips", nargs="+", help="一份或多份已核听的 JSONL，相对 work，默认 clips.jsonl")
        if name == "blind":
            cmd.add_argument("--input", type=Path, required=True, help="每题一个子目录，内含各方案同名组的 WAV")
        if name == "score":
            cmd.add_argument("--key", type=Path, required=True)
            cmd.add_argument("--ratings", type=Path, required=True, nargs="+")
    return cli.parse_args()


def run(args, profile):
    command = args.command
    if command == "profile":
        return {"user_data": str(profile)}
    if command == "blind":
        from .listening import blind
        return blind(args.input, args.out)
    if command == "score":
        from .listening import score
        return score(args.key, args.ratings)
    work = args.work.absolute()
    require(work == work.resolve(), "私人项目不要经过目录链接")
    if command == "init":
        return init(work, args.id, args.name)
    if command == "ingest":
        return ingest(work, args.source, args.file, args.out, audio=args.audio, audio_start=args.audio_start)
    if command == "voice":
        from .voice import voice
        return voice(work, args.out, ref_only=args.ref_only, clips=args.clips)
    from .verify import build
    if command == "demo":
        init(work, "wenxi", "闻汐", demo=True)
    install = command == "install"
    target = profile if install else getattr(args, "out", None)
    return build(work, target, hybrid=args.hybrid, install=install, explain=getattr(args, "explain", False))


def main():
    args = arguments()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        profile = user_data_path(ROOT, os.environ.get("YTAVERN_USER_DATA", ""))
        with TemporaryDirectory(prefix="yt-author-") as local:
            # Import path-dependent modules only after isolating logs, caches and configuration.
            os.environ.update(YTAVERN_USER_DATA=local, YTAVERN_ROOT=str(ROOT))
            try:
                result = run(args, profile)
            finally:
                logging.shutdown()
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RuntimeError, ImportError) as exc:
        error = {"ok": False, "error": str(exc)}
        if getattr(args, "explain", False) and hasattr(exc, "checks"):
            error["checks"] = exc.checks
        print(json.dumps(error, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
