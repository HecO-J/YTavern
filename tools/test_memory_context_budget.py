"""Offline migration, budget and evidence-boundary tests for long conversations."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend.core.config_manager import load_user_config, migrate_and_save_config, update_user_config
from backend.memory.sleep_budget import reflection_batch
from backend.memory.sleep_consolidator import EXTRACT, REFLECT
from backend.prompt.living_memory import render_bridge
from backend.services.sleep_scheduler import _fragment, _window_limits, _window_tokens, recent_prompt_window


class MemoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"

    def legacy(self, **overrides):
        settings = dict(engine_version="v2", auto_summarize=True, max_window_turns=40,
                        max_window_tokens=10000, min_keep_turns_v2=6)
        settings.update(overrides)
        self.path.write_text(json.dumps(dict(version=5, memory_settings=settings)), encoding="utf-8")

    def previous_release(self):
        cfg = migrate_and_save_config(self.path)
        self.assertTrue(self.path.exists())
        memory = cfg["memory_settings"]
        del memory["context_policy_version"], memory["max_context_tokens"]
        memory.update(max_window_turns=40, max_window_tokens=10000)
        return cfg

    def test_healthy_previous_install_starts_without_a_disk_write_and_can_roll_back(self):
        cfg = self.previous_release()
        self.path.write_text(json.dumps(cfg, ensure_ascii=False, indent=3), encoding="utf-8")
        old = self.path.read_bytes()
        for load in (migrate_and_save_config, load_user_config, migrate_and_save_config):
            settings = load(self.path)["memory_settings"]
            self.assertEqual(_window_limits(settings), (6, 80, 16000))
            self.assertEqual(settings["max_context_tokens"], 32000)
            self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(_window_limits(json.loads(old)["memory_settings"]), (6, 40, 10000))
        update_user_config({"memory_settings": {"max_window_tokens": 10000, "max_window_turns": 40}}, self.path)
        saved = json.loads(self.path.read_bytes())["memory_settings"]
        self.assertEqual(saved["context_policy_version"], 1)
        self.assertEqual(_window_limits(migrate_and_save_config(self.path)["memory_settings"]), (6, 40, 10000))

    def test_incomplete_or_bad_legacy_settings_and_device_changes_still_persist(self):
        cfg = self.previous_release()
        for issue in ("missing", "invalid", "device"):
            with self.subTest(issue=issue):
                candidate = json.loads(json.dumps(cfg))
                if issue == "missing":
                    del candidate["memory_settings"]["revisit_thought_enabled"]
                elif issue == "invalid":
                    candidate["memory_settings"]["idle_sleep_minutes"] = 999
                else:
                    candidate["voice_settings"].update(auto_play=True, auto_play_adaptive=True)
                self.path.write_text(json.dumps(candidate), encoding="utf-8")
                with patch("backend.core.config_manager.startup_device_defaults", return_value=SimpleNamespace(
                        stage_quality=cfg["theme_settings"]["stage_quality_preset"], auto_play=False)):
                    migrate_and_save_config(self.path)
                saved = json.loads(self.path.read_bytes())
                self.assertEqual(saved["memory_settings"]["context_policy_version"], 1)
                self.assertFalse(saved["memory_settings"]["revisit_thought_enabled"])
                self.assertLessEqual(saved["memory_settings"]["idle_sleep_minutes"], 60)
                if issue == "device":
                    self.assertFalse(saved["voice_settings"]["auto_play"])

    def test_fresh_and_migrated_defaults_match_without_overwriting_later_edits(self):
        fresh = load_user_config(self.path)["memory_settings"]
        self.assertEqual(_window_limits({}), (6, 80, 16000))
        self.assertEqual(_window_limits(fresh), (6, 80, 16000))
        self.assertEqual(fresh["max_context_tokens"], 32000)
        self.legacy()
        old = self.path.read_bytes()
        self.assertEqual(_window_limits(load_user_config(self.path)["memory_settings"]), (6, 80, 16000))
        self.assertEqual(self.path.read_bytes(), old)
        saved = migrate_and_save_config(self.path)["memory_settings"]
        self.assertEqual(saved["context_policy_version"], 1)
        self.assertEqual(_window_limits(saved), (6, 80, 16000))
        update_user_config(dict(memory_settings=dict(max_window_turns=40, max_window_tokens=10000)), self.path)
        self.assertEqual(_window_limits(migrate_and_save_config(self.path)["memory_settings"]), (6, 40, 10000))

    def test_custom_disabled_and_legacy_windows_remain_unchanged(self):
        for overrides in (dict(max_window_turns=42), dict(max_window_tokens=321),
                          dict(min_keep_turns_v2=9), dict(engine_version="legacy"),
                          dict(auto_summarize=False), dict(max_context_tokens=20000)):
            with self.subTest(overrides=overrides):
                self.legacy(**overrides)
                saved = migrate_and_save_config(self.path)["memory_settings"]
                self.assertEqual((saved["max_window_turns"], saved["max_window_tokens"]),
                                 (overrides.get("max_window_turns", 40), overrides.get("max_window_tokens", 10000)))
                self.assertEqual({k: saved[k] for k in overrides}, overrides)

    def test_bad_auto_summarize_flag_does_not_authorize_background_work(self):
        self.legacy(auto_summarize="false")
        config = migrate_and_save_config(self.path)
        self.assertIs(config["memory_settings"]["auto_summarize"], False)
        self.assertEqual(_window_limits(config["memory_settings"]), (6, 40, 10000))

    def test_invalid_bounds_do_not_break_loading_or_make_an_unbounded_window(self):
        for patch, expected in (
            ((True, "一万", None, 0.5), (32000, 16000, 80, 6)),
            ((100, 0, -1, -2), (2048, 1, 12, 6)),
            (("131073", 1_000_000, 800, 12345), (131072, 131072, 512, 511)),
            (("9000", "4000", "24", 40), (9000, 4000, 24, 23)),
        ):
            names = ("max_context_tokens", "max_window_tokens", "max_window_turns", "min_keep_turns_v2")
            with self.subTest(patch=patch):
                saved = update_user_config({"memory_settings": dict(zip(names, patch))}, self.path)
                self.assertEqual(tuple(saved["memory_settings"][name] for name in names), expected)

    def test_default_half_window_seals_only_after_the_eightieth_reply(self):
        rows = [dict(role=role, source="chat", display_text=f"话题{i}", raw_content="")
                for i in range(80) for role in ("user", "assistant")]
        self.assertFalse(_fragment(rows[:-1], {}, "window"))
        self.assertEqual(_fragment(rows, {}, "window"), rows[:80])
        self.assertEqual(_fragment(rows, {"max_window_tokens": 1}, "window"), rows[:12])

    def test_greeting_and_proactive_rows_do_not_change_the_halfway_reply(self):
        rows = [dict(role="assistant", source="greeting", display_text="开场", raw_content="")]
        for i in range(12):
            rows.extend(dict(role=role, source="chat", display_text=f"话题{i}", raw_content="")
                        for role in ("user", "assistant"))
            if i < 4:
                rows.append(dict(role="assistant", source="proactive", display_text="还在吗", raw_content=""))
        sealed = _fragment(rows, {"max_window_turns": 12}, "window")
        self.assertEqual(sealed[-1]["display_text"], "话题5")
        self.assertEqual(sealed, rows[:17])

    def test_custom_min_keep_is_respected_by_both_the_prompt_and_the_pending_window(self):
        rows = [dict(role=role, source="chat", display_text="话" * 600, raw_content="")
                for _ in range(12) for role in ("user", "assistant")]
        cfg = dict(max_window_tokens=1, max_window_turns=12, min_keep_turns_v2=10)
        self.assertEqual(_fragment(rows, cfg, "window"), rows[:4])
        self.assertEqual(recent_prompt_window(rows, cfg), rows[-20:])
        grace = dict(cfg, max_window_tokens=4097, max_window_turns=18)
        self.assertEqual(recent_prompt_window(rows, grace), rows[-20:])

    def test_undated_memory_is_not_a_reflection_candidate(self):
        rows = [dict(id="old", subject_scope="user", text_full="旧资料", evidence_refs_json="[]"),
                dict(id="known", subject_scope="user", text_full="有日期",
                     evidence_refs_json=json.dumps([dict(date=None), dict(date="2026-02-01")]))]
        payload = reflection_batch(REFLECT, rows, [], 2400)
        self.assertEqual([r["id"] for r in payload["memories"]], ["known"])

    def test_draft_attachments_take_the_same_budget_as_persisted_previews(self):
        attachments = [{"name": "手稿", "preview_text": "文" * 1000}]
        row = dict(role="user", display_text="昨天的记录", raw_content="")
        draft = _window_tokens(dict(row, attachments=attachments))
        self.assertGreater(draft, _window_tokens(row))
        self.assertEqual(draft, _window_tokens(dict(row, attachments_json=json.dumps(attachments))))

    def test_bridge_renders_up_to_five_hundred_characters(self):
        self.assertIn("500字", EXTRACT)
        state = {"recent_summary": "字" * 499 + "末尾"}
        text = render_bridge(state, [], datetime.now(timezone.utc))
        self.assertTrue(text.endswith("字" * 499 + "末"))
