"""Pure-stdlib unit tests for Freefall Linux GUI helpers (no display required)."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import config_store  # noqa: E402


class ConfigStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg_dir = self.base / "freefall"
        self.cfg_path = self.cfg_dir / "config.toml"
        self.sec_path = self.cfg_dir / "secrets.env"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_config_defaults_when_missing(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["provider"], config_store.DEFAULT_PROVIDER)
        self.assertEqual(cfg["decider"], config_store.DEFAULT_DECIDER)
        self.assertEqual(cfg["max_width"], 1920)

    def test_write_config_preserves_comments_unknown_keys_and_sections(self) -> None:
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        original = (
            "# Top user comment\n"
            'provider = "openrouter:old/model" # inline note\n'
            'stt = "whisper-local"\n'
            "\n"
            "[keys]\n"
            'openrouter = "OPENROUTER_API_KEY"\n'
        )
        self.cfg_path.write_text(original, encoding="utf-8")

        config_store.write_config(
            "openrouter:anthropic/claude-haiku-5.5",
            "local",
            1280,
            self.cfg_path,
        )
        rendered = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("# Top user comment", rendered)
        self.assertIn("# inline note", rendered)
        self.assertIn('stt = "whisper-local"', rendered)
        self.assertIn("[keys]", rendered)
        self.assertIn('openrouter = "OPENROUTER_API_KEY"', rendered)

        parsed = tomllib.loads(rendered)
        self.assertEqual(parsed["provider"], "openrouter:anthropic/claude-haiku-5.5")
        self.assertEqual(parsed["decider"], "local")
        self.assertEqual(parsed["max_width"], 1280)
        self.assertEqual(parsed["keys"]["openrouter"], "OPENROUTER_API_KEY")

        # Verify decider & max_width were inserted BEFORE [keys] section.
        self.assertLess(rendered.index("decider ="), rendered.index("[keys]"))
        self.assertLess(rendered.index("max_width ="), rendered.index("[keys]"))

    def test_secrets_permissions_and_remove(self) -> None:
        raw_secret = "sk-or-v1-supersecret9876"
        config_store.write_secrets({"OPENROUTER_API_KEY": raw_secret}, self.sec_path)

        dir_mode = stat.S_IMODE(os.lstat(self.cfg_dir).st_mode)
        file_mode = stat.S_IMODE(os.lstat(self.sec_path).st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        status = config_store.secret_status(
            "OPENROUTER_API_KEY",
            secrets_path=self.sec_path,
            environ={},
        )
        self.assertTrue(status.is_set)
        self.assertEqual(status.source, "file")
        self.assertEqual(status.masked, "…9876")
        self.assertNotIn("supersecret", status.masked)
        self.assertNotIn(raw_secret, repr(status))

        # Preserve existing key when updating another key
        config_store.write_secrets({"OPENAI_API_KEY": "sk-other-1234"}, self.sec_path)
        secrets = config_store.read_secrets(self.sec_path)
        self.assertEqual(secrets["OPENROUTER_API_KEY"], raw_secret)
        self.assertEqual(secrets["OPENAI_API_KEY"], "sk-other-1234")

        # Removing one key keeps the other
        config_store.write_secrets({"OPENROUTER_API_KEY": None}, self.sec_path)
        secrets = config_store.read_secrets(self.sec_path)
        self.assertNotIn("OPENROUTER_API_KEY", secrets)
        self.assertEqual(secrets["OPENAI_API_KEY"], "sk-other-1234")

    def test_rejects_symlink_for_secrets_and_config(self) -> None:
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        victim = self.base / "victim.txt"
        victim.write_text("do-not-touch", encoding="utf-8")
        os.symlink(victim, self.sec_path)
        os.symlink(victim, self.cfg_path)

        with self.assertRaises(ValueError):
            config_store.read_secrets(self.sec_path)
        with self.assertRaises(ValueError):
            config_store.write_secrets({"OPENROUTER_API_KEY": "sk-test-1234"}, self.sec_path)
        with self.assertRaises(ValueError):
            config_store.read_config(self.cfg_path)
        with self.assertRaises(ValueError):
            config_store.write_config("fake:demo", "local", 1280, self.cfg_path)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch")

    def test_rejects_symlink_parent_dir(self) -> None:
        real_dir = self.base / "real_dir"
        real_dir.mkdir()
        link_dir = self.base / "link_dir"
        os.symlink(real_dir, link_dir)
        with self.assertRaises(ValueError):
            config_store.write_secrets({"OPENROUTER_API_KEY": "sk-1234"}, link_dir / "secrets.env")

    def test_build_child_env_precedence(self) -> None:
        config_store.write_config("openrouter:deepseek/deepseek-v4.1-flash-1214", "jev:openrouter:typesafe/jev-1.16", 1920, self.cfg_path)
        config_store.write_secrets(
            {
                "OPENROUTER_API_KEY": "sk-from-file-1111",
                "OPENAI_API_KEY": "sk-openai-file-2222",
            },
            self.sec_path,
        )
        base = {
            "PATH": "/usr/bin",
            "OPENROUTER_API_KEY": "sk-from-env-9999",
            "OPENAI_API_KEY": "   ",
        }
        env = config_store.build_child_env(
            base,
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        # Explicit non-empty env var wins over secrets.env
        self.assertEqual(env["OPENROUTER_API_KEY"], "sk-from-env-9999")
        # Empty/whitespace env var gets filled from secrets.env
        self.assertEqual(env["OPENAI_API_KEY"], "sk-openai-file-2222")
        self.assertEqual(env["FREEFALL_PROVIDER"], "openrouter:deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(env["FREEFALL_DECIDER"], "jev:openrouter:typesafe/jev-1.16")

        # Explicit provider/decider args override config.toml
        env2 = config_store.build_child_env(
            base,
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
            provider="fake:demo",
            decider="local",
        )
        self.assertEqual(env2["FREEFALL_PROVIDER"], "fake:demo")
        self.assertEqual(env2["FREEFALL_DECIDER"], "local")

    def test_provider_needs_key(self) -> None:
        self.assertEqual(config_store.provider_needs_key("openrouter:deepseek/deepseek-v4.1-flash-1214"), "OPENROUTER_API_KEY")
        self.assertIsNone(config_store.provider_needs_key("fake:demo"))
        self.assertIsNone(config_store.provider_needs_key("ollama:llama3"))
        ok, env_name = config_store.has_key_for_provider("openrouter:foo/bar", secrets_path=self.sec_path, environ={})
        self.assertFalse(ok)
        self.assertEqual(env_name, "OPENROUTER_API_KEY")
        ok_fake, env_fake = config_store.has_key_for_provider("fake:demo", secrets_path=self.sec_path, environ={})
        self.assertTrue(ok_fake)
        self.assertIsNone(env_fake)


class EventHelperTests(unittest.TestCase):
    def test_map_label_to_state(self) -> None:
        cases = {
            "Listening": "listening",
            "Thinking": "thinking",
            "Working": "working",
            "Paused": "paused",
            "Waiting for you": "waiting",
            "Waiting": "waiting",
            "Connecting": "connecting",
            "Ready": "idle",
            "Done": "done",
            "Error": "error",
            "  thinking  ": "thinking",
            "UnknownLabel": "idle",
            "": "idle",
        }
        for label, expected in cases.items():
            with self.subTest(label=label):
                self.assertEqual(config_store.map_label_to_state(label), expected)

    def test_parse_event_line_valid_and_malformed(self) -> None:
        ev = config_store.parse_event_line('{"event":"say","text":"All set."}')
        self.assertEqual(ev, {"event": "say", "text": "All set."})

        ev2 = config_store.parse_event_line(
            '  {"event":"confirm.request","id":"c1","summary":"Click Send","seconds":5}  '
        )
        self.assertIsNotNone(ev2)
        assert ev2 is not None
        self.assertEqual(ev2["event"], "confirm.request")
        self.assertEqual(ev2["id"], "c1")

        ev3 = config_store.parse_event_line(
            '{"event":"consent.required","recipients":["OpenRouter"]}'
        )
        self.assertEqual(ev3["recipients"], ["OpenRouter"])

        malformed = [
            "",
            "   ",
            "not json at all",
            "{broken json",
            "[1, 2, 3]",
            "{}",
            '{"event": ""}',
            '{"event": 123}',
            "say: plain text line",
        ]
        for line in malformed:
            with self.subTest(line=line):
                self.assertIsNone(config_store.parse_event_line(line))

    def test_short_model_name(self) -> None:
        self.assertEqual(
            config_store.short_model_name("openrouter:deepseek/deepseek-v4.1-flash-1214"),
            "deepseek-v4.1-flash",
        )
        self.assertEqual(config_store.short_model_name("fake:demo"), "Demo (fake)")
        self.assertEqual(
            config_store.short_model_name("openrouter:anthropic/claude-haiku-5.5"),
            "claude-haiku-5.5",
        )


if __name__ == "__main__":
    unittest.main()
