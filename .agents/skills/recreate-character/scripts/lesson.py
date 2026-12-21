"""Exercise the shipped CLI on original subtitles, with disposable draft and profile directories."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

SKILL = Path(__file__).resolve().parents[1]
ROOT = SKILL.parents[2]
FIXTURE = SKILL / "assets" / "qilin"


def expect(ok, reason):
    if not ok:
        raise ValueError(reason)


def read_rows(path):
    return [json.loads(row) for row in path.read_text(encoding="utf-8-sig").splitlines() if row.strip()]


def lesson(temp, hybrid):
    expect((ROOT / "tools/character_lab/__main__.py").is_file(), "请使用项目内置的技能与工坊。")
    work, profile = temp / "草稿", temp / "试装"
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("YTAVERN_", "YOUSATAVERN_", "PYTHON"))}
    env.update(YTAVERN_USER_DATA=str(profile), PYTHONUTF8="1", PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")

    def run(command, *options, fail=False):
        folder = [] if command == "profile" else ["--work", str(work)]
        args = [sys.executable, "-B", "-X", "utf8", "-m", "tools.character_lab", command, *folder, *options]
        result = subprocess.run(args, cwd=ROOT, env=env, encoding="utf-8", capture_output=True, timeout=150)
        expect(result.stdout.strip(), f"{command} 没有返回回执，请核对轻量环境与版本。")
        report = json.loads(result.stdout)
        expect(result.returncode == (1 if fail else 0) and report["ok"] != fail,
               f"{command} 结果不符。{report.get('error', '请检查本版的题库和规则')}")
        return report

    def probe(report, name):
        return next(item for item in report["checks"] if item["id"] == name)

    expect(Path(run("profile")["user_data"]).resolve() == profile, "未能隔离资料，已停止。")
    # A generated ID cannot collide with a user's separately installed example.
    role = "qilin_" + uuid.uuid4().hex
    run("init", "--id", role, "--name", "栖林")
    for name in ("sources.jsonl", "notes.jsonl", "memories.jsonl", "checks.jsonl"):
        shutil.copyfile(FIXTURE / name, work / name)
    for name in ("card.json", "world_info.json"):
        shutil.copyfile(FIXTURE / name, work / "role" / role / name)
    shutil.copyfile(FIXTURE / "forest.srt", work / "inputs/forest.srt")
    queue = temp / "pending.jsonl"
    run("ingest", "--file", "forest.srt", "--source", "forest", "--out", str(queue))
    pending = read_rows(queue)
    notes = read_rows(work / "notes.jsonl")
    expect(len(pending) == 7 and all(row["review"] == "pending" for row in pending), "字幕导入结果异常。")
    expect(len(notes) == 12 and {r["at"] for r in notes} <= {r["at"] for r in pending}, "笔记与字幕时间不符。")
    print("1   导入 7 段字幕，生成 7 条待核实记录。对照 notes.jsonl 看怎样拆成 12 条观察。", flush=True)

    memory = work / "memories.jsonl"

    def change(transform):
        rows = read_rows(FIXTURE / "memories.jsonl")
        for row in rows:
            transform(row)
        memory.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    change(lambda r: r.update(refs=["rumor"]) if r["id"] == "city" else None)
    denial = run("check", fail=True)
    expect("事实笔记" in denial["error"], "未按预期拦截传闻。")
    print("2   预期拒绝。邻居的话不能替代栖林的自述。", denial["error"], flush=True)

    def remove_cue(row):
        if row["id"] in ("today", "old"):
            row["cues"].remove("哪天出摊")

    change(remove_cue)
    miss = probe(run("check", "--explain", fail=True), "today_alt")
    expect("seeds" in miss["failed"] and not miss["seeds"], "短问句的检索结果已变化，请核对线索。")
    print("3   预期漏召回。分词", miss["query_terms"], "拦截原因", miss["blocked"], flush=True)
    if hybrid:
        rescued = probe(run("check", "--explain", "--hybrid"), "today_alt")
        print("    同一句话在混合检索仍能命中", rescued["seeds"], flush=True)

    def wrong_day(row):
        if row["id"] == "today":
            row["text"] = row["text"].replace("周六", "周五")

    change(wrong_day)
    bad = probe(run("check", "--explain", fail=True), "today")
    expect(bad["seeds"] == ["today"] and "contains" in bad["failed"], "未检出日期错误。")
    print("4   预期事实错误。已命中 today，周五与原字幕不符，失败字段", bad["failed"], flush=True)

    shutil.copyfile(FIXTURE / "memories.jsonl", memory)
    baseline = run("check", "--explain")
    expect(len(baseline["checks"]) == 26 and baseline["seed_count"] == 4, "请核对完整题库。")
    print("5   全文 26/26。恢复线索和日期后，新旧对照命中", probe(baseline, "both")["seeds"], flush=True)
    modes = ["--hybrid"] if hybrid else []
    built = run("build", "--out", str(temp / "成品"), *modes)
    installed = run("install", *modes)
    expect(Path(installed["output"]).resolve() == profile / "characters" / role, "试装目录不符。")
    expect(installed["files"] == built["files"] and built["files"], "试装文件与构建结果不符。")
    duplicate = run("install", fail=True)
    expect("已有" in duplicate["error"], "未按预期拒绝同名角色。")
    print("6   " + ("混合检索 26/26。" if hybrid else "仅验证全文检索。") +
          "临时试装与构建一致，重复安装被拒绝。", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="栖林的六步离线练习，复现三种错误并验证修正。")
    parser.add_argument("--hybrid", action="store_true", help="需要已安装的本地 ONNX 模型")
    options = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="yt-lesson-") as root:
            lesson(Path(root).resolve(), options.hybrid)
    except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as error:
        sys.exit(f"练习未完成。{error}")
