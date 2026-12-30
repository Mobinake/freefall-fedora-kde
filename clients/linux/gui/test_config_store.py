"""Unit tests for config_store defaults, normalization, and TOML persistence."""

from __future__ import annotations

import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import config_store  # noqa: E402


class ConfigStoreMouseSpeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg_path = self.base / "freefall" / "config.toml"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults_and_normalization_for_mouse_speed(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["mouse_speed"], "fast")
        self.assertEqual(config_store.normalize_mouse_speed("BALANCED"), "balanced")
        self.assertEqual(config_store.normalize_mouse_speed(" deliberate "), "deliberate")
        self.assertEqual(config_store.normalize_mouse_speed("invalid"), "fast")
        self.assertEqual(config_store.normalize_mouse_speed(123), "fast")

    def test_write_and_read_mouse_speed_preserves_comments_and_sections(self) -> None:
        self.cfg_path.parent.mkdir(parents=True, mode=0o700)
        self.cfg_path.write_text(
            '# keep header\ncustom_note = "yes"\n\n[extra]\nflag = true\n',
            encoding="utf-8",
        )
        config_store.write_config(
            config_store.DEFAULT_PROVIDER,
            config_store.DEFAULT_DECIDER,
            1920,
            path=self.cfg_path,
            mouse_speed="deliberate",
            vad_backend="ten-vad",
        )
        raw = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("# keep header", raw)
        self.assertIn('custom_note = "yes"', raw)
        self.assertIn("[extra]", raw)
        parsed = tomllib.loads(raw)
        self.assertEqual(parsed["mouse_speed"], "deliberate")
        self.assertEqual(parsed["vad_backend"], "ten-vad")

        reloaded = config_store.read_config(self.cfg_path)
        self.assertEqual(reloaded["mouse_speed"], "deliberate")
        self.assertEqual(reloaded["vad_backend"], "ten-vad")

    def test_invalid_mouse_speed_in_toml_falls_back_to_fast(self) -> None:
        self.cfg_path.parent.mkdir(parents=True, mode=0o700)
        self.cfg_path.write_text('mouse_speed = "warp9"\n', encoding="utf-8")
        reloaded = config_store.read_config(self.cfg_path)
        self.assertEqual(reloaded["mouse_speed"], "fast")

    def test_wayland_physical_takeover_defaults_false_and_persists(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertIs(cfg["wayland_physical_takeover"], False)
        self.assertIs(config_store.normalize_wayland_physical_takeover(True), True)
        self.assertIs(config_store.normalize_wayland_physical_takeover("true"), False)
        self.assertIs(config_store.normalize_wayland_physical_takeover(1), False)

        config_store.write_config(
            config_store.DEFAULT_PROVIDER,
            config_store.DEFAULT_DECIDER,
            1920,
            path=self.cfg_path,
            wayland_physical_takeover=True,
        )
        parsed = tomllib.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertIs(parsed["wayland_physical_takeover"], True)
        self.assertIs(config_store.read_config(self.cfg_path)["wayland_physical_takeover"], True)

        self.cfg_path.write_text('wayland_physical_takeover = "yes"\n', encoding="utf-8")
        self.assertIs(config_store.read_config(self.cfg_path)["wayland_physical_takeover"], False)

    def test_voice_engine_and_live_provider_defaults_normalization_and_env(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["voice_engine"], "byok_planner")
        self.assertEqual(cfg["live_provider"], config_store.DEFAULT_LIVE_PROVIDER)
        self.assertEqual(config_store.normalize_voice_engine("LIVE_MULTIMODAL"), "live_multimodal")
        self.assertEqual(config_store.normalize_voice_engine("unknown"), "byok_planner")
        self.assertEqual(
            config_store.normalize_live_provider("  openai-realtime:gpt-realtime  "),
            "openai-realtime:gpt-realtime",
        )
        self.assertEqual(
            config_store.normalize_live_provider("   "),
            config_store.DEFAULT_LIVE_PROVIDER,
        )

        config_store.write_config(
            config_store.DEFAULT_PROVIDER,
            config_store.DEFAULT_DECIDER,
            1920,
            path=self.cfg_path,
            voice_engine="live_multimodal",
            live_provider="openai-realtime:gpt-realtime",
        )
        parsed = tomllib.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["voice_engine"], "live_multimodal")
        self.assertEqual(parsed["live_provider"], "openai-realtime:gpt-realtime")

        reloaded = config_store.read_config(self.cfg_path)
        self.assertEqual(reloaded["voice_engine"], "live_multimodal")
        self.assertEqual(reloaded["live_provider"], "openai-realtime:gpt-realtime")

        env = config_store.build_child_env(
            base_env={},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
        )
        self.assertEqual(env["FREEFALL_LIVE_PROVIDER"], "openai-realtime:gpt-realtime")
        self.assertEqual(
            config_store.has_key_for_provider(
                "gemini-live:gemini-live-1",
                secrets_path=self.base / "missing.env",
                environ={"GEMINI_API_KEY": "AIzaTest123456789012345"},
            ),
            (True, "GEMINI_API_KEY"),
        )
        self.assertEqual(
            config_store.has_key_for_provider(
                "openai-realtime:gpt-realtime",
                secrets_path=self.base / "missing.env",
                environ={},
            ),
            (False, "OPENAI_API_KEY"),
        )

    def test_reasoning_effort_defaults_normalization_persistence_and_env(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["reasoning_effort"], "low")
        self.assertEqual(config_store.normalize_reasoning_effort("OFF"), "off")
        self.assertEqual(config_store.normalize_reasoning_effort(" medium "), "medium")
        self.assertEqual(config_store.normalize_reasoning_effort("high"), "low")
        self.assertEqual(config_store.normalize_reasoning_effort(123), "low")

        config_store.write_config(
            config_store.DEFAULT_PROVIDER,
            config_store.DEFAULT_DECIDER,
            1920,
            path=self.cfg_path,
            reasoning_effort="medium",
        )
        parsed = tomllib.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["reasoning_effort"], "medium")
        self.assertEqual(config_store.read_config(self.cfg_path)["reasoning_effort"], "medium")

        env = config_store.build_child_env(
            base_env={},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
        )
        self.assertEqual(env["FREEFALL_REASONING_EFFORT"], "medium")

        env_override = config_store.build_child_env(
            base_env={"FREEFALL_REASONING_EFFORT": "off"},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
        )
        self.assertEqual(env_override["FREEFALL_REASONING_EFFORT"], "off")

        env_explicit = config_store.build_child_env(
            base_env={"FREEFALL_REASONING_EFFORT": "low"},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
            reasoning_effort="off",
        )
        self.assertEqual(env_explicit["FREEFALL_REASONING_EFFORT"], "off")

        self.cfg_path.write_text('reasoning_effort = "turbo"\n', encoding="utf-8")
        self.assertEqual(config_store.read_config(self.cfg_path)["reasoning_effort"], "low")

    def test_grounding_mode_defaults_normalization_persistence_and_env(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["grounding_mode"], "planner_direct")
        self.assertEqual(config_store.GROUNDING_MODES, ("planner_direct", "local_pointer"))
        self.assertEqual(
            config_store.DEFAULT_LOCAL_GROUNDER_URL,
            "http://127.0.0.1:8089/v1/chat/completions",
        )
        self.assertEqual(config_store.normalize_grounding_mode("LOCAL_POINTER"), "local_pointer")
        self.assertEqual(config_store.normalize_grounding_mode(" planner_direct "), "planner_direct")
        self.assertEqual(config_store.normalize_grounding_mode("unknown"), "planner_direct")
        self.assertEqual(config_store.normalize_grounding_mode(42), "planner_direct")

        config_store.write_config(
            config_store.DEFAULT_PROVIDER,
            config_store.DEFAULT_DECIDER,
            1920,
            path=self.cfg_path,
            grounding_mode="local_pointer",
        )
        parsed = tomllib.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["grounding_mode"], "local_pointer")
        self.assertEqual(config_store.read_config(self.cfg_path)["grounding_mode"], "local_pointer")

        env = config_store.build_child_env(
            base_env={},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
        )
        self.assertEqual(env["FREEFALL_GROUNDING_MODE"], "local_pointer")

        env_override = config_store.build_child_env(
            base_env={"FREEFALL_GROUNDING_MODE": "planner_direct"},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
        )
        self.assertEqual(env_override["FREEFALL_GROUNDING_MODE"], "planner_direct")

        env_explicit = config_store.build_child_env(
            base_env={"FREEFALL_GROUNDING_MODE": "planner_direct"},
            config_path=self.cfg_path,
            secrets_path=self.base / "missing.env",
            grounding_mode="local_pointer",
        )
        self.assertEqual(env_explicit["FREEFALL_GROUNDING_MODE"], "local_pointer")

        self.cfg_path.write_text('grounding_mode = "bogus"\n', encoding="utf-8")
        self.assertEqual(config_store.read_config(self.cfg_path)["grounding_mode"], "planner_direct")


if __name__ == "__main__":
    unittest.main()
