"""Unit tests for the pure-stdlib `freefall doctor` output parser."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import doctor_parser  # noqa: E402


class DoctorParserTests(unittest.TestCase):
    def test_realistic_healthy_fedora_doctor_output(self) -> None:
        lines = [
            "freefall 0.3.0 doctor",
            "",
            "Permissions of your terminal app, the app that runs this terminal (only for freefall run here):",
            "  Display session   ok             Wayland session active",
            "  PipeWire          ok             PipeWire socket available",
            "  Desktop portal    ok             xdg-desktop-portal running",
            "  Accessibility bus ok             AT-SPI launcher and D-Bus session bus",
            "                                   available",
            "",
            "Displays:",
            "  Live screen capture on Linux runs through the native client (freefall-linux / AppImage).",
            "  capture",
            "",
            "Provider keys (env var names only, values never printed):",
            "  openai             missing ($OPENAI_API_KEY)",
            "  anthropic          missing ($ANTHROPIC_API_KEY)",
            "  gemini             missing ($GEMINI_API_KEY)",
            "  openrouter         found in $OPENROUTER_API_KEY",
            "  deepseek           missing ($DEEPSEEK_API_KEY)",
            "  vercel             missing ($AI_GATEWAY_API_KEY)",
            "  openai-compatible  missing ($OPENAI_COMPATIBLE_API_KEY)",
            "  typesafe           missing ($TYPESAFE_API_KEY)",
            "  deepgram           missing ($DEEPGRAM_API_KEY)",
            "",
            "Local OpenAI-compatible servers:",
            "  ollama             not running",
            "  lmstudio           not running",
            "  vllm               not running",
            "",
            "Data folder: ~/.freefall (private, writable; mode 0700)",
            "  nothing stored yet",
            "",
            "Configured: provider=openrouter:deepseek/deepseek-v4.1-flash-1214",
            "  decider=jev:openrouter:typesafe/jev-1.16 stt=openrouter:openai/whisper-large-v3-turbo",
            "Selected model: openrouter:deepseek/deepseek-v4.1-flash-1214. Its key OPENROUTER_API_KEY",
            "  is available here (from $OPENROUTER_API_KEY).",
            "Brain on 127.0.0.1:8765: not running (start with freefall serve)",
            "Pointer lane: off (optional: FREEFALL_POINTER=dexter and FREEFALL_DEXTER_URL=ws://host:port/ws)",
            "Voice (speech-to-text): openrouter:openai/whisper-large-v3-turbo, audio is sent",
            "  to https://openrouter.ai/api/v1, language auto",
            "ChatGPT plan: Codex CLI not found (optional: lets Freefall use your ChatGPT plan, provider chatgpt:)",
            "Agent CLIs signed in on this computer (their own status command only):",
            "  codex: not found",
            "  claude: not found",
            "  agy: signed in; quota ok",
            "",
            'All good. Try a safe dry run: freefall run --text "open the Downloads folder"',
        ]

        report = doctor_parser.parse_doctor_output(lines, exit_code=0)

        self.assertTrue(report.passed)
        self.assertEqual(report.fail_count, 0)
        self.assertEqual(report.warn_count, 0)
        self.assertEqual(report.fix_items, [])
        self.assertIn("System ready", report.summary)

        # Ensure wrapped continuations merged into parent items, not orphaned info rows.
        by_label = {item.label: item for item in report.items}
        self.assertIn("available", by_label["Accessibility bus"].detail)
        self.assertEqual(by_label["Accessibility bus"].status, "ok")
        self.assertIn("capture", by_label["Displays"].detail)
        self.assertIn("to https://openrouter.ai/api/v1", by_label["Voice (speech-to-text)"].detail)
        self.assertEqual(by_label["Voice (speech-to-text)"].status, "ok")
        self.assertEqual(by_label["Displays"].status, "info")
        self.assertNotIn("capture", [item.label for item in report.items])
        self.assertNotIn(
            "to https://openrouter.ai/api/v1",
            [item.detail for item in report.items if item.label != "Voice (speech-to-text)"],
        )

        # Banner and informational lines.
        self.assertEqual(report.items[0].status, "info")
        self.assertEqual(by_label["Configured"].status, "info")
        self.assertIn("decider=jev:openrouter:typesafe/jev-1.16", by_label["Configured"].detail)
        self.assertEqual(by_label["agy"].status, "info")

        # Healthy checks.
        for label in ("Display session", "PipeWire", "Desktop portal", "openrouter", "Data folder", "Selected model"):
            self.assertEqual(by_label[label].status, "ok", f"expected ok for {label}")
        self.assertEqual(by_label["Brain on 127.0.0.1:8765"].status, "ok")

        # Unused optional providers, local servers, pointer, ChatGPT plan, and Agent CLIs.
        for label in (
            "openai",
            "anthropic",
            "gemini",
            "deepseek",
            "vercel",
            "openai-compatible",
            "typesafe",
            "deepgram",
            "ollama",
            "lmstudio",
            "vllm",
            "Pointer lane",
            "ChatGPT plan",
            "codex",
            "claude",
        ):
            self.assertEqual(by_label[label].status, "optional", f"expected optional for {label}")
        self.assertEqual(report.optional_count, 15)

    def test_missing_active_key_and_voice_key_and_fix_items(self) -> None:
        lines = [
            "freefall 0.3.0 doctor",
            "",
            "Selected model: openrouter:deepseek/deepseek-v4.1-flash-1214. FAIL: its key OPENROUTER_API_KEY is NOT set in this terminal, so every request to a brain started here fails.",
            "Voice (speech-to-text): openrouter:openai/whisper-large-v3-turbo, audio is sent to https://openrouter.ai/api/v1, language auto (key missing)",
            "",
            "To fix (2):",
            "  1. The configured model needs OPENROUTER_API_KEY, which is not set.",
            "     Export it before running.",
            "  2. Voice uses openrouter:openai/whisper-large-v3-turbo, which needs OPENROUTER_API_KEY.",
        ]

        report = doctor_parser.parse_doctor_output(lines, exit_code=0)

        self.assertFalse(report.passed)
        self.assertEqual(report.fail_count, 4)
        self.assertEqual(len(report.fix_items), 2)
        self.assertIn("Export it before running.", report.fix_items[0])
        self.assertEqual(report.summary, "4 issues need attention")

        by_label = {item.label: item for item in report.items}
        self.assertEqual(by_label["Selected model"].status, "fail")
        self.assertEqual(by_label["Voice (speech-to-text)"].status, "fail")

    def test_active_brain_warning_and_limited_permission(self) -> None:
        lines = [
            "Permissions of Terminal, the app that runs this terminal (only for freefall run here):",
            "  Display session   ok             Wayland session active",
            "  PipeWire          error          PipeWire socket missing",
            "  Accessibility bus limited        DBUS_SESSION_BUS_ADDRESS unset",
            "Brain on 127.0.0.1:8765: running",
        ]

        report = doctor_parser.parse_doctor_output(lines, exit_code=0)
        by_label = {item.label: item for item in report.items}

        self.assertEqual(by_label["Display session"].status, "ok")
        self.assertEqual(by_label["PipeWire"].status, "fail")
        self.assertEqual(by_label["Accessibility bus"].status, "warn")
        self.assertEqual(by_label["Brain on 127.0.0.1:8765"].status, "warn")
        self.assertEqual(report.fail_count, 1)
        self.assertEqual(report.warn_count, 2)
        self.assertFalse(report.passed)

    def test_brain_stopped_is_ok_and_nonzero_exit_fails_report(self) -> None:
        lines = [
            "freefall 0.3.0 doctor",
            "Brain on 127.0.0.1:8765: stopped",
        ]

        report = doctor_parser.parse_doctor_output(lines, exit_code=1)
        by_label = {item.label: item for item in report.items}

        self.assertEqual(by_label["Brain on 127.0.0.1:8765"].status, "ok")
        self.assertEqual(report.fail_count, 0)
        self.assertFalse(report.passed)
        self.assertEqual(report.summary, "Doctor exited with code 1")

    def test_warn_summary_when_no_failures(self) -> None:
        lines = [
            "freefall 0.3.0 doctor",
            "Permissions of Terminal, the app that runs this terminal (only for freefall run here):",
            "  Display session   ok             Wayland session active",
            "Brain on 127.0.0.1:8765: running",
        ]

        report = doctor_parser.parse_doctor_output(lines, exit_code=0)
        self.assertTrue(report.passed)
        self.assertEqual(report.warn_count, 1)
        self.assertEqual(report.ok_count, 1)
        self.assertEqual(report.summary, "System ready (1 warning) — 1 check passed")

    def test_real_appimage_wrapped_permissions_agent_clis_note_and_alerts(self) -> None:
        lines = [
            "freefall 0.3.0 doctor",
            "",
            "Permissions of your terminal app (only for",
            "freefall run here):",
            "  Display session   ok  Wayland (wayland-1)",
            "WARNING: Portal response was slow",
            "ERROR: Fallback capture device unavailable",
            "",
            "Agent CLIs (used only if you select them):",
            "  ChatGPT (codex): not found",
            "  Claude (claude): not found",
            "  Antigravity (agy): signed in; use a Gemini API key (no Antigravity route yet)",
            "",
            "Note: Run from your desktop session for live capture.",
        ]

        report = doctor_parser.parse_doctor_output(lines, exit_code=0)
        by_label = {item.label: item for item in report.items}

        # Wrapped Permissions header must not pollute the Overview banner.
        banner = report.items[0]
        self.assertEqual(banner.section, "Overview")
        self.assertEqual(banner.label, "freefall 0.3.0 doctor")
        self.assertNotIn("freefall run here", banner.label)
        self.assertNotIn("freefall run here", banner.detail)

        # Preceding ok permission row stays ok and does not absorb unindented alerts.
        display_item = by_label["Display session"]
        self.assertEqual(display_item.status, "ok")
        self.assertEqual(display_item.detail, "Wayland (wayland-1)")

        warn_items = [item for item in report.items if "WARNING: Portal response was slow" in item.detail]
        err_items = [item for item in report.items if "ERROR: Fallback capture device unavailable" in item.detail]
        self.assertEqual(len(warn_items), 1)
        self.assertEqual(warn_items[0].status, "warn")
        self.assertEqual(len(err_items), 1)
        self.assertEqual(err_items[0].status, "fail")
        self.assertFalse(report.passed)

        # Agent CLIs with spaces and parenthetical names parse as 3 distinct rows with clean labels.
        self.assertEqual(by_label["ChatGPT (codex)"].status, "optional")
        self.assertEqual(by_label["ChatGPT (codex)"].detail, "not found")
        self.assertEqual(by_label["Claude (claude)"].status, "optional")
        self.assertEqual(by_label["Claude (claude)"].detail, "not found")
        self.assertEqual(by_label["Antigravity (agy)"].status, "info")
        self.assertEqual(
            by_label["Antigravity (agy)"].detail,
            "signed in; use a Gemini API key (no Antigravity route yet)",
        )
        for name in ("ChatGPT (codex)", "Claude (claude)", "Antigravity (agy)"):
            self.assertFalse(name.endswith(":"))

        # Note prefix is stripped so rendered "Note: {detail}" never duplicates "Note: Note:".
        note_item = by_label["Note"]
        self.assertEqual(note_item.status, "info")
        self.assertEqual(note_item.detail, "Run from your desktop session for live capture.")
        self.assertNotIn("Note: Note:", f"{note_item.label}: {note_item.detail}")

    def test_pipewire_aec_permission_rows_optional_and_ok(self) -> None:
        lines_opt = [
            "freefall 0.3.0 doctor",
            "Permissions of Konsole, the app that runs this terminal (only for freefall run here):",
            "  Display session   ok             Wayland (wayland-0)",
            "  PipeWire          ok             libpipewire-0.3.so.0 available for screen capture",
            "  PipeWire AEC      optional       freefall_aec_source not loaded (install via install-desktop.sh --install-aec)",
        ]
        rep_opt = doctor_parser.parse_doctor_output(lines_opt, exit_code=0)
        by_opt = {item.label: item for item in rep_opt.items}
        self.assertTrue(rep_opt.passed)
        self.assertEqual(rep_opt.fail_count, 0)
        self.assertEqual(rep_opt.warn_count, 0)
        self.assertEqual(by_opt["PipeWire AEC"].status, doctor_parser.STATUS_OPTIONAL)
        self.assertIn("freefall_aec_source not loaded", by_opt["PipeWire AEC"].detail)

        lines_ok = [
            "freefall 0.3.0 doctor",
            "Permissions of Konsole, the app that runs this terminal (only for freefall run here):",
            "  PipeWire AEC      ok             freefall_aec_source active for echo-canceled voice",
        ]
        rep_ok = doctor_parser.parse_doctor_output(lines_ok, exit_code=0)
        by_ok = {item.label: item for item in rep_ok.items}
        self.assertTrue(rep_ok.passed)
        self.assertEqual(by_ok["PipeWire AEC"].status, doctor_parser.STATUS_OK)
        self.assertEqual(by_ok["PipeWire AEC"].detail, "freefall_aec_source active for echo-canceled voice")

    def test_physical_takeover_and_longer_permission_labels_parse(self) -> None:
        lines = [
            "freefall 0.3.1 doctor",
            "Permissions of Konsole, the app that runs this terminal (only for freefall run here):",
            "  Physical takeover optional       /dev/input/event* not readable (optional: sudo usermod -aG input $USER for opt-in Wayland takeover)",
            "  Physical takeover evdev   ok   readable /dev/input/event* devices available",
        ]
        report = doctor_parser.parse_doctor_output(lines, exit_code=0)
        by_label = {item.label: item for item in report.items}
        self.assertTrue(report.passed)
        self.assertEqual(report.fail_count, 0)
        self.assertEqual(by_label["Physical takeover"].status, doctor_parser.STATUS_OPTIONAL)
        self.assertIn("/dev/input/event* not readable", by_label["Physical takeover"].detail)
        self.assertEqual(by_label["Physical takeover evdev"].status, doctor_parser.STATUS_OK)


if __name__ == "__main__":
    unittest.main()
