"""Conversation policy regressions, with private temporary data and no audio or model I/O."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.prompt.preset_manager import estimate_tokens_offline
from backend.services.singing_director import (
    DEFAULT_COOLDOWN_MIN, acknowledge_song, issue_song_cue, latest_song_note, prepare_song_turn,
    resolve_turn_cue, songbook_prompt, unavailable_song_notice,
)
from backend.storage.db import TavernDB


class SingingIntentTests(unittest.TestCase):
    def setUp(self):
        tempdir = self.enterContext(tempfile.TemporaryDirectory())
        self.db = TavernDB(Path(tempdir) / "scope.db")
        self.rt = SimpleNamespace(db=self.db, song_runtime_id="test")
        self.chat_a = "chat-a"
        self.db.create_session(self.chat_a, "branch-a", character_id="singer")
        self.db.create_session("chat-b", "branch-b", character_id="singer")
        self.songs = [
            dict(id=sid, character_id="singer", title=title, kind="song", full_audio="f.wav",
                 vocal_audio="v.wav", highlight_start_s=12, highlight_end_s=32, duration_s=60,
                 vocal_gain_db=-2.3, highlight_candidates=[dict(start_s=12, end_s=32), dict(start_s=36, end_s=52)])
            for sid, title in (("s1", "晚风"), ("s2", "青鸟"))
        ]

    def plan(self, text, history=(), prefs=None, source="chat", branch="a", cutoff=None, **options):
        return prepare_song_turn(
            self.db, self.songs, prefs or {}, character_id="singer", session_id=f"chat-{branch}",
            branch_id=f"branch-{branch}", cutoff=cutoff, history=[*history, text],
            request=text, turn_source=source, **options,
        )

    def pick(self, turn, ref="s1", mode="full"):
        return resolve_turn_cue(turn, self.songs, (ref, mode), "好呀。", "", "chat")

    def issue(self, spontaneous=True, request="", after_line="", branch="a"):
        return issue_song_cue(
            self.rt, dict(song_id="s1", title="晚风", mode="acapella", start_s=12, end_s=32),
            session_id=f"chat-{branch}", branch_id=f"branch-{branch}", character_id="singer",
            turn_id=8, epoch=1, playback_client="local", spontaneous=spontaneous,
            request_text=request, after_line=after_line,
        )

    def acknowledge(self, cue, played=20, outcome="completed"):
        return acknowledge_song(
            self.db, self.rt.song_runtime_id, outcome=outcome, played_s=played,
            **{k: cue[k] for k in ("cue_id", "character_id", "session_id", "branch_id",
                                   "playback_client", "song_id", "mode")},
        )

    def test_denial_and_ordinary_conversation_suppress_even_an_incorrect_model_tag(self):
        for text in ("这首歌很好听", "你会唱《晚风》吗", "刚才她唱的歌真好听", "别再唱了", "让我静静",
                     "我想听你说说《晚风》的歌词是什么意思", "哼！", "这首音乐听着不开心", "别唱整首了",
                     "不想听《晚风》", "要不要听我唱《晚风》？", "我再唱一首给你听"):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertFalse(plan.allowed)
                self.assertIsNone(self.pick(plan))
                self.assertNotIn("[sing:", songbook_prompt(self.songs, {}, plan))

    def test_ordinary_rounds_omit_the_index_and_catalogue_questions_never_invite_playback(self):
        for text in ("早上好呀", "我喜欢《晚风》", "不要唱《青鸟》了", "我今天整理了自己的歌单", "我喜欢你的歌单"):
            with self.subTest(text=text):
                prompt = songbook_prompt(self.songs, {}, self.plan(text))
                self.assertNotIn("晚风", prompt)
                self.assertNotIn("青鸟", prompt)
                self.assertNotIn("[sing:", prompt)
        for text in ("看看歌单", "你能唱哪些歌？", "你会唱什么歌？", "有什么歌可以点？", "点歌台里有哪些歌？",
                     "听着音乐心情真好，看看你的歌单"):
            with self.subTest(text=text):
                turn = self.plan(text)
                self.assertFalse(turn.allowed)
                prompt = songbook_prompt(self.songs, {}, turn)
                self.assertIn("晚风", prompt)
                self.assertIn("青鸟", prompt)
                self.assertNotIn("[sing:", prompt)
        self.songs[1]["aliases"] = ["飞鸟"]
        for text in ("你会唱《飞鸟》吗？", "歌单里有青鸟吗？"):
            prompt = songbook_prompt(self.songs, {}, self.plan(text))
            self.assertIn("青鸟", prompt)
            self.assertNotIn("晚风", prompt)
            self.assertNotIn("[sing:", prompt)
        unknown = songbook_prompt(self.songs, {}, self.plan("你会唱《晚风吹》吗？"))
        self.assertNotIn("晚风", unknown)
        self.assertIn("未找到", unknown)

    def test_budget_preserves_the_requested_song_and_original_number_at_the_end_of_a_large_index(self):
        self.songs += [dict(self.songs[0], id=f"extra-{i}", title=f"候选曲目{i}") for i in range(500)]
        self.songs[-1].update(title="半山雪", aliases=["雪山", "多余别名" * 300])
        turn = self.plan("请清唱《雪山》")
        prompt = songbook_prompt(self.songs, {}, turn, budget=500)
        self.assertLessEqual(estimate_tokens_offline(prompt), 500)
        row, = json.loads(prompt.splitlines()[-1])
        self.assertEqual((row["no"], row["曲名"]), (502, "半山雪"))
        self.assertIn("acapella", prompt)
        small = songbook_prompt(self.songs, {}, turn, budget=32)
        self.assertLessEqual(estimate_tokens_offline(small), 32)
        self.assertIn("[sing:502|mode:acapella]", small)
        self.assertEqual(songbook_prompt(self.songs, {}, turn, budget=0), "")
        with patch("backend.services.singing_director.json.dumps", wraps=json.dumps) as encode:
            compact = songbook_prompt(self.songs, {}, self.plan("请唱一首歌"), budget=96)
            self.assertLessEqual(encode.call_count, 2)
            self.assertIn("[sing:1|mode:full]", compact)
            self.assertLessEqual(estimate_tokens_offline(compact), 96)
        for text in ("看看歌单", "请唱一首歌吧"):
            prompt = songbook_prompt(self.songs, {}, self.plan(text), budget=500)
            self.assertLessEqual(estimate_tokens_offline(prompt), 500)
            rows = json.loads(prompt.splitlines()[-1])
            self.assertGreater(len(rows), 0)
            self.assertLess(len(rows), len(self.songs))
            self.assertIn("部分", prompt)
        catalogue = songbook_prompt(self.songs, {}, self.plan("你的歌单一共有多少首歌？"))
        self.assertIn("共 502 首", catalogue)

    def test_song_index_prioritizes_preferences_and_only_offers_eligible_spontaneous_songs(self):
        self.songs.append(dict(self.songs[1], id="s3", title="繁星", allow_spontaneous=False))
        turn = self.plan("请唱一首歌", ["我喜欢《繁星》", "我不想听《青鸟》"])
        prompt = songbook_prompt(self.songs, {}, turn)
        self.assertEqual([s["no"] for s in json.loads(prompt.splitlines()[-1])], [3, 1])
        turn = self.plan("听着这段旋律心情真好", ["我喜欢《繁星》"])
        prompt = songbook_prompt(self.songs, {}, turn)
        self.assertTrue(turn.spontaneous)
        self.assertNotIn("繁星", prompt)
        self.assertIn("晚风", prompt)

    def test_history_switch_disables_previous_playback_and_past_taste_without_blocking_current_requests(self):
        self.acknowledge(self.issue(False))
        history = ["我喜欢《晚风》", "以后不要再唱《青鸟》"]
        turn = self.plan("再唱一遍", history, history_enabled=False)
        self.assertIsNone(turn.previous)
        self.assertFalse(turn.allowed)
        self.assertFalse(turn.preferences)
        self.assertFalse(self.plan("听着这段旋律心情真好", history_enabled=False).allowed)
        self.assertNotIn("晚风", songbook_prompt(self.songs, {}, turn))
        direct = self.plan("请唱《青鸟》", history, history_enabled=False)
        self.assertEqual(self.pick(direct)["song_id"], "s2")

    def test_spacing_is_scoped_and_does_not_turn_interruptions_into_dislike(self):
        self.songs.append(dict(self.songs[0], id="s3", title="长街"))
        self.acknowledge(self.issue(False), played=4, outcome="barge_in")
        turn = self.plan("唱首歌吧")
        self.assertEqual(turn.preferences, {})
        self.assertEqual(turn.recent_plays, [])
        self.assertEqual(self.pick(turn, "s1")["song_id"], "s1")
        self.assertEqual(self.pick(self.plan("再唱一遍"))["song_id"], "s1")
        self.assertEqual(self.pick(self.plan("唱首歌吧", branch="b"))["song_id"], "s1")
        self.acknowledge(issue_song_cue(
            self.rt, dict(song_id="s2", title="青鸟", mode="full", start_s=0, end_s=40),
            session_id=self.chat_a, branch_id="branch-a", character_id="singer",
            turn_id=9, epoch=2, playback_client="local"))
        turn = self.plan("唱首歌吧")
        self.assertEqual([row["no"] for row in json.loads(songbook_prompt(self.songs, {}, turn).splitlines()[-1])],
                         [1, 3])
        self.assertEqual(self.pick(turn, "s1")["song_id"], "s1")
        self.assertIsNone(self.pick(turn, "s2"))

    def test_stopping_after_two_seconds_does_not_penalize_the_track(self):
        self.acknowledge(self.issue(False), played=2, outcome="stopped")
        turn = self.plan("唱首歌吧")
        self.assertEqual(turn.recent_plays, [])
        self.assertEqual(self.pick(turn, "s1")["song_id"], "s1")

    def test_negative_genres_are_excluded_from_both_prompt_and_playback(self):
        self.songs[0]["style"] = "摇滚"
        self.songs[1]["genre"] = "民谣"
        for constraint in ("避开摇滚", "不要摇滚", "别唱摇滚", "不想听摇滚", "不要唱摇滚的歌",
                           "避开摇滚和爵士", "不要摇滚风格的歌曲"):
            with self.subTest(constraint=constraint):
                turn = self.plan("唱首歌吧，" + constraint, ["我喜欢摇滚"])
                self.assertTrue(turn.allowed)
                self.assertNotIn("晚风", songbook_prompt(self.songs, {}, turn))
                self.assertIsNone(self.pick(turn, "s1"))
                self.assertEqual(self.pick(turn, "s2")["song_id"], "s2")
        self.assertFalse(self.plan("别唱摇滚").allowed)
        self.assertIsNone(self.pick(self.plan("唱首歌吧，避开民谣"), "s2"))
        self.assertIsNone(self.pick(self.plan("唱首歌吧，避开摇滚和民谣"), "s2"))
        self.assertEqual(self.pick(self.plan("唱首摇滚的歌吧"))["song_id"], "s1")

    def test_confirmed_profile_and_scene_tags_rank_without_leaking_disabled_sources(self):
        slots = [dict(status="active", slot_type="long_term_trait", content="用户喜欢《青鸟》"),
                 dict(status="draft", slot_type="hard_fact", content="用户不喜欢《晚风》")]
        self.songs[0].update(mood="轻松", scene=["睡前"], style="民谣", language="法语")
        self.songs[1].update(tags=["摇滚"])

        def first(request, history=(), **options):
            turn = self.plan(request, history, core_slots=slots, **options)
            return json.loads(songbook_prompt(self.songs, {}, turn).splitlines()[-1])[0]["no"]

        self.assertEqual(first("唱首歌吧"), 2)
        self.assertEqual(first("唱首歌吧", ["我不喜欢《青鸟》"]), 1)
        self.assertEqual(first("唱首歌吧", history_enabled=False), 1)
        for tag in ("轻松", "睡前", "民谣", "法语"):
            self.assertEqual(first(f"唱首{tag}的歌吧"), 1)
        self.assertEqual(first("唱首摇滚的歌吧", history_enabled=False), 2)

    def test_title_mentions_never_bypass_the_spontaneous_switch(self):
        previous = ["我很开心"] * 6
        for text in ("我不想再听《晚风》", "我很喜欢听你唱《晚风》", "你唱《晚风》时在想什么",
                     "你唱《晚风》真好听", "我没说让你唱《晚风》", "有人说你唱《晚风》挺好听的",
                     "我只是想听你聊聊《晚风》", "这首唱《晚风》的歌手是谁", "我喜欢听你唱晚风",
                     "来个笑话", "来一段代码", "整一首诗", "再听《晚风》就算了"):
            with self.subTest(text=text):
                plan = self.plan(text, previous, prefs={"spontaneous_enabled": False})
                self.assertFalse(plan.explicit)
                self.assertIsNone(self.pick(plan))
                self.assertIsNone(resolve_turn_cue(plan, self.songs, None, "好呀，我知道了。", "唱晚风", "chat"))

    def test_multiple_known_titles_request_clarification_instead_of_a_false_missing_song(self):
        for request, expected in (("来首《青鸟》或《晚风》吧", "确认"), ("来首《晚风》或《远山》吧", "部分"),
                                  ("来首《远山》或《海边》吧", "不在当前歌单")):
            plan = self.plan(request)
            self.assertIn(expected, plan.reason)
            self.assertFalse(plan.allowed)
            self.assertIsNone(self.pick(plan))
        self.assertEqual(self.plan("来首《青鸟》吧，想听《青鸟》").target_id, "s2")

    def test_missing_tag_needs_a_real_intro_even_if_the_user_requested_a_song(self):
        for text in ("想听《晚风》", "再听晚风吧", "你唱《晚风》好吗", "给我唱一首晚风"):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertTrue(plan.explicit)
                for reply in ("好的。", "好呀，我知道了。", "我也觉得好听。", "你想听我唱吗？", "这首我不会唱。"):
                    self.assertIsNone(resolve_turn_cue(plan, self.songs, None, reply, "s1 唱晚风 full", "chat"))
                cue = resolve_turn_cue(plan, self.songs, None, "来咯！", "", "chat")
                self.assertEqual(cue["song_id"], "s1")

    def test_spontaneous_mood_history_and_exclusions(self):
        mood = "听着这段音乐心情真好"
        short = self.plan(mood)
        self.assertTrue(short.spontaneous)
        self.assertEqual(self.pick(short)["mode"], "acapella")
        self.assertFalse(self.plan("我太开心了").allowed)
        self.assertTrue(self.plan("我太开心了", ["聊聊"] * 5).spontaneous)
        for last in ("好累，先不唱了", "我想安静一下", "我今天有点失落", "先听我说"):
            self.assertFalse(self.plan(mood, [last]).allowed)
        self.assertFalse(self.plan(mood, ["以后别主动唱歌"] + ["聊聊"] * 5).allowed)
        for source in ("sing_outro", "screen_watch"):
            self.assertFalse(self.plan(mood, source=source).allowed)
        self.assertFalse(self.plan(mood, prefs={"spontaneous_enabled": False}).allowed)
        for song in self.songs:
            song["allow_spontaneous"] = False
        self.assertFalse(self.plan(mood).allowed)
        self.assertEqual(self.pick(self.plan("今天心情不好，请唱《青鸟》", prefs={"spontaneous_enabled": False}))["song_id"], "s2")

    def test_atomic_quota_cooldown_and_local_date_all_span_sessions(self):
        self.assertEqual(DEFAULT_COOLDOWN_MIN, 120)
        start = datetime(2026, 1, 2, 11).timestamp()
        with patch("backend.services.singing_director.time.time", return_value=start) as clock:
            with ThreadPoolExecutor(max_workers=2) as pool:
                attempts = list(pool.map(lambda b: self.issue(branch=b), ("a", "b")))
            self.assertEqual(sum(bool(a) for a in attempts), 1)
            clock.return_value = start + 7199
            self.assertIsNone(self.issue())
            self.assertFalse(self.plan("听着这段旋律心情真好").allowed)
            clock.return_value = start + 7200
            self.assertIsNotNone(self.issue(branch="b"))
            clock.return_value = start + 4 * 3600
            self.assertIsNone(self.issue())
            self.assertIsNotNone(self.issue(False, "请你再唱一首"))
            clock.return_value = datetime(2026, 1, 3, 0, 1).timestamp()
            self.assertIsNotNone(self.issue())

    def test_song_recall_uses_audible_events_only_and_respects_branch_and_cutoff(self):
        self.assertEqual(self.pick(self.plan("别唱整首改唱两句"))["mode"], "acapella")
        request = "别唱整首了，就刚才那两句"
        self.acknowledge(self.issue(False), 0, "stopped")
        self.assertFalse(self.plan(request).allowed)
        self.acknowledge(self.issue(False))
        self.assertFalse(self.plan(request, branch="b").allowed)
        self.assertFalse(self.plan(request, cutoff=-1).allowed)
        plan = self.plan(request)
        self.assertIn("自然结束", latest_song_note(plan.previous))
        chosen = self.pick(plan, "s2")
        self.assertEqual((chosen["song_id"], chosen["mode"], chosen["start_s"]), ("s1", "acapella", 12))
        self.assertEqual(self.pick(self.plan("再清唱《晚风》一段"))["start_s"], 36)

    def test_requested_lyrics_are_local_and_must_match(self):
        # Both title matching and excerpt selection must read the same local file.
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.songs[1]["lrc_file"] = "fixture.lrc"
        (folder / "fixture.lrc").write_text("[00:03.08]苹果布丁很香甜", encoding="utf-8")
        with patch("backend.services.song_lyrics._folder", return_value=folder):
            cue = self.pick(self.plan("唱一下“苹果布丁”那句"))
            self.assertEqual((cue["song_id"], cue["start_s"], cue["gain_db"]), ("s2", 2.9, -2.3))
            self.assertFalse(self.plan("唱一下“红色外套”那句").allowed)
            self.assertFalse(self.plan("唱《晚风》里“苹果布丁”那句").allowed)

    def test_unavailable_song_never_substitutes_a_different_recording(self):
        plan = self.plan("我想听《不存在的曲名》")
        self.assertFalse(plan.allowed)
        self.assertIsNone(self.pick(plan))
        self.assertIn("不在", songbook_prompt(self.songs, {}, plan))
        self.assertFalse(self.plan("唱一首东海之声").allowed)
        self.assertEqual(unavailable_song_notice(plan, "这首歌我唱不了。", False), "")
        self.assertTrue(unavailable_song_notice(plan, "这就给你唱。", False))
        self.songs[0]["vocal_audio"] = ""
        self.assertFalse(self.plan("请清唱《晚风》").allowed)

    def test_respect_only_stated_preferences_and_a_subsequent_explicit_override(self):
        history = ["我喜欢《青鸟》", "以后不要再唱《晚风》", "我朋友说我喜欢《晚风》"]
        plan = self.plan("再唱首歌吧", history)
        self.assertEqual(plan.preferences, {"s1": False, "s2": True})
        self.assertIsNone(self.pick(plan, "s1"))
        self.assertEqual(self.pick(plan, "s2")["song_id"], "s2")
        self.assertEqual(self.pick(self.plan("请唱《晚风》", history))["song_id"], "s1")

    def test_outro_label_is_private_and_quiet_or_spontaneous_clips_do_not_get_an_outro(self):
        for spontaneous, text, label in ((True, "", "spontaneous"), (False, "", "manual"),
                                         (False, "唱两句哄我睡", "quiet"), (False, "唱两句给我听", "chat")):
            row = self.acknowledge(self.issue(spontaneous, text, "好了。"))
            self.assertEqual(row["request_text"], label)
            self.assertEqual(row["after_line"], "好了。" if label == "chat" else "")
        self.assertEqual(self.acknowledge(self.issue(False, "清唱两句", "好听吗？"))["after_line"], "")
