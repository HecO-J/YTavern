"""Configuration migration contracts using temporary files and synthetic character packs."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.core import config_manager as config


class ConfigManagerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        self.pack = SimpleNamespace(id="sample", legacy_data_fallback=True, default_preset_id="demo",
                                    quick_replies=["你好"])
        self.enterContext(patch.object(config, "resolve_active_character_pack", return_value=self.pack))
        self.enterContext(patch.object(config, "list_character_packs", return_value=[self.pack]))

    def test_legacy_profiles_and_credentials_do_not_survive_upgrade(self):
        marker = "dummy-api-key"
        original = {"profiles": [{"api_key": marker}], "active_profile_id": "old",
                    "active_theme_id": "starlight_midnight", "theme_settings": {"bg_mode": "cutout"}}
        self.path.write_text(json.dumps(original), encoding="utf8")
        cfg = config.load_user_config(self.path)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf8")), original)
        self.assertEqual((cfg["version"], cfg["active_character_id"], cfg["active_theme_id"]), (5, "sample", "dark"))
        self.assertEqual(cfg["theme_settings"]["bg_mode"], "studio")
        self.assertEqual(cfg["character_states"]["sample"]["quick_replies"][0]["text"], "你好")
        self.assertEqual(cfg["providers"], config.DEFAULT_PROVIDERS)
        with patch("backend.core.security.provider_key_change") as change:
            config.save_user_config(cfg, self.path, provider_key=("demo", marker))
            change.assert_not_called()
        self.assertNotIn(marker, self.path.read_text(encoding="utf8"))
        self.assertFalse(set(config.LEGACY_CONFIG_KEYS).intersection(cfg))

    def test_policy_upgrade_can_be_deferred_without_rewriting_an_otherwise_valid_file(self):
        cfg = config.save_user_config(config.load_user_config(self.path), self.path)
        saved = cfg["memory_settings"]
        for name in ("context_policy_version", "max_context_tokens", "recall_flow"):
            saved.pop(name)
        saved.update(auto_summarize=True, max_window_tokens=10000, max_window_turns=40, min_keep_turns_v2=6)
        migrated, changed = config._migrate_in_memory(deepcopy(cfg))
        self.assertFalse(changed)
        for key in ("max_window_tokens", "max_window_turns", "max_context_tokens", "recall_flow"):
            self.assertEqual(migrated["memory_settings"][key], config.DEFAULT_CONFIG["memory_settings"][key])

    def test_strict_opt_in_and_clamps(self):
        cfg, changed = config._migrate_in_memory({
            "version": 5, "active_character_id": "sample",
            "update_settings": {"channel": "preview", "auto_check_enabled": 1, "auto_update_enabled": "true"},
            "live_voice_settings": {"proactive_quiet_start": " 8:07 ", "proactive_daily_limit": 12},
            "remote_settings": {"port": True, "stage_remote_fps": 120, "easytier_peers": [" a ", "", 1]},
            "memory_settings": {"max_window_turns": "12", "min_keep_turns_v2": 99, "idle_sleep_minutes": "10"},
            "voice_settings": {"cosyvoice_stream_first_sentence": True, "auto_play": True},
            "singing_settings": {"spontaneous_cooldown_min": 15},
        })
        self.assertTrue(changed)
        self.assertEqual(cfg["update_settings"], dict(channel="stable", auto_check_enabled=False, auto_update_enabled=False))
        self.assertIs(cfg["update_settings"]["auto_check_enabled"], False)
        self.assertEqual(cfg["live_voice_settings"]["proactive_quiet_start"], "08:07")
        self.assertEqual(cfg["live_voice_settings"]["proactive_daily_limit"], 2)
        self.assertEqual(cfg["remote_settings"]["port"], config.DEFAULT_CONFIG["remote_settings"]["port"])
        self.assertEqual(cfg["remote_settings"]["stage_remote_fps"], 60)
        self.assertEqual(cfg["remote_settings"]["easytier_peers"], ["a"])
        self.assertEqual(cfg["memory_settings"]["min_keep_turns_v2"], 11)
        self.assertEqual(cfg["memory_settings"]["idle_sleep_minutes"], 45)
        self.assertFalse(cfg["voice_settings"]["auto_play_adaptive"])
        self.assertFalse(cfg["voice_settings"]["cosyvoice_stream_first_sentence"])
        self.assertEqual(cfg["singing_settings"]["spontaneous_cooldown_min"], 120)

    def test_live2d_placement_and_quick_reply_ids_round_trip(self):
        original = {"version": 4, "quick_replies": ["一", {"id": "qr_0", "label": "二"}],
                    "theme_settings": {"avatar_adapter_id": "live2d_web", "avatar_manifest_id": "demo",
                                       "cutout_scale": 101, "portrait_2d_y_pct": -50}}
        saved = config.save_user_config(original, self.path)
        self.assertEqual([r["id"] for r in saved["quick_replies"]], ["qr_0", "qr_0_1"])
        model = saved["theme_settings"]["live2d_models"]["demo"]
        self.assertEqual((model["cutout_scale"], model["portrait_2d_y_pct"]), (96, -25))
        self.assertEqual(config.load_user_config(self.path), saved)
        self.assertNotIn("live2d_models", original["theme_settings"])

    def test_invalid_provider_blocks_automatic_overwrite(self):
        original = '{"providers": [{"id": "invalid", "models": [{}]}]}'
        self.path.write_text(original, encoding="utf8")
        cfg = config.migrate_and_save_config(self.path)
        self.assertEqual(cfg["storage_warning"], config.CONFIG_UNREADABLE)
        with self.assertRaises(config.LocalDataError):
            config.save_user_config(cfg, self.path)
        self.assertEqual(self.path.read_text(encoding="utf8"), original)
