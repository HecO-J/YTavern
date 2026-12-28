"""Regression checks for session cancellation, delayed synthesis and manual sentence re-voicing."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.core.events import TurnEpochGuard


class TurnEpochTests(unittest.TestCase):
    def test_cancel_after_text_producer_has_gone_still_reaches_speech_worker(self):
        import gc
        for stop in ("switch", "next", "stop"):
            with self.subTest(stop=stop):
                guard = TurnEpochGuard()
                turn, _, producer = guard.next_turn("A", kind="chat")
                speech = producer.speech_cancel
                guard.release_turn(turn)
                del producer
                gc.collect()
                self.assertFalse(speech.is_set())
                if stop == "switch":
                    guard.stop_voice()
                elif stop == "next":
                    guard.next_turn("A")
                else:
                    guard.stop_turn("A")
                self.assertTrue(speech.is_set())

    def test_overlapping_sessions_only_cancel_their_own_work(self):
        guard = TurnEpochGuard()
        first, first_epoch, first_signal = guard.next_turn("A")
        other, other_epoch, other_signal = guard.next_turn("B")
        self.assertEqual((first_epoch, other_epoch), (1, 1))
        self.assertFalse(first_signal.is_set())
        self.assertFalse(guard.is_valid("A", other, first_epoch))
        self.assertFalse(guard.is_valid("new", first, 0))

        replacement, epoch, signal = guard.next_turn("A")
        self.assertTrue(first_signal.is_set())
        guard.release_turn(first)
        self.assertFalse(guard.is_valid("A", first, first_epoch))
        self.assertFalse(guard.is_valid("A", first, epoch))
        self.assertTrue(guard.is_valid("A", replacement, epoch))
        self.assertEqual(guard.abort_session("B"), other_epoch + 1)
        self.assertTrue(other_signal.is_set())
        self.assertFalse(signal.is_set())
        self.assertTrue(guard.is_valid("A", replacement, epoch))

    def test_released_producer_can_finish_audio_until_its_own_next_turn_or_abort(self):
        for action in ("replace", "abort"):
            with self.subTest(action=action):
                guard = TurnEpochGuard()
                old, old_epoch, queued_audio = guard.next_turn("A")
                guard.release_turn(old)
                other, other_epoch, other_audio = guard.next_turn("B")
                self.assertTrue(guard.is_valid("A", old, old_epoch))
                self.assertFalse(queued_audio.is_set())
                if action == "replace":
                    current, epoch, current_audio = guard.next_turn("A")
                    guard.release_turn(old)
                    self.assertTrue(guard.is_valid("A", current, epoch))
                    self.assertFalse(current_audio.is_set())
                else:
                    self.assertEqual(guard.abort_session("A"), old_epoch + 1)
                self.assertTrue(queued_audio.is_set())
                self.assertFalse(guard.is_valid("A", old, old_epoch))
                self.assertTrue(guard.is_valid("B", other, other_epoch))
                self.assertFalse(other_audio.is_set())

    @unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"), "语音队列集成用例使用旧版应用的 Python 环境")
    def test_speech_worker_completes_after_release_and_accepts_manual_sentence_reroll(self):
        import numpy as np
        from backend.llm.stream_parser import DirectorSegment
        from backend.storage.db import TavernDB
        from backend.voice.base import EmotionRecipe, SynthesizedClip
        with patch("backend.core.logging_setup.setup_logging"):
            from backend.services.voice_service import enqueue_swipe_synthesis
            from backend.voice.speech_pipeline import SpeechPipeline

        guard = TurnEpochGuard()
        started = threading.Event()
        resume = threading.Event()
        ready = queue.Queue()
        requests = []

        def synthesize(**kwargs):
            requests.append((kwargs["seed"], kwargs["speed"]))
            started.set()
            if not resume.wait(5):
                raise TimeoutError("测试未放行 TTS")
            return SynthesizedClip(16000, np.zeros(320, dtype=np.float32), 20)

        def publish(session_id, payload):
            if payload["type"] in {"segment_ready", "tts_error"}:
                ready.put((session_id, payload))

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = TavernDB(root / "fixture.db")
            db.create_session("A", "branch", greeting_text="合成测试句。")
            with db.connect() as conn:
                message_id, swipe_id = conn.execute("SELECT message_id, id FROM swipes").fetchone()
            engine = SimpleNamespace(synthesize_sentence=synthesize)
            broker = SimpleNamespace(publish_threadsafe=publish)
            with patch("backend.voice.speech_pipeline.AUDIO_CACHE_DIR", root / "audio_cache"), \
                 patch("backend.voice.speech_pipeline.list_soundboard_clips", return_value={}), \
                 patch("backend.services.voice_service.load_user_config", return_value={}):
                recipe = EmotionRecipe("default_warm", "聊天", "reference.wav", "参考", default_speed=0.98)
                pipeline = SpeechPipeline(engine, {recipe.id: recipe}, db, broker, guard)
                try:
                    turn, epoch, event = guard.next_turn("A")
                    segment = DirectorSegment(2, "合成测试句。", "合成测试句。", intent="invite")
                    pipeline.enqueue_segment("A", "branch", message_id, swipe_id, turn, epoch, event, segment)
                    self.assertTrue(started.wait(5))
                    guard.release_turn(turn)
                    other, other_epoch, other_signal = guard.next_turn("B")
                    resume.set()
                    session, finished = ready.get(timeout=5)
                    self.assertEqual((session, finished["type"], finished["turn_id"]), ("A", "segment_ready", turn))
                    self.assertEqual(finished["intent"], "invite")

                    runtime = SimpleNamespace(pipeline=pipeline, tts_ready=True, db=db, guard=guard)
                    reroll = enqueue_swipe_synthesis(runtime, "A", message_id, swipe_id, single_seg_idx=2,
                                                     fixed_seed=0, speed_override=1.0)
                    session, finished = ready.get(timeout=5)
                    self.assertEqual((session, finished["type"], finished["revision"]), ("A", "segment_ready", 1))
                    self.assertEqual(finished["turn_id"], reroll["turn_id"])
                    self.assertTrue(finished["is_reroll"])
                    self.assertEqual(finished["intent"], "invite")
                    self.assertEqual(requests, [(44, None), (0, 1.0)])
                    with db.connect() as conn:
                        seeds = conn.execute("SELECT seed FROM speech_segments WHERE swipe_id=? ORDER BY revision",
                                             (swipe_id,)).fetchall()
                    self.assertEqual([row[0] for row in seeds], [44, 0])
                    self.assertFalse(other_signal.is_set())
                    self.assertTrue(guard.is_valid("B", other, other_epoch))
                finally:
                    resume.set()
                    pipeline.stop()

    @unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"), "需要声音文件读写依赖")
    def test_old_checkpoint_and_reroll_survive_full_reread(self):
        import numpy as np
        import soundfile as sf
        from backend.core import asset_store
        from backend.storage.db import TavernDB, utc_now_iso
        from backend.storage.repositories import MessageRepository, SessionRepository
        from backend.voice.base import EmotionRecipe, SynthesizedClip
        with patch("backend.core.logging_setup.setup_logging"):
            from backend.services.voice_service import enqueue_swipe_synthesis
            from backend.voice.speech_pipeline import SpeechPipeline

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "audio_cache"
            cache.mkdir()
            presets = root / "overrides"
            presets.mkdir()
            db = TavernDB(root / "legacy.db")
            db.create_session("old", "main", greeting_text="[emo:default_warm]还在打 WOW 吗？")
            with db.connect() as conn:
                message, swipe = conn.execute("SELECT message_id, id FROM swipes").fetchone()
                name = f"{swipe}_seg001_r0.wav"
                # Reopen an actual earlier table containing a saved segment with no intent column.
                conn.execute("ALTER TABLE speech_segments DROP COLUMN intent")
                conn.execute(
                    """INSERT INTO speech_segments (id, swipe_id, seg_idx, display_text, tts_text, audio_rel_path, created_at)
                       VALUES ('old_seg', ?, 1, '还在打 WOW 吗？', '还在打 魔兽 吗？', ?, ?)""",
                    (swipe, "audio_cache/" + name, utc_now_iso()),
                )
            sf.write(str(cache / name), np.full(160, -0.1), 16000, subtype="PCM_16")
            original = (cache / name).read_bytes()
            db = TavernDB(db.db_path)
            sessions = SessionRepository(db)
            sessions.update_session("old", {"is_test_session": True})
            checkpoint = sessions.fork_branch("old", "另存这一版", is_checkpoint=True, switch_to=False)
            ready = queue.Queue()

            def publish(session, payload):
                if payload["type"] in ("segment_ready", "tts_error"):
                    ready.put(payload)

            def synthesize(**args):
                # Different seeds produce audibly different PCM without starting a model.
                return SynthesizedClip(16000, np.full(160, args["seed"] / 100.0, dtype=np.float32), 10)

            recipe = EmotionRecipe("default_warm", "聊天", "ref.wav", "参考")
            from backend.core.character_pack import resolve_active_character_pack, resolve_pack_preset_path
            pack = resolve_active_character_pack({"active_character_id": "_template"}, user_data_dir=root)
            # Keep the pronunciation fixture independent of any installed character.
            (presets / f"{pack.default_preset_id}.json").write_text(json.dumps({"regex_rules": [
                {"scope": "tts", "pattern": "WOW", "replacement": "魔兽"},
            ]}), encoding="utf-8")
            base_presets = resolve_pack_preset_path(pack, pack.default_preset_id).parent
            guard = TurnEpochGuard()
            with patch("backend.voice.speech_pipeline.AUDIO_CACHE_DIR", cache), \
                 patch("backend.voice.speech_pipeline.list_soundboard_clips", return_value={}), \
                 patch("backend.services.voice_service.load_user_config", return_value={}), \
                 patch.dict(asset_store.DOMAIN_DIRS, {"presets": (base_presets, presets)}):
                pipe = SpeechPipeline(SimpleNamespace(synthesize_sentence=synthesize), {recipe.id: recipe}, db,
                                      SimpleNamespace(publish_threadsafe=publish), guard)
                runtime = SimpleNamespace(db=db, pipeline=pipe, tts_ready=True, guard=guard)

                def reread(seed, **options):
                    ticket = enqueue_swipe_synthesis(runtime, "old", message, swipe, fixed_seed=seed, **options)
                    packet = ready.get(timeout=5)
                    self.assertEqual((packet["type"], packet["turn_id"]), ("segment_ready", ticket["turn_id"]))
                    return packet

                try:
                    first = reread(1, single_seg_idx=1)
                    self.assertEqual((first["revision"], first["intent"], first["tts_text"]), (1, "", "还在打 魔兽 吗？"))
                    first_file = cache / Path(first["audio_url"]).name
                    first_bytes = first_file.read_bytes()
                    MessageRepository(db).patch_message(message, raw_content="[emo:default_warm|intent:invite]再打一局 WOW 吗？")
                    second = reread(2)
                    self.assertEqual((second["revision"], second["intent"], second["tts_text"]), (2, "invite", "再打一局 魔兽 吗？"))
                    current = sessions.get_session_detail("old", "main")["messages"][0]["swipes"][0]["segments"][0]
                    stored = sessions.get_session_detail("old", checkpoint)["messages"][0]["swipes"][0]["segments"][0]
                    self.assertEqual((current["revision"], current["audio_url"], current["intent"]), (2, second["audio_url"], "invite"))
                    self.assertEqual((stored["revision"], stored["audio_url"], stored["intent"]), (0, "/api/audio/" + name, ""))
                    self.assertEqual((cache / name).read_bytes(), original)
                    self.assertEqual(first_file.read_bytes(), first_bytes)
                    self.assertNotEqual((cache / Path(second["audio_url"]).name).read_bytes(), first_bytes)

                    (presets / "custom.json").write_text(json.dumps({"regex_rules": [
                        {"scope": "tts", "pattern": "WOW", "replacement": "自定义读法"},
                    ]}), encoding="utf-8")
                    sessions.update_session("old", {"preset_id": "custom"})
                    third = reread(3)
                    self.assertEqual((third["revision"], third["tts_text"]), (3, "再打一局 自定义读法 吗？"))
                finally:
                    pipe.stop()

    @unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"), "需要声音文件读写依赖")
    def test_concurrent_publications_and_failed_writes_preserve_existing_files(self):
        import numpy as np
        import soundfile as sf
        from backend.llm.stream_parser import DirectorSegment
        from backend.storage.db import TavernDB
        with patch("backend.core.logging_setup.setup_logging"):
            from backend.voice.speech_pipeline import SpeechPipeline, _TTSTask

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "audio_cache"
            cache.mkdir()
            db = TavernDB(root / "concurrent.db")
            db.create_session("one", "branch", greeting_text="你好。")
            with db.connect() as conn:
                msg, swipe = conn.execute("SELECT message_id,id FROM swipes").fetchone()
            orphan = cache / f"{swipe}_seg001_r0.wav"
            orphan.write_bytes(b"existing unindexed recording")
            target = SimpleNamespace(db=db, _publish_new_wav=SpeechPipeline._publish_new_wav)

            def persist(seed, swipe_id=swipe):
                task = _TTSTask("one", "branch", msg, swipe_id, seed, 1, threading.Event(),
                                DirectorSegment(1, "你好。", "你好。"), seed=seed)
                pcm = np.full(160, seed / 100.0, dtype=np.float32)
                url = SpeechPipeline._persist_wav_bytes(target, task, pcm, 16000, 10, "default_warm")
                return task.revision, url

            with patch("backend.voice.speech_pipeline.AUDIO_CACHE_DIR", cache):
                gate = threading.Barrier(2)

                def simultaneous(seed):
                    gate.wait(5)
                    return persist(seed)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    publications = list(pool.map(simultaneous, (1, 2)))
                self.assertEqual(sorted(rev for rev, _ in publications), [1, 2])
                self.assertEqual(len({url for _, url in publications}), 2)
                for seed, (_, url) in zip((1, 2), publications):
                    pcm, rate = sf.read(str(cache / Path(url).name))
                    self.assertEqual((rate, len(pcm)), (16000, 160))
                    self.assertAlmostEqual(float(pcm.mean()), seed / 100.0, places=4)
                self.assertEqual(orphan.read_bytes(), b"existing unindexed recording")

                def hashes():
                    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in cache.iterdir()}

                before = hashes()

                def failed_encoder(stream, *args, **kwargs):
                    stream.write(b"incomplete")
                    raise OSError("mock disk full")

                with patch("backend.voice.speech_pipeline.sf.write", side_effect=failed_encoder), self.assertRaises(OSError):
                    persist(3)
                publish_call = "os.rename" if os.name == "nt" else "os.link"
                with patch(publish_call, side_effect=OSError("mock publish failure")), self.assertRaises(OSError):
                    persist(3)
                with self.assertRaises(sqlite3.IntegrityError):
                    persist(3, "a_swipe_deleted_during_synthesis")
                connect = db.connect

                @contextmanager
                def lose_commit():
                    with connect() as conn:
                        yield conn
                        raise sqlite3.OperationalError("mock failure at commit")

                with patch.object(db, "connect", lose_commit), self.assertRaises(sqlite3.OperationalError):
                    persist(3)
                self.assertEqual(hashes(), before)
                with db.connect() as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM speech_segments").fetchone()[0], 2)
                self.assertEqual(persist(3)[0], 3)


if __name__ == "__main__":
    unittest.main()
