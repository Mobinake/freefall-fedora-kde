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
            "# keep header\ncustom_note = \"yes\"\n\n[extra]\nflag = true\n",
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


if __name__ == "__main__":
    unittest.main()
