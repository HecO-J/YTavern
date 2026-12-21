"""Tests for Phase 2 offline Qwen3 lyrics installer, persistent worker, unified stage-batched pipeline, and lyrics APIs."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import soundfile as sf
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routes import songs
from backend.services import song_store
from backend.services.vocal_separator import VocalSeparationManager
from tools.songs.prepare_demucs import python_exe


def make_wav_bytes(freq: float = 440.0, duration_s: float = 4.0) -> bytes:
    rate = 8000
    t = np.arange(int(rate * duration_s)) / rate
    sig = (0.3 * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    out = io.BytesIO()
    sf.write(out, sig, rate, format="WAV")
    return out.getvalue()


class LyricsPipelineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("backend.core.paths.USER_DATA_DIR", self.root))
        self.runtime = self.root / "songs_runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.manager = VocalSeparationManager(self.runtime)
        self.addCleanup(self.manager.close)

    def test_lyrics_worker_maps_tokens_to_lines_preserves_meta_and_chunks_long_audio(self):
        from tools.songs import lyrics_worker

        sung = [
            {"time_s": 10.0, "text": "春风吹过"},
            {"time_s": 14.0, "text": "Hello world!"},
        ]
        tokens = [
            {"text": "春", "start_s": 10.1, "end_s": 10.4},
            {"text": "风", "start_s": 10.4, "end_s": 10.8},
            {"text": "吹", "start_s": 10.8, "end_s": 11.2},
            {"text": "过", "start_s": 11.2, "end_s": 11.7},
            {"text": "Hello", "start_s": 14.0, "end_s": 14.5},
            {"text": "world", "start_s": 14.6, "end_s": 15.2},
        ]
        mapped = lyrics_worker.map_aligned_tokens_to_lines(sung, tokens)
        self.assertEqual(len(mapped), 2)
        self.assertEqual(mapped[0]["text"], "春风吹过")
        self.assertEqual(len(mapped[0]["words"]), 4)
        self.assertAlmostEqual(mapped[0]["words"][0]["start_s"], 10.1, places=2)
        self.assertEqual(mapped[1]["text"], "Hello world!")
        self.assertEqual(mapped[1]["words"][-1]["text"], "world!")

        # Long song (>260s) splits into bounded windows <= 260s
        long_lines = [{"time_s": float(i * 30), "text": f"第{i}句"} for i in range(12)]
        windows = lyrics_worker.chunk_alignment_windows(long_lines, duration_s=360.0, max_window_s=260.0)
        self.assertGreaterEqual(len(windows), 2)
        self.assertTrue(all((w["end_s"] - w["start_s"]) <= 265.0 for w in windows))
        self.assertEqual(sum(len(w["lines"]) for w in windows), 12)

    def test_lyrics_worker_batch_stdio_reuses_model_and_isolates_stdout(self):
        from tools.songs import lyrics_worker

        loads = {"n": 0}
        class FakeAligner:
            def align(self, audio_path, sung_lines, duration_s, on_progress):
                print("noisy qwen log that must not reach protocol stdout")
                on_progress(50)
                return [
                    {
                        "time_s": 1.0,
                        "end_s": 2.0,
                        "text": sung_lines[0]["text"],
                        "words": [{"start_s": 1.0, "end_s": 2.0, "text": sung_lines[0]["text"]}],
                    }
                ]

        def fake_load(task, device, models_dir, asr_model):
            loads["n"] += 1
            return FakeAligner()

        jobs = [
            {"id": "s1", "source": str(self.root / "a.wav"), "duration_s": 10.0, "meta_lines": [], "sung_lines": [{"time_s": 1.0, "text": "一句"}]},
            {"id": "s2", "source": str(self.root / "b.wav"), "duration_s": 10.0, "meta_lines": [], "sung_lines": [{"time_s": 1.0, "text": "二句"}]},
        ]
        stdin = io.StringIO("\n".join(json.dumps(j, ensure_ascii=False) for j in jobs) + "\n")
        stdout = io.StringIO()
        with patch.object(lyrics_worker, "_load_task_backend", side_effect=fake_load):
            lyrics_worker.run_batch_stdio("align", "cpu", self.runtime / "models", "Qwen3-ASR-1.7B", stdin=stdin, stdout=stdout)
        self.assertEqual(loads["n"], 1)
        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        done = [e for e in events if e.get("event") == "done"]
        self.assertEqual([e["id"] for e in done], ["s1", "s2"])
        self.assertIn("<00:01.00>一句<00:02.00>", done[0]["lrc"])

    def test_lyrics_installer_security_and_manifest_status(self):
        from backend.services import lyrics_installer
        from tools.songs.prepare_lyrics import read_lyrics_runtime

        script = self.root / "prepare_lyrics_fake.py"
        exe = python_exe(self.runtime)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.touch()
        script.write_text(f'''import json
from pathlib import Path
rt = Path({str(self.runtime)!r})
(rt / "runtime_manifest.json").write_text(json.dumps({{
    "schema": 2, "device": "cuda", "engines": ["roformer", "demucs"],
    "roformer_model": "vocals_mel_band_roformer.ckpt",
    "lyrics_installed": True, "asr_model": "Qwen3-ASR-0.6B",
    "aligner_model": "Qwen3-ForcedAligner-0.6B"
}}), encoding="utf-8")
''', encoding="utf-8")
        self.enterContext(patch.object(lyrics_installer, "SETUP_SCRIPT", script))
        inst = lyrics_installer.LyricsInstaller(self.runtime)
        self.addCleanup(inst.close)

        app = FastAPI()
        app.state.rt = SimpleNamespace(active_pack=SimpleNamespace(id="demo"))
        app.state.lyrics_installer = inst
        app.include_router(songs.router)
        client = self.enterContext(TestClient(app, base_url="http://localhost:8000", client=("127.0.0.1", 1234)))
        headers = {"X-Tavern-Install": "1", "Origin": "http://localhost:8000"}

        # Rejects invalid fields (extra=forbid) and invalid enum
        self.assertEqual(client.post("/api/songs/lyrics/install", headers=headers, json={"bad": 1}).status_code, 422)
        self.assertEqual(client.post("/api/songs/lyrics/install", headers=headers, json={"asr_size": "huge"}).status_code, 422)

        r = client.post("/api/songs/lyrics/install", headers=headers, json={"asr_size": "0.6b"})
        self.assertTrue(r.is_success, r.text)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = client.get("/api/songs/lyrics/install", headers=headers).json()
            if st["state"] == "ready":
                break
            time.sleep(0.05)
        self.assertEqual(st["state"], "ready")
        self.assertEqual(read_lyrics_runtime(self.runtime)["asr_model"], "Qwen3-ASR-0.6B")

    def test_unified_stage_batched_pipeline_and_lyrics_edit_restore_endpoints(self):
        exe = python_exe(self.runtime)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.touch()
        (self.runtime / "runtime_manifest.json").write_text(json.dumps({
            "schema": 2, "device": "cuda", "engines": ["roformer", "demucs"],
            "roformer_model": "vocals_mel_band_roformer.ckpt",
            "lyrics_installed": True, "asr_model": "Qwen3-ASR-1.7B",
            "aligner_model": "Qwen3-ForcedAligner-0.6B",
        }), encoding="utf-8")

        stage_log = self.root / "stages.txt"
        sep_worker = self.root / "fake_sep.py"
        sep_worker.write_text(f'''import json, sys
from pathlib import Path
import soundfile as sf
with Path({str(stage_log)!r}).open("a", encoding="utf-8") as fh: fh.write("spawn:separate\\n")
print(json.dumps({{"event": "ready", "model": "mel_band_roformer"}}), flush=True)
for line in sys.stdin:
    if not line.strip(): continue
    job = json.loads(line)
    data, sr = sf.read(job["source"], dtype="float32")
    sf.write(job["vocals_out"], data, sr, format="FLAC")
    sf.write(job["instrumental_out"], data, sr, format="FLAC")
    print(json.dumps({{"event": "done", "id": job["id"], "model": "mel_band_roformer"}}), flush=True)
''', encoding="utf-8")

        lrc_worker = self.root / "fake_lrc.py"
        lrc_worker.write_text(f'''import argparse, json, sys
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--batch-stdio", action="store_true")
p.add_argument("--task", required=True)
p.add_argument("--device", default="cpu")
p.add_argument("--models-dir", default="")
p.add_argument("--asr-model", default="")
a = p.parse_args()
with Path({str(stage_log)!r}).open("a", encoding="utf-8") as fh: fh.write(f"spawn:{{a.task}}\\n")
print(json.dumps({{"event": "ready", "model": a.task}}), flush=True)
for line in sys.stdin:
    if not line.strip(): continue
    job = json.loads(line)
    if a.task == "transcribe":
        lrc = "[00:01.00]自动生成第一句\\n[00:02.50]自动生成第二句\\n"
    else:
        lines = job.get("sung_lines") or [{{"time_s": 1.0, "text": "词"}}]
        parts = []
        for idx, ln in enumerate(lines):
            t0 = 1.0 + idx * 1.2
            txt = ln["text"]
            parts.append(f"[00:{{t0:05.2f}}]<00:{{t0:05.2f}}>{{txt}}<00:{{t0+0.8:05.2f}}>")
        lrc = "\\n".join(parts) + "\\n"
    print(json.dumps({{"event": "done", "id": job["id"], "lrc": lrc, "model": a.task}}, ensure_ascii=False), flush=True)
''', encoding="utf-8")

        s1 = song_store.add_song("demo", "no_lrc.wav", io.BytesIO(make_wav_bytes(440.0)))
        s2 = song_store.add_song("demo", "has_lrc.wav", io.BytesIO(make_wav_bytes(520.0)))
        song_store.set_lyrics("demo", s2["id"], "[00:01.00]原有歌词\n".encode("utf-8"))

        app = FastAPI()
        app.state.rt = SimpleNamespace(active_pack=SimpleNamespace(id="demo", name="Demo"))
        app.state.vocal_separator = self.manager
        app.include_router(songs.router)
        client = self.enterContext(TestClient(app))

        tts_events: list[str] = []
        self.manager.bind_tts_controller(
            pause_fn=lambda: (tts_events.append("pause"), True)[1],
            resume_fn=lambda: tts_events.append("resume"),
        )

        with patch("backend.services.vocal_separator.python_exe", return_value=Path(sys.executable)), \
             patch("backend.services.vocal_separator.SEPARATE_SCRIPT", sep_worker), \
             patch("backend.services.vocal_separator.LYRICS_SCRIPT", lrc_worker), \
             patch("backend.services.vocal_separator.choose_separation_device", return_value="cuda"):
            res = client.post(
                "/api/songs/batch",
                json={"action": "pipeline", "song_ids": [s1["id"], s2["id"]], "pause_tts_for_gpu": True},
            )
            self.assertTrue(res.is_success, res.text)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                st = client.get("/api/songs/separation_status").json()
                if not st["active_song_id"] and not st["queue"] and not st["tts_paused_for_gpu"]:
                    break
                time.sleep(0.05)

        # Stage-batched: 1 separate worker -> 1 transcribe worker -> 1 align worker; TTS paused once & resumed once!
        self.assertEqual(stage_log.read_text(encoding="utf-8").splitlines(), ["spawn:separate", "spawn:transcribe", "spawn:align"])
        self.assertEqual(tts_events, ["pause", "resume"])
        self.assertEqual(song_store.get_song("demo", s1["id"])["lyrics_mode"], "word")
        self.assertEqual(song_store.get_song("demo", s2["id"])["lyrics_mode"], "word")
        self.assertTrue(song_store.has_lyrics_backup("demo", s2["id"]))

        # Online edit twice + restore backup must still recover the original pre-AI/pre-edit lyrics
        r_edit = client.post(f"/api/songs/{s2['id']}/lyrics/edit", json={"text": "[00:01.00]手改歌词1\n", "align": False})
        self.assertTrue(r_edit.is_success, r_edit.text)
        r_edit2 = client.post(f"/api/songs/{s2['id']}/lyrics/edit", json={"text": "[00:01.00]手改歌词2\n", "align": False})
        self.assertTrue(r_edit2.is_success, r_edit2.text)
        self.assertEqual(client.get(f"/api/songs/{s2['id']}/lyrics").json()["lyrics"][0]["text"], "手改歌词2")
        r_restore = client.post(f"/api/songs/{s2['id']}/lyrics/restore")
        self.assertTrue(r_restore.is_success, r_restore.text)
        self.assertEqual(client.get(f"/api/songs/{s2['id']}/lyrics").json()["lyrics"][0]["text"], "原有歌词")

    def test_review_regressions_english_spaces_punctuation_silent_asr_and_plain_draft(self):
        from dataclasses import dataclass
        from backend.services import song_store
        from tools.songs import lyrics_worker

        # 1. English spaces & opening/standalone punctuation roundtrip without token desync
        sung = [
            {"time_s": 1.0, "text": "「春风」♪ — 吹过"},
            {"time_s": 5.0, "text": "Hello world!"},
        ]
        tokens = [
            {"text": "春", "start_s": 1.0, "end_s": 1.3},
            {"text": "风", "start_s": 1.3, "end_s": 1.6},
            {"text": "吹", "start_s": 2.0, "end_s": 2.4},
            {"text": "过", "start_s": 2.4, "end_s": 2.8},
            {"text": "Hello", "start_s": 5.0, "end_s": 5.5},
            {"text": "world", "start_s": 5.6, "end_s": 6.2},
        ]
        mapped = lyrics_worker.map_aligned_tokens_to_lines(sung, tokens)
        lrc_out = lyrics_worker._format_lrc_output([], mapped)
        reparsed = song_store.parse_lrc(lrc_out)
        self.assertEqual(reparsed[1]["text"], "Hello world!")
        # '吹' must still map to 2.0s (not consumed by standalone '♪' or '—')
        chui = [w for w in reparsed[0]["words"] if "吹" in w["text"]][0]
        self.assertAlmostEqual(chui["start_s"], 2.0, places=2)

        # 2. Silent chunk ASRTranscription(text="") must not emit dataclass repr strings
        @dataclass
        class _FakeASRItem:
            language: str = "Chinese"
            text: str = ""

        class _FakeASRModel:
            def __init__(self):
                self.calls = 0

            def transcribe(self, audio: str):
                self.calls += 1
                return [_FakeASRItem(text="" if self.calls == 1 else "你好世界")]

        backend = object.__new__(lyrics_worker._QwenTranscriberBackend)
        backend.model = _FakeASRModel()
        wav_path = self.root / "two_chunks.wav"
        wav_path.write_bytes(make_wav_bytes(duration_s=32.0))
        lines = backend.transcribe(wav_path, 32.0, lambda _p: None)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["text"], "你好世界")

        # 3. chunk_alignment_windows strictly <= max_window_s & language detector
        plain_long = [{"time_s": None, "text": f"第{i}句"} for i in range(40)]
        wins = lyrics_worker.chunk_alignment_windows(plain_long, 540.0, max_window_s=260.0)
        self.assertTrue(all(w["end_s"] - w["start_s"] <= 260.001 for w in wins))
        ts_gap = [{"time_s": 10.0, "text": "前奏句"}, {"time_s": 310.0, "text": "尾声句"}]
        wins_ts = lyrics_worker.chunk_alignment_windows(ts_gap, 600.0, max_window_s=260.0)
        self.assertTrue(all(w["end_s"] - w["start_s"] <= 260.001 for w in wins_ts))
        self.assertEqual(lyrics_worker._detect_aligner_language("ありがとう"), "Japanese")
        self.assertEqual(lyrics_worker._detect_aligner_language("안녕하세요"), "Korean")
        self.assertEqual(lyrics_worker._detect_aligner_language("春风吹"), "Chinese")
        self.assertEqual(lyrics_worker._detect_aligner_language("Hello world"), "English")

        # 4. Plain-text draft overrides old LRC in read_raw_lyrics and clears after set_lyrics
        song = song_store.add_song("demo", "draft.wav", io.BytesIO(make_wav_bytes(duration_s=3.0)), kind="song")
        song_store.set_lyrics("demo", song["id"], b"[00:01.00]\xe6\x97\xa7\xe6\xad\x8c\xe8\xaf\x8d\n")
        song_store.save_plain_lyrics_draft("demo", song["id"], "全新的纯文本歌词\n第二行\n")
        self.assertIn("全新的纯文本歌词", song_store.read_raw_lyrics("demo", song["id"]))
        self.assertTrue(song_store.has_lyrics_backup("demo", song["id"]))
        song_store.set_lyrics("demo", song["id"], b"[00:01.00]<00:01.00>\xe5\x85\xa8<00:01.50>\n", source="aligned", backup=True)
        self.assertNotIn("全新的纯文本歌词", song_store.read_raw_lyrics("demo", song["id"]))
        song_store.delete_subtrack("demo", song["id"], "lrc")
        self.assertFalse(song_store.has_lyrics_backup("demo", song["id"]))

    def test_vad_regions_sanitize_anomalies_and_reversible_dereverb(self):
        from tools.songs import lyrics_worker

        # 1. VAD detects two sung regions separated by silent intro & interlude
        rate = 8000
        silent_intro = np.zeros(rate * 5, dtype=np.float32)
        t1 = np.arange(rate * 4) / rate
        verse1 = (0.3 * np.sin(2 * np.pi * 440.0 * t1)).astype(np.float32)
        interlude = np.zeros(rate * 6, dtype=np.float32)
        t2 = np.arange(rate * 4) / rate
        verse2 = (0.3 * np.sin(2 * np.pi * 520.0 * t2)).astype(np.float32)
        sig = np.concatenate([silent_intro, verse1, interlude, verse2])
        vad_wav = self.root / "vad_song.wav"
        sf.write(vad_wav, sig, rate, subtype="PCM_16")
        regions = lyrics_worker.detect_vocal_regions(vad_wav, len(sig) / rate)
        self.assertEqual(len(regions), 2)
        self.assertGreater(regions[0][0], 4.0)
        self.assertLess(regions[0][1], 10.0)
        self.assertGreater(regions[1][0], 14.0)

        # 2. Sanitizer repairs 0.04s collapse bursts and 1.43s interlude smearing
        collapsed_line = {
            "time_s": 10.0,
            "end_s": 10.24,
            "text": "六字塌缩测试",
            "words": [
                {"start_s": 10.0 + i * 0.04, "end_s": 10.0 + (i + 1) * 0.04, "text": ch}
                for i, ch in enumerate("六字塌缩测试")
            ],
        }
        smeared_line = {
            "time_s": 20.0,
            "end_s": 31.44,
            "text": "间奏拉丝八个字啊",
            "words": [
                {"start_s": 20.0 + i * 1.43, "end_s": 20.0 + (i + 1) * 1.43, "text": ch}
                for i, ch in enumerate("间奏拉丝八个字啊")
            ],
        }
        fixed = lyrics_worker.sanitize_aligned_lines([collapsed_line, smeared_line], win_start_s=0.0, win_end_s=40.0)
        self.assertGreater(fixed[0]["end_s"] - fixed[0]["time_s"], 1.0)
        self.assertLess(fixed[1]["end_s"] - fixed[1]["time_s"], 5.0)

        # 2b. Sanitizer repairs intra-line interlude cliff (1 orphan char stranded 13s before the line body)
        cliff_line = {
            "time_s": 164.13,
            "end_s": 179.78,
            "text": "长辈在灯结彩相思",
            "words": [
                {"start_s": 164.13, "end_s": 164.45, "text": "长"},
                {"start_s": 177.09, "end_s": 177.35, "text": "辈"},
                {"start_s": 177.35, "end_s": 177.60, "text": "在"},
                {"start_s": 177.60, "end_s": 177.88, "text": "灯"},
                {"start_s": 177.88, "end_s": 178.15, "text": "结"},
                {"start_s": 178.15, "end_s": 178.42, "text": "彩"},
                {"start_s": 178.42, "end_s": 178.75, "text": "相"},
                {"start_s": 178.75, "end_s": 179.10, "text": "思"},
            ],
        }
        # Also repairs tight burst followed by a huge blank inside the same line (like Daxi line 25)
        tight_burst_line = {
            "time_s": 124.67,
            "end_s": 128.70,
            "text": "铃铛要拜拜拜拜啊啊",
            "words": [
                {"start_s": 124.67, "end_s": 124.71, "text": "铃"},
                {"start_s": 124.71, "end_s": 124.75, "text": "铛"},
                {"start_s": 124.75, "end_s": 124.79, "text": "要"},
                {"start_s": 124.79, "end_s": 124.83, "text": "拜"},
                {"start_s": 124.83, "end_s": 124.87, "text": "拜"},
                {"start_s": 124.87, "end_s": 124.91, "text": "拜"},
                {"start_s": 124.91, "end_s": 124.95, "text": "拜"},
                {"start_s": 125.30, "end_s": 125.34, "text": "啊"},
                {"start_s": 128.58, "end_s": 128.70, "text": "啊"},
            ],
        }
        fixed2 = lyrics_worker.sanitize_aligned_lines([tight_burst_line, cliff_line], win_start_s=120.0, win_end_s=181.0)
        # Tight burst expanded out of 0.04s collapse
        self.assertGreater(fixed2[0]["words"][6]["end_s"] - fixed2[0]["words"][0]["start_s"], 0.8)
        # Cliff line no longer spans 13 seconds between word 0 and word 1
        self.assertLess(fixed2[1]["words"][1]["start_s"] - fixed2[1]["words"][0]["start_s"], 1.0)

        # 3. Reversible de-reverb backup & restore on song_store
        song = song_store.add_song("demo", "reverb.wav", io.BytesIO(make_wav_bytes(duration_s=3.0)), kind="song")
        song = song_store.install_vocal("demo", song["id"], "v.wav", io.BytesIO(make_wav_bytes(freq=330.0, duration_s=3.0)))
        orig_vocal = song["vocal_audio"]
        dry = song_store.install_dereverbed_vocal("demo", song["id"], "dry.wav", io.BytesIO(make_wav_bytes(freq=660.0, duration_s=3.0)))
        self.assertTrue(dry["vocal_dereverbed"])
        self.assertEqual(dry["vocal_raw_backup"], orig_vocal)
        self.assertNotEqual(dry["vocal_audio"], orig_vocal)
        restored = song_store.restore_vocal_backup("demo", song["id"])
        self.assertFalse(restored["vocal_dereverbed"])
        self.assertEqual(restored["vocal_raw_backup"], "")
        self.assertEqual(restored["vocal_audio"], orig_vocal)

        # 4. Lyrics-only batch import matches decorated song titles, overwrites with backup, and supports .txt + GBK
        dec_song = song_store.add_song("demo", "大喜 - 歌手A&乐团B.wav", io.BytesIO(make_wav_bytes(duration_s=3.0)), kind="song")
        song_store.set_lyrics("demo", dec_song["id"], "[00:01.00]旧版错词\n".encode("utf-8"))
        matched = song_store.find_song_for_lrc("demo", "大喜")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], dec_song["id"])
        gbk_lrc = "[00:02.00]喜鹊叫闹红烛\n".encode("gb18030")
        imported = song_store.import_lyrics_bytes("demo", dec_song["id"], gbk_lrc, backup=True)
        self.assertFalse(imported["plain_draft"])
        self.assertTrue(song_store.has_lyrics_backup("demo", dec_song["id"]))
        self.assertEqual(song_store.lyrics("demo", dec_song["id"])[0]["text"], "喜鹊叫闹红烛")
        plain = song_store.import_lyrics_bytes("demo", dec_song["id"], "纯文本第一行\n纯文本第二行\n".encode("utf-8"), backup=True)
        self.assertTrue(plain["plain_draft"])
        self.assertIn("纯文本第一行", song_store.read_raw_lyrics("demo", dec_song["id"]))

    def test_credit_header_filter_repeat_window_split_and_drift_repair(self):
        from tools.songs import lyrics_worker

        # 1. All intro title-artist and instrument/studio credit lines are marked is_meta; real lyrics & cues stay sung
        raw_lrc = "\n".join([
            "[00:00.00]大喜 - 歌手A/乐团B",
            "[00:02.00]词：作词甲",
            "[00:03.00]小提琴：乐手乙",
            "[00:03.00]唢呐：乐手丙",
            "[00:04.00]人声编辑：歌手A",
            "[00:05.00]混音室：Hi Music Studio",
            "[00:05.00]母带处理：Engineer X/Engineer Y",
            "[00:06.00]母带工作室：Mastering Lab",
            "[00:06.50]奇特职位：某人",
            "[00:08.00]喜鹊叫闹",
            "[00:11.00]合：来添红烛",
            "[02:55.00]版权运营：某音乐公司",
        ]) + "\n"
        meta, sung = song_store.extract_alignment_lines(raw_lrc)
        self.assertEqual([s["text"] for s in sung], ["喜鹊叫闹", "合：来添红烛"])
        self.assertEqual(len(meta), 10)

        # 2. Repeated lines separated by VAD silences must split into individual tight windows
        rep_lines = [
            {"time_s": 146.0, "text": "摆摆摆"},
            {"time_s": 150.0, "text": "摆摆摆"},
            {"time_s": 154.0, "text": "摆摆摆"},
            {"time_s": 157.0, "text": "摆摆摆"},
        ]
        vad = [(146.17, 148.68), (149.97, 152.53), (153.82, 156.38), (157.67, 160.28)]
        wins = lyrics_worker.chunk_alignment_windows(rep_lines, 181.2, max_window_s=45.0, vocal_regions=vad)
        self.assertEqual(len(wins), 4)
        for w, (r_st, r_en) in zip(wins, vad):
            self.assertEqual(len(w["lines"]), 1)
            self.assertLessEqual(w["start_s"], r_st)
            self.assertGreaterEqual(w["end_s"], r_en)
            self.assertLess(w["end_s"] - w["start_s"], 4.5)

        # 3. Stretched single-word cliff (e.g. char 1 stretched 2.24s across a gap) is repaired
        stretched_line = {
            "time_s": 51.64,
            "end_s": 55.96,
            "text": "一拜同心邀山水",
            "words": [
                {"start_s": 51.64, "end_s": 51.88, "text": "一"},
                {"start_s": 51.88, "end_s": 54.12, "text": "拜"},
                {"start_s": 54.12, "end_s": 54.60, "text": "同"},
                {"start_s": 54.60, "end_s": 55.00, "text": "心"},
                {"start_s": 55.00, "end_s": 55.30, "text": "邀"},
                {"start_s": 55.30, "end_s": 55.60, "text": "山"},
                {"start_s": 55.60, "end_s": 55.96, "text": "水"},
            ],
        }
        repaired_stretch = lyrics_worker.sanitize_aligned_lines([stretched_line], win_start_s=50.0, win_end_s=57.0)
        self.assertGreater(repaired_stretch[0]["time_s"], 53.2)
        self.assertLess(repaired_stretch[0]["words"][2]["start_s"] - repaired_stretch[0]["words"][1]["start_s"], 0.6)

        # 4. Drift self-check locally re-aligns drifted lines and falls back to voiced span when local aligner collapses
        src_outro = [
            {"time_s": 164.0, "text": "沾了粉黛"},
            {"time_s": 167.0, "text": "张灯结彩"},
            {"time_s": 171.0, "text": "看新人羞涩相对拜"},
        ]
        bad_aligned = [
            {
                "time_s": 164.16, "end_s": 165.68, "text": "沾了粉黛",
                "words": [{"start_s": 164.16 + k * 0.38, "end_s": 164.54 + k * 0.38, "text": ch} for k, ch in enumerate("沾了粉黛")],
            },
            {
                "time_s": 171.48, "end_s": 174.84, "text": "张灯结彩",
                "words": [
                    {"start_s": 171.48, "end_s": 174.72, "text": "张"},
                    {"start_s": 174.72, "end_s": 174.76, "text": "灯"},
                    {"start_s": 174.76, "end_s": 174.80, "text": "结"},
                    {"start_s": 174.80, "end_s": 174.84, "text": "彩"},
                ],
            },
            {
                "time_s": 177.12, "end_s": 180.74, "text": "看新人羞涩相对拜",
                "words": [{"start_s": 177.12 + k * 0.45, "end_s": 177.57 + k * 0.45, "text": ch} for k, ch in enumerate("看新人羞涩相对拜")],
            },
        ]
        calls: list[str] = []

        def fake_single(src_ln: dict, s0: float, s1: float) -> dict:
            calls.append(src_ln["text"])
            if src_ln["text"] == "张灯结彩":
                return {
                    "time_s": 167.4, "end_s": 170.6, "text": "张灯结彩",
                    "words": [{"start_s": 167.4 + k * 0.8, "end_s": 168.2 + k * 0.8, "text": ch} for k, ch in enumerate("张灯结彩")],
                }
            # Simulate local aligner still collapsing into silence -> must trigger voiced-span fallback!
            return {
                "time_s": 177.5, "end_s": 180.5, "text": src_ln["text"],
                "words": [{"start_s": 177.5, "end_s": 177.54, "text": ch} for ch in src_ln["text"]],
            }

        repaired = lyrics_worker.repair_drifted_lines(
            bad_aligned,
            src_outro,
            [(163.87, 178.28)],
            181.24,
            align_single_fn=fake_single,
        )
        self.assertEqual(calls, ["张灯结彩", "看新人羞涩相对拜"])
        self.assertAlmostEqual(repaired[1]["time_s"], 167.4, places=1)
        self.assertGreaterEqual(repaired[2]["time_s"], 170.5)
        self.assertLessEqual(repaired[2]["end_s"], 178.35)
