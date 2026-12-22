"""Private, synthetic end-to-end fixtures for the public character workflow."""
import csv
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import soundfile as sf

from tools.character_lab.project import init, rows, write

ROOT = Path(__file__).resolve().parent.parent


def append(table, **row):
    with table.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def sound(path, hz, level=.15):
    t = np.arange(4 * 24000) / 24000
    sf.write(path, level * np.sin(t * hz * 2 * np.pi), 24000, subtype="PCM_16")


def voice_fixture(work):
    init(work, "wenxi", "闻汐", demo=True)
    for code, split, use, hz, text in (
        ("talk", "build", "voice_train", 262, "门口传来风声。"),
        ("ref", "reference", "voice_ref", 330, "轻轻合上书页。"),
        ("exam", "holdout", "test", 392, "围巾还在衣架上。"),
    ):
        append(work / "sources.jsonl", id=code, origin=code, locator=code, basis="合成测试音",
               split=split, uses=[use])
        sound(work / "inputs" / (code + ".wav"), hz)
        append(work / "clips.jsonl", id=code, source=code, file=code + ".wav", start=0, end=3.5,
               text=text, review="accept")


class WorkshopTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.home / "私有 资料"
        self.profile = self.home / "档案"
        self.out = self.home / "输出"

    def lab(self, *args, fail=""):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("YTAVERN_", "YOUSATAVERN_"))}
        env.update(YTAVERN_USER_DATA=str(self.profile), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "tools.character_lab", *args],
                                cwd=ROOT, capture_output=True, env=env, timeout=50, encoding="utf-8")
        self.assertEqual(result.returncode, int(bool(fail)), result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], not fail)
        if fail:
            self.assertIn(fail, report["error"])
        return report

    def draft(self):
        init(self.work, "wenxi", "闻汐", demo=True)

    def test_quick_start_examples_in_the_manual_form_a_working_character(self):
        init(self.work, "yunzhou_01", "云舟")
        manual = ROOT / ".agents/skills/recreate-character/references/workshop.md"
        text = manual.read_text(encoding="utf-8")
        tables = re.findall(r"```jsonl\n(.*?)\n```", text, re.S)
        self.assertEqual(len(tables), 4)
        for table, body in zip(("sources", "notes", "memories", "checks"), tables):
            (self.work / f"{table}.jsonl").write_text(body, encoding="utf-8")
        card = self.work / "role/yunzhou_01/card.json"
        content = json.loads(card.read_text(encoding="utf-8"))
        content["data"] = json.loads(re.search(r"```json\n(.*?)\n```", text, re.S).group(1))
        write(card, content)
        self.assertEqual(len(self.lab("check", "--work", self.work)["checks"]), 3)

    def test_demo_build_and_local_install_do_not_copy_private_material_or_change_active_role(self):
        report = self.lab("demo", "--work", self.work)
        self.assertEqual(report["seed_count"], 1)
        self.assertTrue(all(row["mode"] == "fts5" and not row["failed"] for row in report["checks"]))
        self.assertGreaterEqual(len(report["checks"]), 6)
        self.assertFalse(self.profile.exists())
        (self.work / "role/wenxi/private.txt").write_text("不随包", encoding="utf-8")
        built = self.lab("build", "--work", self.work, "--out", self.out)
        self.assertEqual(report["files"], built["files"])
        target = self.out / "wenxi"
        self.assertFalse((target / "private.txt").exists())
        self.assertEqual({p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()}, set(report["files"]))
        seed = json.loads((target / "seed_memory/seed_memories.json").read_text(encoding="utf-8"))[0]
        self.assertEqual((seed["subject_scope"], seed["cue_policy"], seed["evidence_count"]), ("self", "focused", 1))
        self.assertNotIn("私人注释", str(seed))
        self.profile.mkdir()
        write(self.profile / "config.json", {"active_character_id": "other"})
        original = (self.profile / "config.json").read_bytes()
        installed = self.lab("install", "--work", self.work)
        self.assertTrue(installed["installed"])
        self.assertEqual(installed["files"], report["files"])
        self.assertTrue((self.profile / "characters/wenxi/pack.json").is_file())
        self.lab("install", "--work", self.work, fail="已有角色")
        self.assertEqual((self.profile / "config.json").read_bytes(), original)

    def test_empty_draft_leaves_no_template_story_and_needs_real_content(self):
        self.lab("init", "--id", "cafe", "--name", "星星", "--work", self.work)
        self.assertEqual(json.loads((self.work / "role/cafe/world_info.json").read_text(encoding="utf-8"))["entries"], [])
        self.lab("build", "--work", self.work, "--out", self.out, fail="角色")
        self.assertFalse((self.out / "cafe").exists())
        self.lab("demo", "--work", self.work, fail="目标已存在")

    def test_install_does_not_attach_to_an_uninstalled_roles_private_state(self):
        self.draft()
        self.profile.mkdir()
        config = self.profile / "config.json"
        for values in [{"character_states": {"wenxi": {}}}, {"active_character_id": "wenxi"}]:
            write(config, values)
            self.lab("install", "--work", self.work, fail="旧设置")
            self.assertEqual(json.loads(config.read_text(encoding="utf-8")), values)
        write(config, {"active_character_id": "somebody"})
        db = self.profile / "tavern.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE memory_items(character_id TEXT, text_full TEXT)")
            conn.execute("INSERT INTO memory_items VALUES('wenxi','无关私人内容')")
        conn.close()
        original = db.read_bytes()
        failure = self.lab("install", "--work", self.work, fail="历史资料")
        self.assertNotIn("无关私人内容", str(failure))
        self.assertEqual(db.read_bytes(), original)
        self.assertFalse((self.profile / "characters/wenxi").exists())

    def test_reserved_names_and_private_settings_are_not_shipped(self):
        self.lab("init", "--work", self.work, "--id", "world_info", "--name", "一", fail="保留")
        self.draft()
        path = self.work / "role/wenxi/card.json"
        card = json.loads(path.read_text(encoding="utf-8"))
        card["data"]["extensions"] = {"providers": [{"name": "不应打包的模型配置"}]}
        write(path, card)
        error = self.lab("build", "--work", self.work, "--out", self.out, fail="私人配置")
        self.assertNotIn("不应打包的模型配置", str(error))
        self.assertFalse((self.out / "wenxi").exists())

    def test_multi_turn_checks_distinguish_a_user_followup_from_an_assistant_suggestion(self):
        self.draft()
        path = self.work / "checks.jsonl"
        append(path, id="follow", history=[{"user":"我想听你录旧浮标的事。","assistant":"海面起风了。"}],
               ask="后来呢？", seeds=["buoy"], contains=["等风停了"])
        append(path, id="unearned", history=[{"user":"在听什么？","assistant":"我录过旧浮标的声音。"}],
               ask="你想去吃晚饭吗？", seeds=[], excludes=["等风停了"])
        result = self.lab("check", "--work", self.work)
        self.assertEqual([r["history_turns"] for r in result["checks"][-2:]], [1,1])
        self.assertNotIn("海面起风", str(result))
        append(path, id="invalid", history=[{"system":"不能注入系统消息"}], ask="然后呢？", seeds=[])
        self.lab("check", "--work", self.work, fail="history")

    def test_subtitles_are_only_unverified_notes_with_locators(self):
        self.draft()
        for extension, raw, at in (("txt", "小雨\n\n大雨", "L1"),
                                  ("srt", "1\n00:00:01,100 --> 00:00:02,400\n雨\n停了。", "00:00:01,100"),
                                  ("vtt", "WEBVTT\n\nNOTE unrelated\n\n00:01.100 --> 00:02.400\n桥边", "00:01.100")):
            filename = "scene." + extension
            (self.work / "inputs" / filename).write_text(raw, encoding="utf-8-sig")
            out = self.home / (extension + ".jsonl")
            self.lab("ingest", "--work", self.work, "--source", "script", "--file", filename, "--out", out)
            first = next(iter(rows(out).values()))
            self.assertTrue(first["at"].startswith(at))
            self.assertEqual((first["kind"], first["review"]), ("inference", "pending"))
        self.lab("ingest", "--work", self.work, "--source", "script", "--file", "../scene.txt",
                 "--out", self.out, fail="路径")

    def test_timed_clips_match_crop_require_review_and_check_the_same_audio(self):
        voice_fixture(self.work)
        (self.work / "inputs/a.vtt").write_text(
            "WEBVTT\n\n00:58.100 --> 01:00.200\n左边界\n\ncue\n01:00.300 --> 01:03.800 align:start\n"
            "轻轻合上\n书页。\n\n01:03.820 --> 01:06.200\n右边界", encoding="utf-8-sig")
        out = self.work / "听校.jsonl"
        result = self.lab("ingest", "--work", self.work, "--source", "ref", "--file", "a.vtt",
                          "--audio", "ref.wav", "--audio-start", "60.1", "--out", out)
        self.assertEqual((result["pending"], result["outside"]), (1, 2))
        clip, = rows(out).values()
        self.assertEqual((clip["start"], clip["end"], clip["review"], clip["split"]), (.2, 3.7, "pending", "reference"))
        self.assertEqual((clip["file"], clip["text"]), ("ref.wav", "轻轻合上 书页。"))
        voice = ("voice", "--work", self.work, "--out", self.out, "--ref-only", "--clips", out.name)
        self.lab(*voice, fail="缺少已核听")
        clip.update(review="accept", text="轻轻合上书页。", start=.4)
        out.write_text(json.dumps(clip), encoding="utf-8")
        self.lab(*voice, out.name, fail="重复")
        self.assertFalse(self.out.exists())
        self.lab(*voice)
        reference, = json.loads((self.out / "references.json").read_text(encoding="utf-8"))
        self.assertEqual(reference["input_sha256"], clip["input_sha256"])
        self.assertAlmostEqual(reference["dur_s"], 3.3)
        sound(self.work / "inputs/ref.wav", 510)
        self.lab(*voice, "--out", self.home / "更换原音", fail="录音已变化")

    def test_timed_clips_fail_before_writing_on_missing_rights_or_bad_timing(self):
        voice_fixture(self.work)
        path = self.work / "inputs/a.srt"
        path.write_text("1\n00:00:00,000 --> 00:00:03,100\n一行", encoding="utf-8")
        generate = ("ingest", "--work", self.work, "--file", path.name, "--audio", "talk.wav", "--out", self.out)
        self.lab(*generate, "--source", "script", fail="voice_train")
        self.lab(*generate, "--source", "talk", "--audio-start", "9", fail="时段")
        self.lab(*generate, "--source", "talk", "--audio-start", "-5", fail="audio-start")
        self.lab(*generate, "--source", "talk")
        clip, = rows(self.out).values()
        self.assertEqual((clip["split"], clip["end"]), ("build", 3.1))
        for bad in ("00:00:04,000 --> 00:00:03,000", "00:00:65,000 --> 00:01:07,000", "1 --> 2"):
            path.write_text("1\n00:00:00,000 --> 00:00:03,100\n甲\n\n2\n" + bad + "\n乙", encoding="utf-8")
            broken = self.work / "未完成.jsonl"
            self.lab(*generate, "--source", "talk", "--out", broken, fail="时间")
            self.assertFalse(broken.exists())

    def test_no_mixing_sources_or_turning_hypotheses_into_seed_memories(self):
        self.draft()
        append(self.work / "memories.jsonl", id="hunch", topic="test", refs=["guess"], cues=["风声"], text="听不清。")
        self.lab("install", "--work", self.work, fail="已核实")
        append(self.work / "sources.jsonl", id="mirror", origin="Radio_story", locator="第二份",
               basis="测试自制", uses=["test"], split="holdout")
        self.lab("install", "--work", self.work, fail="整场隔离")
        self.assertFalse(self.profile.exists())

    def test_distinguish_present_from_previous_and_reject_a_revision_cycle(self):
        self.draft()
        memories = self.work / "memories.jsonl"
        checks = self.work / "checks.jsonl"
        memories.write_text("", encoding="utf-8")
        checks.write_text("", encoding="utf-8")
        for item, day, extra in (("early", "周二", {"superseded_by": "latest"}), ("latest", "周五", {})):
            value = "岸边读书会在" + day + "。"
            append(self.work / "notes.jsonl", id=item, source="script", at=item, text=value, kind="fact", review="accept")
            append(memories, id=item, topic="reading", refs=[item], cues=["岸边读书会"], text=value, **extra)
        # A bare weekday can also come from the current clock in the dynamic tail.
        append(checks, id="now", ask="岸边读书会现在是周几？", seeds=["latest"],
               contains=["岸边读书会在周五"], excludes=["岸边读书会在周二"])
        append(checks, id="past", ask="岸边读书会改期前是周几？", seeds=["early"], contains=["岸边读书会在周二"])
        append(checks, id="both", ask="岸边读书会现在和改期前分别是周几？",
               seeds=["early", "latest"], contains=["岸边读书会在周二", "岸边读书会在周五"])
        self.lab("check", "--work", self.work)
        docs = rows(memories)
        docs["latest"]["superseded_by"] = "early"
        memories.write_text("\n".join(json.dumps(item) for item in docs.values()), encoding="utf-8")
        self.lab("install", "--work", self.work, fail="循环")

    def test_assertions_measure_real_prompt_and_failure_never_installs(self):
        self.draft()
        append(self.work / "checks.jsonl", id="impossible", ask="夜航节目", world=[], excludes=["每周四"])
        self.lab("install", "--work", self.work, fail="impossible (world,excludes)")
        self.assertFalse((self.profile / "characters/wenxi").exists())
        report = self.lab("check", "--explain", "--work", self.work, fail="impossible (world,excludes)")
        direct = report["checks"][0]
        self.assertIn("buoy", direct["rank"])
        self.assertIn("threshold", direct["rank"]["buoy"])
        self.assertTrue(direct["query_terms"])
        self.assertNotIn("私人注释", str(report))
        self.assertNotIn("text_preview", str(report))
        self.assertNotIn("我录旧浮标那次", str(report))
        append(self.work / "assets.jsonl", id="escape", source="script", path="../notes.jsonl")
        self.lab("install", "--work", self.work, fail="缺少 visual")

    def test_visual_files_need_real_media_and_must_match_their_declarations(self):
        self.draft()
        append(self.work / "sources.jsonl", id="art", origin="art", locator="自制", basis="测试",
               split="build", uses=["visual"])
        role = self.work / "role/wenxi"
        rig = "live2d/harbor/model.p2lrt"
        append(self.work / "assets.jsonl", id="rig", path=rig, source="art")
        (role / rig).parent.mkdir(parents=True)
        (role / rig).write_bytes(b"not a model")
        self.lab("check", "--work", self.work, fail="P2LRT")
        (self.work / "assets.jsonl").write_text("", encoding="utf-8")
        folder = "stage/outfits/navy/"
        write(role / folder / "outfit.json", dict(id="navy", name="海军蓝", format="vrm", asset_file="model.vrm"))
        (role / folder / "model.vrm").write_bytes(b"oops")
        append(self.work / "assets.jsonl", id="outfit", path=folder + "outfit.json", source="art")
        append(self.work / "assets.jsonl", id="model", path=folder + "model.vrm", source="art")
        self.lab("check", "--work", self.work, fail="VRM")

    def test_audio_separation_ref_only_and_renamed_leaks(self):
        voice_fixture(self.work)
        report = self.lab("voice", "--work", self.work, "--out", self.out)
        self.assertEqual(report["counts"], {"build": 1, "reference": 1, "holdout": 1})
        with (self.out / "metadata.csv").open(encoding="utf-8-sig", newline="") as stream:
            train = list(csv.DictReader(stream))
        self.assertEqual([r["text"] for r in train], ["门口传来风声。"])
        self.assertAlmostEqual(sf.info(self.out / train[0]["path"]).duration, 3.5)
        ref = self.home / "refs"
        self.lab("voice", "--work", self.work, "--out", ref, "--ref-only")
        self.assertFalse((ref / "metadata.csv").exists())
        shutil.copyfile(self.work / "inputs/talk.wav", self.work / "inputs/exam.wav")
        attempt = self.home / "leak"
        self.lab("voice", "--work", self.work, "--out", attempt, fail="重复")
        self.assertFalse(attempt.exists())

    def test_overlapping_clips_and_reused_prompts_are_rejected(self):
        voice_fixture(self.work)
        append(self.work / "clips.jsonl", id="twice", source="talk", file="talk.wav", start=1, end=4,
               text="这句不应出现。", review="accept")
        self.lab("voice", "--work", self.work, "--out", self.out, fail="重叠")
        text = (self.work / "clips.jsonl").read_text(encoding="utf-8")
        (self.work / "clips.jsonl").write_text(text.replace("围巾还在衣架上。", "门口，传来风声！"), encoding="utf-8")
        self.lab("voice", "--work", self.work, "--out", self.out, fail="逐字稿")

    def test_blind_listening_is_anonymous_loudness_matched_and_reversible(self):
        from backend.voice.audio_post import measure_lufs
        for question in ("rain", "snow"):
            scene = self.work / question
            scene.mkdir(parents=True)
            sound(scene / "baseline.wav", 262, .3)
            sound(scene / "candidate.wav", 330, .06)
        self.lab("blind", "--input", self.work, "--out", self.out)
        key = json.loads((self.out / "key.json").read_text(encoding="utf-8"))
        self.assertEqual(len(key["cases"]), 2)
        page = (self.out / "listen/index.html").read_text(encoding="utf-8")
        self.assertNotIn("candidate", page)
        self.assertNotIn("baseline", page)
        tracks = list((self.out / "listen").glob("*.wav"))
        self.assertEqual(len(tracks), 4)
        for path in tracks:
            audio, rate = sf.read(path)
            self.assertAlmostEqual(measure_lufs(audio, rate), -23, delta=.5)
            self.assertIn(path.name, page)

        form = {"round": key["round"], "submission": "test-1", "cases": {}}
        for case, question in key["cases"].items():
            options = question["options"]
            choice = next(code for code, row in options.items() if row["scheme"] == "candidate")
            ratings = {code: dict(identity=4 if code == choice else 3, natural=3, delivery=5, fault=code != choice)
                       for code in options}
            form["cases"][case] = {"choice": choice, "ratings": ratings}
        result = self.home / "ratings.json"
        write(result, form)
        args = ("score", "--key", self.out / "key.json", "--ratings", result)
        summary = self.lab(*args)
        self.assertEqual(summary["variants"]["candidate"]["preferred"], 2)
        self.assertEqual(summary["variants"]["baseline"]["faults"], 2)
        self.assertEqual(summary["variants"]["baseline"]["identity"], 3)
        self.lab(*args, result, fail="重复评分")
        write(result, {**form, "round": "another-round"})
        self.lab(*args, fail="评分轮次")
        ratings[choice]["natural"] = True
        write(result, form)
        self.lab(*args, fail="整数")
