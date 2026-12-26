"""Headless unit tests for Skydive-grade Freefall Linux GUI UX, steering, chimes, and Wayland hotkey."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("FREEFALL_DISABLE_GLOBAL_HOTKEY", "1")

_GUI_DIR = Path(__file__).resolve().parent
if str(_GUI_DIR) not in sys.path:
    sys.path.insert(0, str(_GUI_DIR))

_TEST_DATA_DIR: tempfile.TemporaryDirectory[str] | None = None
_ORIG_XDG_DATA_HOME: str | None = None


def setUpModule() -> None:  # noqa: N802
    global _TEST_DATA_DIR, _ORIG_XDG_DATA_HOME
    _ORIG_XDG_DATA_HOME = os.environ.get("XDG_DATA_HOME")
    _TEST_DATA_DIR = tempfile.TemporaryDirectory(prefix="freefall-skydive-tests-")
    os.environ["XDG_DATA_HOME"] = _TEST_DATA_DIR.name


def tearDownModule() -> None:  # noqa: N802
    global _TEST_DATA_DIR, _ORIG_XDG_DATA_HOME
    if _ORIG_XDG_DATA_HOME is None:
        os.environ.pop("XDG_DATA_HOME", None)
    else:
        os.environ["XDG_DATA_HOME"] = _ORIG_XDG_DATA_HOME
    if _TEST_DATA_DIR is not None:
        _TEST_DATA_DIR.cleanup()
        _TEST_DATA_DIR = None

import config_store  # noqa: E402


class SkydiveConfigStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmp.name) / "config.toml"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults_include_sound_cues_and_global_hotkey(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertTrue(cfg["sound_cues_enabled"])
        self.assertEqual(cfg["global_hotkey"], "CTRL+space")

    def test_round_trip_sound_cues_and_global_hotkey_preserves_comments(self) -> None:
        self.cfg_path.write_text("# user comment\ncustom_flag = true\n", encoding="utf-8")
        config_store.write_config(
            "openrouter:deepseek/deepseek-v4.1-flash-1214",
            "local",
            1920,
            path=self.cfg_path,
            sound_cues_enabled=False,
            global_hotkey="ALT+space",
        )
        raw = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("# user comment", raw)
        self.assertIn("custom_flag = true", raw)
        cfg = config_store.read_config(self.cfg_path)
        self.assertFalse(cfg["sound_cues_enabled"])
        self.assertEqual(cfg["global_hotkey"], "ALT+space")

    def test_empty_global_hotkey_falls_back_to_default(self) -> None:
        self.cfg_path.write_text('global_hotkey = "   "\n', encoding="utf-8")
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["global_hotkey"], config_store.DEFAULT_GLOBAL_HOTKEY)


class GlobalHotkeyTests(unittest.TestCase):
    def test_should_enable_portal_guards(self) -> None:
        import global_hotkey  # noqa: PLC0415

        self.assertFalse(global_hotkey.should_enable_portal({"QT_QPA_PLATFORM": "offscreen"}))
        self.assertFalse(global_hotkey.should_enable_portal({"FREEFALL_DISABLE_GLOBAL_HOTKEY": "1"}))
        self.assertFalse(global_hotkey.should_enable_portal({"FREEFALL_DISABLE_GLOBAL_HOTKEY": "true"}))
        self.assertTrue(
            global_hotkey.should_enable_portal(
                {"QT_QPA_PLATFORM": "wayland", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
            )
        )
        self.assertFalse(global_hotkey.should_enable_portal({}))

    def test_normalize_trigger_and_request_handle(self) -> None:
        import global_hotkey  # noqa: PLC0415

        self.assertEqual(global_hotkey.normalize_trigger(""), "CTRL+space")
        self.assertEqual(global_hotkey.normalize_trigger("  ALT+space  "), "ALT+space")
        self.assertEqual(
            global_hotkey.build_request_handle(":1.42", "freefall_tok-1"),
            "/org/freedesktop/portal/desktop/request/1_42/freefall_tok_1",
        )

    def test_parse_activated_signal_matches_only_target_shortcut(self) -> None:
        import global_hotkey  # noqa: PLC0415

        self.assertTrue(
            global_hotkey.is_matching_activation(
                "/org/freedesktop/portal/desktop/session/1_42/s1",
                "freefall-voice",
                expected_session="/org/freedesktop/portal/desktop/session/1_42/s1",
                expected_id="freefall-voice",
            )
        )
        self.assertFalse(
            global_hotkey.is_matching_activation(
                "/org/freedesktop/portal/desktop/session/1_42/s1",
                "other-shortcut",
                expected_session="/org/freedesktop/portal/desktop/session/1_42/s1",
                expected_id="freefall-voice",
            )
        )
        self.assertFalse(
            global_hotkey.is_matching_activation(
                "/org/freedesktop/portal/desktop/session/1_42/other",
                "freefall-voice",
                expected_session="/org/freedesktop/portal/desktop/session/1_42/s1",
                expected_id="freefall-voice",
            )
        )

    def test_manager_skips_when_offscreen_or_disabled_and_stop_is_safe(self) -> None:
        import global_hotkey  # noqa: PLC0415

        mgr = global_hotkey.GlobalHotkeyManager(trigger="CTRL+space")
        self.assertFalse(mgr.start())
        self.assertFalse(mgr.active)
        mgr.stop()
        self.assertFalse(mgr.active)

    def test_manager_closes_session_handle_on_stop(self) -> None:
        import global_hotkey  # noqa: PLC0415

        mgr = global_hotkey.GlobalHotkeyManager(trigger="CTRL+space")
        mock_bus = MagicMock()
        mock_loop = MagicMock()
        mgr._bus = mock_bus
        mgr._loop = mock_loop
        mgr._subscriptions = [101, 102]
        mgr._session_handle = "/org/freedesktop/portal/desktop/session/1_99/ff"
        mgr._active = True
        mgr.stop()
        self.assertFalse(mgr.active)
        self.assertIsNone(mgr._session_handle)
        self.assertTrue(mock_loop.quit.called)
        self.assertEqual(mock_bus.signal_unsubscribe.call_count, 2)
        self.assertTrue(mock_bus.call.called)


class SkydiveHelperAndWidgetTests(unittest.TestCase):
    def _ensure_gui(self):
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415
        import freefall_gui  # noqa: PLC0415

        QApplication.instance() or QApplication([])
        return freefall_gui

    def test_summarize_task_title_cleans_and_truncates(self) -> None:
        gui = self._ensure_gui()
        self.assertEqual(gui.summarize_task_title('  "Open   Telegram now"  '), "Open Telegram now")
        self.assertEqual(gui.summarize_task_title(""), "")
        long_text = "Find the cheapest high-speed train ticket from Madrid to Barcelona tomorrow morning"
        summary = gui.summarize_task_title(long_text, max_len=44)
        self.assertLessEqual(len(summary), 44)
        self.assertTrue(summary.endswith("…"))
        self.assertNotIn("  ", summary)

    def test_clamp_window_to_screen_keeps_card_on_pill_monitor(self) -> None:
        from PySide6.QtCore import QRect  # noqa: PLC0415

        gui = self._ensure_gui()
        # Simulate secondary monitor spanning x=[1920, 3839], y=[0, 1079].
        screen = QRect(1920, 0, 1920, 1080)
        # Overflowing right & bottom must clamp strictly inside screen.
        x, y = gui.clamp_window_to_screen(3700, 950, 400, 250, screen, margin=8)
        self.assertEqual(x, screen.right() - 400 - 8)
        self.assertEqual(y, screen.bottom() - 250 - 8)
        # Overflowing left onto primary monitor must clamp back onto pill's screen.
        x2, y2 = gui.clamp_window_to_screen(1800, -20, 400, 200, screen, margin=8)
        self.assertEqual(x2, screen.left() + 8)
        self.assertEqual(y2, screen.top() + 8)

    def test_pill_states_idle_starting_listening_acting_stay_persistent(self) -> None:
        gui = self._ensure_gui()
        win = gui.FreefallWindow(start_expanded=True, warmup_tts=False)
        try:
            # Idle state: inline editable pill input with "Control computer"
            self.assertEqual(win.pill_input.placeholderText(), "Control computer")
            self.assertFalse(win.pill_input.isReadOnly())
            self.assertIn("Ctrl+Space", win.live_pill_btn.toolTip())

            # Starting state
            win._live_active = True
            win._live_phase = "starting"
            win._refresh_live_bar()
            win._refresh_status_display()
            self.assertFalse(win.pill_subchip.isHidden())
            self.assertTrue(win.pill_waveform.isHidden())
            self.assertIn("Starting", win.pill_input.placeholderText())

            # Listening / talk-or-type state + waveform level update
            win._live_phase = "listening"
            win._refresh_live_bar()
            win._refresh_status_display()
            self.assertEqual(win.pill_input.placeholderText(), "Talk or type")
            self.assertFalse(win.pill_input.isReadOnly())
            self.assertFalse(win.pill_waveform.isHidden())
            self.assertFalse(win.pill_live_stop_btn.isHidden())
            self.assertIn("End Live", win.live_pill_btn.toolTip())
            win._on_live_level(0.18, True)
            self.assertGreater(win.pill_waveform.current_level(), 0.5)

            # Acting state in Drive mode keeps user's expanded state and keeps waveform/orb/stop visibly ON.
            win._set_mode("drive")
            win._live_backend_ready = True
            win._user_expanded_during_live = False
            win.set_expanded(True, adjust_pos=False)
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._dispatch_live_task("Open Telegram and search Alex", source="voice", queue=False)
            self.assertTrue(win._expanded)
            self.assertFalse(win.skydive_orb.isHidden())
            self.assertFalse(win.pill_waveform.isHidden())
            self.assertFalse(win.pill_live_stop_btn.isHidden())
            self.assertFalse(win.pill_subchip.isHidden())
            self.assertIn("End Live", win.live_pill_btn.toolTip())
            self.assertEqual(win.pill_task_label.text(), "Open Telegram and search Alex")
            self.assertIn("Open Telegram", win.subchip_label.text())

            # Muted hides waveform; transcribing keeps waveform visible.
            win._live_phase = "transcribing"
            win._refresh_live_bar()
            self.assertFalse(win.pill_waveform.isHidden())
            win._live_phase = "muted"
            win._refresh_live_bar()
            self.assertTrue(win.pill_waveform.isHidden())

            # After turn.done, Live/Drive stays ON in listening phase with waveform visible.
            win._live_phase = "acting"
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertTrue(win._live_active)
            self.assertEqual(win._live_phase, "listening")
            self.assertFalse(win.pill_waveform.isHidden())
            self.assertFalse(win.skydive_orb.isHidden())
            self.assertFalse(win.pill_live_stop_btn.isHidden())
            self.assertIn("End Live", win.live_pill_btn.toolTip())
        finally:
            win.close()

    def test_acting_respects_explicit_user_expand_during_live(self) -> None:
        gui = self._ensure_gui()
        win = gui.FreefallWindow(start_expanded=False, warmup_tts=False)
        try:
            win._set_mode("drive")
            win._live_active = True
            win._live_backend_ready = True
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win.set_expanded(True, adjust_pos=False, user_initiated=True)
            self.assertTrue(win._user_expanded_during_live)
            win._dispatch_live_task("Open Chrome", source="voice", queue=False)
            self.assertTrue(win._expanded)
        finally:
            win.close()

    def test_slow_connection_badge_appears_and_clears_on_activity(self) -> None:
        gui = self._ensure_gui()
        win = gui.FreefallWindow(start_expanded=False, warmup_tts=False)
        try:
            win._live_active = True
            win._live_phase = "acting"
            win._refresh_live_bar()
            self.assertTrue(win.slow_conn_badge.isHidden())
            win._on_slow_connection_timeout()
            self.assertFalse(win.slow_conn_badge.isHidden())
            self.assertEqual(win.slow_conn_badge.text(), "Slow connection")
            # Progress clears it immediately.
            win._dispatch_event({"event": "command.result", "cmd_id": "open", "ok": True})
            self.assertTrue(win.slow_conn_badge.isHidden())
        finally:
            win.close()


class SkydiveDetachedCardsTests(unittest.TestCase):
    def _make_collapsed_window(self):
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415
        import freefall_gui  # noqa: PLC0415

        QApplication.instance() or QApplication([])
        return freefall_gui.FreefallWindow(start_expanded=False, warmup_tts=False)

    def test_confirm_card_drops_below_collapsed_pill_and_blocks_keyboard_approve(self) -> None:
        from PySide6.QtCore import Qt  # noqa: PLC0415
        from PySide6.QtGui import QKeyEvent  # noqa: PLC0415
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415

        win = self._make_collapsed_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._dispatch_event(
                {
                    "event": "confirm.request",
                    "confirm_id": "cf_1",
                    "summary": "Send email to Alex?",
                    "reason": "This sends a message outside your drafts.",
                    "countdown_s": 30,
                }
            )
            self.assertFalse(win._expanded)
            self.assertFalse(win.confirm_banner.isHidden())
            self.assertEqual(win.confirm_banner.parentWidget(), win.floating_cards)
            self.assertEqual(win.confirm_allow_btn.text(), "Approve")
            self.assertEqual(win.confirm_allow_btn.focusPolicy(), Qt.FocusPolicy.NoFocus)
            self.assertFalse(win.confirm_allow_btn.autoDefault())
            self.assertFalse(win.confirm_allow_btn.isDefault())
            self.assertIn("drafts", win.confirm_reason_label.text())

            # Return key must never auto-approve!
            ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(win.confirm_banner, ev)
            self.assertEqual(sent, [])

            # Dismiss sends approved=false.
            win.confirm_dismiss_btn.click()
            self.assertEqual(sent, [{"op": "confirm", "approved": False, "confirm_id": "cf_1"}])
            self.assertTrue(win.confirm_banner.isHidden())
        finally:
            win.close()

    def test_consent_card_visible_when_popover_collapsed(self) -> None:
        win = self._make_collapsed_window()
        try:
            win._dispatch_event({"event": "consent.required", "recipients": ["openrouter.ai"]})
            self.assertFalse(win._expanded)
            self.assertFalse(win.consent_banner.isHidden())
            self.assertEqual(win.consent_banner.parentWidget(), win.floating_cards)
        finally:
            win.close()

    def test_answer_card_floats_below_collapsed_pill_with_copy_and_dismiss(self) -> None:
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415

        win = self._make_collapsed_window()
        try:
            win._dispatch_event({"event": "say", "text": "Estimated budget is $42."})
            self.assertFalse(win._expanded)
            self.assertFalse(win.answer_card.isHidden())
            self.assertEqual(win.answer_card.parentWidget(), win.floating_cards)
            self.assertEqual(win.answer_text.text(), "Estimated budget is $42.")
            win._copy_answer()
            self.assertEqual(QApplication.clipboard().text(), "Estimated budget is $42.")
            win._dismiss_answer()
            self.assertTrue(win.answer_card.isHidden())
        finally:
            win.close()

    def test_floating_cards_and_children_are_actually_visible_when_shown_and_confirm_ticks(self) -> None:
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415

        app = QApplication.instance() or QApplication([])
        win = self._make_collapsed_window()
        try:
            win.show()
            app.processEvents()
            self.assertFalse(win._expanded)
            self.assertFalse(win.floating_cards.isVisible())

            # confirm.request: both container AND child must be isVisible() == True!
            win._dispatch_event(
                {
                    "event": "confirm.request",
                    "confirm_id": "cf_vis",
                    "summary": "Send email to Alex?",
                    "reason": "Sends external email.",
                    "countdown_s": 30,
                }
            )
            app.processEvents()
            self.assertTrue(win.floating_cards.isVisible())
            self.assertTrue(win.confirm_banner.isVisible())
            self.assertTrue(win._confirm_timer.isActive())
            win._on_confirm_tick()
            self.assertTrue(win._confirm_timer.isActive())
            self.assertTrue(win.confirm_banner.isVisible())
            win.confirm_dismiss_btn.click()
            app.processEvents()
            self.assertFalse(win.confirm_banner.isVisible())
            self.assertFalse(win.floating_cards.isVisible())

            # consent.required
            win._dispatch_event({"event": "consent.required", "recipients": ["openrouter.ai"]})
            app.processEvents()
            self.assertTrue(win.floating_cards.isVisible())
            self.assertTrue(win.consent_banner.isVisible())
            win._reply_consent(False)
            app.processEvents()
            self.assertFalse(win.consent_banner.isVisible())
            self.assertFalse(win.floating_cards.isVisible())

            # _show_answer / say
            win._show_answer("Estimated budget is $42.", title="Answer", is_error=False)
            app.processEvents()
            self.assertTrue(win.floating_cards.isVisible())
            self.assertTrue(win.answer_card.isVisible())
            win._dismiss_answer()
            app.processEvents()
            self.assertFalse(win.answer_card.isVisible())
            self.assertFalse(win.floating_cards.isVisible())
        finally:
            win.close()


class SkydiveSteeringVoiceCuesTests(unittest.TestCase):
    def _make_window(self, **kwargs):
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415
        import freefall_gui  # noqa: PLC0415

        QApplication.instance() or QApplication([])
        kwargs.setdefault("start_expanded", False)
        kwargs.setdefault("initial_mode", "drive")
        kwargs.setdefault("warmup_tts", False)
        return freefall_gui.FreefallWindow(**kwargs)

    def test_mid_flight_steering_via_typed_and_voice_and_stop_command(self) -> None:
        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 1

            # 1. Idle -> dispatches task with queue=False and marks turn active.
            win.pill_input.setText("Search trains to Barcelona")
            win._submit_pill_input()
            self.assertEqual(
                sent, [{"op": "task", "text": "Search trains to Barcelona", "queue": False}]
            )
            self.assertTrue(win._live_turn_active)

            # 2. Active -> typing in pill_input steers instead of spawning/cancelling!
            win.pill_input.setText("Leaving from Madrid instead")
            win._submit_pill_input()
            self.assertEqual(
                sent[-1], {"op": "steer", "text": "Leaving from Madrid instead"}
            )
            self.assertTrue(win._live_turn_active)
            self.assertEqual(win._live_phase, "acting")
            self.assertIn("Steered:", win.subchip_label.text())

            # 3. Active -> spoken utterance steers too!
            win._on_live_speech_start()
            seq = win._live_utterance_seq
            win._on_live_stt_result(1, "add four units", 0.09, 900, utt_seq=seq)
            self.assertEqual(sent[-1], {"op": "steer", "text": "add four units"})

            # 4. task.steered event updates pill title & sub-chip cleanly.
            win._on_slow_connection_timeout()
            win._dispatch_event(
                {"event": "task.steered", "text": "add four units", "title": "4 units from Madrid"}
            )
            self.assertEqual(win.pill_task_label.text(), "4 units from Madrid")
            self.assertIn("4 units from Madrid", win.subchip_label.text())
            self.assertTrue(win.slow_conn_badge.isHidden())

            # 5. Voice stop word STILL cancels immediately and resets _live_turn_active.
            win._on_live_speech_start()
            seq2 = win._live_utterance_seq
            win._on_live_interim_result(1, seq2, "para", 0.1, 600)
            self.assertEqual(sent[-1], {"op": "cancel"})
            self.assertFalse(win._live_turn_active)

            # 6. After cancel (or turn.done), next input starts a fresh task.
            win.pill_input.setText("Open Firefox")
            win._submit_pill_input()
            self.assertEqual(sent[-1], {"op": "task", "text": "Open Firefox", "queue": False})
            self.assertTrue(win._live_turn_active)

            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 2})
            self.assertFalse(win._live_turn_active)
        finally:
            win.close()

    def test_warm_persistent_drive_session_reused_without_respawn(self) -> None:
        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._start_process = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win.pill_input.setText("Open Telegram")
            win._submit_pill_input()
            win._start_process.assert_not_called()
            self.assertEqual(sent, [{"op": "task", "text": "Open Telegram", "queue": False}])
        finally:
            win.close()

    def test_defensive_stt_catches_unexpected_exceptions_and_unblocks_busy(self) -> None:
        from PySide6.QtWidgets import QApplication  # noqa: PLC0415

        win = self._make_window()
        try:
            win._live_active = True
            win._live_gen = 7
            win._live_muted = False
            win._live_interim_busy = False
            win._log.write = MagicMock()  # type: ignore[method-assign]
            win._on_live_speech_start()

            with (
                patch("voice_stt.stt_needs_key", return_value=None),
                patch(
                    "voice_stt.transcribe_wav_bytes",
                    side_effect=AttributeError("'_io.BytesIO' object has no attribute 'msg'"),
                ),
            ):
                win._on_live_interim(b"RIFF0000", 0.09, 600)
                import time  # noqa: PLC0415

                deadline = time.monotonic() + 2.0
                while win._live_interim_busy and time.monotonic() < deadline:
                    QApplication.processEvents()
                    time.sleep(0.01)
            self.assertFalse(win._live_interim_busy)
            self.assertTrue(
                any("Interim STT error" in str(c) or "Interim STT warning" in str(c) for c in win._log.write.call_args_list)
            )
            win._log.write.reset_mock()

            # Utterance worker must also survive unexpected RuntimeError and emit error signal.
            errs: list[tuple[int, str, int]] = []
            win._live_stt_error_sig.connect(lambda g, e, s: errs.append((g, e, s)))
            with (
                patch("voice_stt.stt_needs_key", return_value=None),
                patch(
                    "voice_stt.transcribe_wav_bytes",
                    side_effect=RuntimeError("boom with sk-supersecret12345678"),
                ),
            ):
                win._on_live_utterance(b"RIFF0000", 0.09, 600)
                deadline = time.monotonic() + 2.0
                while not errs and time.monotonic() < deadline:
                    QApplication.processEvents()
                    time.sleep(0.01)
            self.assertEqual(len(errs), 1)
            self.assertNotIn("sk-supersecret12345678", errs[0][1])
        finally:
            win.close()

    def test_echo_suppression_coordinates_tts_and_sound_cues(self) -> None:
        win = self._make_window()
        try:
            suppressed_history: list[bool] = []
            win._live_mic.set_echo_suppressed = lambda flag: suppressed_history.append(bool(flag))  # type: ignore[method-assign]
            win._live_active = True

            win._on_live_tts_state(True)
            self.assertTrue(suppressed_history[-1])
            win._on_cue_state(True)
            self.assertTrue(suppressed_history[-1])
            # Chime finishing while TTS is still speaking MUST keep echo suppression ON!
            win._on_cue_state(False)
            self.assertTrue(suppressed_history[-1])
            # Only when TTS also finishes does echo suppression turn OFF.
            win._on_live_tts_state(False)
            self.assertFalse(suppressed_history[-1])
        finally:
            win.close()

    def test_confirm_event_plays_confirm_chime_and_hotkey_event_toggles_live(self) -> None:
        win = self._make_window()
        try:
            win._sound_cues.play = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._dispatch_event({"event": "confirm.request", "confirm_id": "c9", "summary": "Send?"})
            win._sound_cues.play.assert_called()
            self.assertEqual(win._sound_cues.play.call_args.args[0], "confirm")

            win.toggle_live_mode = MagicMock()  # type: ignore[method-assign]
            win._dispatch_event({"event": "hotkey.voice"})
            win.toggle_live_mode.assert_called_once()
        finally:
            win.close()

    def test_live_idle_timeout_starts_pauses_guards_and_auto_stops(self) -> None:
        import time  # noqa: PLC0415
        import freefall_gui  # noqa: PLC0415

        self.assertEqual(freefall_gui.LIVE_IDLE_TIMEOUT_MS, 60_000)
        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_mic.stop = MagicMock()  # type: ignore[method-assign]
            win._log.write = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_gen = 1
            win._running = True
            win._process = MagicMock()

            # live.ready with no pending tasks starts 60s idle timer & shows countdown in subchip.
            win._dispatch_event({"event": "live.ready"})
            self.assertTrue(win._live_idle_timer.isActive())
            self.assertEqual(win.subchip_label.text(), "Listening · 60s")

            # Anim tick updates subchip countdown when remaining seconds change.
            win._live_idle_deadline = time.monotonic() + 11.2
            win._on_anim_tick()
            self.assertEqual(win.subchip_label.text(), "Listening · 12s")

            # Speech start cancels idle timer immediately.
            win._on_live_speech_start()
            self.assertFalse(win._live_idle_timer.isActive())

            # Hallucination discard returning to listening restarts idle timer.
            seq = win._live_utterance_seq
            win._on_live_stt_result(1, "", 0.01, 200, utt_seq=seq)
            self.assertTrue(win._live_idle_timer.isActive())
            self.assertEqual(win._live_phase, "listening")

            # Utterance cancels timer immediately.
            with (
                patch("voice_stt.stt_needs_key", return_value=None),
                patch("threading.Thread") as mock_thread,
            ):
                mock_thread.return_value.start = MagicMock()
                win._on_live_utterance(b"RIFF0000", 0.09, 600)
            self.assertFalse(win._live_idle_timer.isActive())

            # Empty utterance tail returning from transcribing restarts timer.
            win._live_phase = "transcribing"
            win._on_live_stt_result(1, "   ", 0.05, 600, utt_seq=win._live_utterance_seq)
            self.assertTrue(win._live_idle_timer.isActive())

            # STT error returning to listening restarts timer.
            win._live_idle_timer.stop()
            win._on_live_stt_error(1, "temporary network error")
            self.assertTrue(win._live_idle_timer.isActive())

            # Dispatch cancels timer immediately and marks turn active.
            win._dispatch_live_task("Open Brave", source="voice", queue=False)
            self.assertFalse(win._live_idle_timer.isActive())
            self.assertTrue(win._live_turn_active)

            # TTS ending mid-turn restores acting (NOT listening) and does NOT start timer.
            win._on_live_tts_state(True)
            self.assertEqual(win._live_phase, "speaking")
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_tts_state(False)
            self.assertEqual(win._live_phase, "acting")
            self.assertFalse(win._live_idle_timer.isActive())

            # _on_live_idle_timeout refuses to fire while turn active.
            win._on_live_idle_timeout()
            self.assertTrue(win._live_active)

            # turn.done while TTS is still speaking keeps timer stopped; TTS finish restarts it.
            win._on_live_tts_state(True)
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertFalse(win._live_turn_active)
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_idle_timeout()
            self.assertTrue(win._live_active)
            win._on_live_tts_state(False)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())

            # Voice cancel ("para") stops only current turn and restarts idle timer.
            win._dispatch_live_task("Open Files", source="voice", queue=False)
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_speech_start()
            win._on_live_stt_result(1, "para", 0.09, 600, utt_seq=win._live_utterance_seq)
            self.assertTrue(win._live_active)
            self.assertFalse(win._live_turn_active)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())
            self.assertEqual(sent[-1], {"op": "cancel"})

            # confirm.request pauses timer and blocks timeout; dismiss restarts timer.
            win._dispatch_event({"event": "confirm.request", "confirm_id": "cf_idle", "summary": "Send?"})
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_idle_timeout()
            self.assertTrue(win._live_active)
            win._reply_confirm(False)
            self.assertTrue(win._live_idle_timer.isActive())

            # consent.required pauses timer and blocks timeout; reply restarts timer.
            win._dispatch_event({"event": "consent.required", "recipients": ["openrouter.ai"]})
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_idle_timeout()
            self.assertTrue(win._live_active)
            win._reply_consent(True)
            self.assertTrue(win._live_idle_timer.isActive())

            # Mute pauses timer; unmute restarts timer when idle.
            win.live_mute_btn.setChecked(True)
            win._toggle_live_mute()
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_idle_timeout()
            self.assertTrue(win._live_active)
            win.live_mute_btn.setChecked(False)
            win._toggle_live_mute()
            self.assertTrue(win._live_idle_timer.isActive())

            # Unmute mid-turn keeps acting phase and timer stopped.
            win._live_turn_active = True
            win._live_phase = "acting"
            win.live_mute_btn.setChecked(True)
            win._toggle_live_mute()
            win.live_mute_btn.setChecked(False)
            win._toggle_live_mute()
            self.assertEqual(win._live_phase, "acting")
            self.assertFalse(win._live_idle_timer.isActive())
            win._live_turn_active = False
            win._live_phase = "listening"
            win._sync_live_idle_timer(reset=True)
            self.assertTrue(win._live_idle_timer.isActive())

            # Genuine 15s idle timeout stops Live, sends quit, logs reason, appends timeline, sets detail.
            win._log.write.reset_mock()
            win._on_live_idle_timeout()
            self.assertFalse(win._live_active)
            self.assertFalse(win._live_idle_timer.isActive())
            self.assertIn({"op": "quit"}, sent)
            self.assertEqual(win._detail, "Live stopped (60s idle)")
            self.assertTrue(
                any(
                    "Auto-stopping Live session after 60s inactivity" in str(c)
                    for c in win._log.write.call_args_list
                )
            )
            self.assertGreaterEqual(len(win._timeline_rows), 1)
        finally:
            win.close()

    def test_live_ready_with_buffered_task_does_not_start_idle_timer(self) -> None:
        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = False
            win._live_pending_tasks = [("Open Brave", "voice", True)]
            win._dispatch_event({"event": "live.ready"})
            self.assertTrue(win._live_turn_active)
            self.assertEqual(win._live_phase, "acting")
            self.assertFalse(win._live_idle_timer.isActive())
            self.assertEqual(sent[-1], {"op": "task", "text": "Open Brave", "queue": True})
        finally:
            win.close()

    def test_manual_stop_cancels_live_idle_timer_immediately(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_mic.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._dispatch_event({"event": "live.ready"})
            self.assertTrue(win._live_idle_timer.isActive())
            win.toggle_live_mode()
            self.assertFalse(win._live_active)
            self.assertFalse(win._live_idle_timer.isActive())
        finally:
            win.close()

    def test_command_result_logs_verb_line_and_observed(self) -> None:
        win = self._make_window()
        try:
            win._log.write = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._dispatch_event(
                {
                    "event": "command.result",
                    "cmd_id": "c42",
                    "verb": "click",
                    "line": "Clicked Brave icon",
                    "observed": "Brave window focused",
                    "ok": True,
                }
            )
            self.assertIn("click", win.subchip_label.text())
            self.assertTrue(
                any(
                    "verb=click" in str(c) and "Brave window focused" in str(c)
                    for c in win._log.write.call_args_list
                )
            )
        finally:
            win.close()

    def test_tts_finish_after_voice_stop_restarts_live_idle_timer(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._live_gen = 1
            win._dispatch_event({"event": "live.ready"})

            # Race 1: interim voice-stop moves phase to listening while TTS flag is still True.
            win._dispatch_live_task("Open Brave", source="voice", queue=False)
            win._on_live_tts_state(True)
            win._on_live_speech_start()
            win._on_live_interim_result(1, win._live_utterance_seq, "para", 0.09, 600)
            self.assertEqual(win._live_phase, "listening")
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_tts_state(False)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())

            # Race 2: final STT voice-stop while TTS flag is still True.
            win._dispatch_live_task("Open Files", source="voice", queue=False)
            win._on_live_tts_state(True)
            win._on_live_speech_start()
            win._on_live_stt_result(1, "para", 0.09, 600, utt_seq=win._live_utterance_seq)
            self.assertEqual(win._live_phase, "listening")
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_tts_state(False)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())
        finally:
            win.close()

    def test_stale_stt_and_active_speech_guards_protect_phase_and_timer(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._live_gen = 3
            win._dispatch_event({"event": "live.ready"})

            with (
                patch("voice_stt.stt_needs_key", return_value=None),
                patch("threading.Thread") as mock_thread,
            ):
                mock_thread.return_value.start = MagicMock()
                win._on_live_speech_start()
                seq1 = win._live_utterance_seq
                win._on_live_utterance(b"RIFF1", 0.09, 600)
                self.assertEqual(win._live_stt_inflight, 1)
                self.assertFalse(win._live_speech_active)

                # New utterance starts before seq1 finishes.
                win._on_live_speech_start()
                seq2 = win._live_utterance_seq
                self.assertTrue(win._live_speech_active)
                self.assertEqual(win._live_phase, "hearing")

                # Stale hallucination for seq1 must not overwrite hearing or start timer.
                win._on_live_stt_result(3, "", 0.01, 200, utt_seq=seq1)
                self.assertEqual(win._live_stt_inflight, 0)
                self.assertTrue(win._live_speech_active)
                self.assertEqual(win._live_phase, "hearing")
                self.assertFalse(win._live_idle_timer.isActive())

                # turn.done during active speech must keep hearing and keep timer stopped.
                win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
                self.assertEqual(win._live_phase, "hearing")
                self.assertFalse(win._live_idle_timer.isActive())

                # Two overlapping in-flight final STT calls (seq2 and seq3).
                win._on_live_utterance(b"RIFF2", 0.09, 600)
                win._on_live_speech_start()
                seq3 = win._live_utterance_seq
                win._on_live_utterance(b"RIFF3", 0.09, 600)
                self.assertEqual(win._live_stt_inflight, 2)
                self.assertEqual(win._live_phase, "transcribing")

                # Stale empty tail for seq2 keeps transcribing & timer stopped.
                win._on_live_stt_result(3, "   ", 0.05, 600, utt_seq=seq2)
                self.assertEqual(win._live_stt_inflight, 1)
                self.assertEqual(win._live_phase, "transcribing")
                self.assertFalse(win._live_idle_timer.isActive())

                # Stale error for seq2 does not overwrite transcript, phase, or timer.
                win._live_last_transcript = "keep-me"
                win._live_stt_inflight = 2
                win._on_live_stt_error(3, "old network error", seq2)
                self.assertEqual(win._live_stt_inflight, 1)
                self.assertEqual(win._live_last_transcript, "keep-me")
                self.assertEqual(win._live_phase, "transcribing")
                self.assertFalse(win._live_idle_timer.isActive())

                # turn.done while STT is still in-flight keeps transcribing & timer stopped.
                win._dispatch_event({"event": "turn.done", "ok": True, "actions": 0})
                self.assertEqual(win._live_phase, "transcribing")
                self.assertFalse(win._live_idle_timer.isActive())

                # Current error for seq3 clears inflight, restores listening, and starts timer.
                win._on_live_stt_error(3, "current network error", seq3)
                self.assertEqual(win._live_stt_inflight, 0)
                self.assertEqual(win._live_last_transcript, "Voice error: current network error")
                self.assertEqual(win._live_phase, "listening")
                self.assertTrue(win._live_idle_timer.isActive())
        finally:
            win.close()

    def test_done_and_error_events_restore_live_phase_and_idle_timer(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._dispatch_event({"event": "live.ready"})

            win._dispatch_live_task("Open Brave", source="voice", queue=False)
            win._live_queued_count = 2
            self.assertFalse(win._live_idle_timer.isActive())
            win._dispatch_event({"event": "done", "exit_code": 0})
            self.assertFalse(win._live_turn_active)
            self.assertEqual(win._live_queued_count, 0)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())

            win._dispatch_live_task("Open Files", source="voice", queue=False)
            win._live_queued_count = 1
            win._dispatch_event({"event": "error", "message": "temporary failure"})
            self.assertFalse(win._live_turn_active)
            self.assertEqual(win._live_queued_count, 0)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())

            # Error while user is actively speaking preserves hearing and keeps timer stopped.
            win._on_live_speech_start()
            win._dispatch_event({"event": "error", "message": "boom"})
            self.assertEqual(win._live_phase, "hearing")
            self.assertFalse(win._live_idle_timer.isActive())
        finally:
            win.close()

    def test_queued_tasks_keep_turn_active_and_idle_timer_stopped(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = False
            win._live_pending_tasks = [
                ("Open Brave", "voice", True),
                ("Check mail", "voice", True),
            ]
            win._dispatch_event({"event": "live.ready"})
            self.assertTrue(win._live_turn_active)
            self.assertEqual(win._live_queued_count, 1)
            self.assertFalse(win._live_idle_timer.isActive())

            # First turn.done transitions into the queued second task — must stay acting & timer stopped.
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertEqual(win._live_queued_count, 0)
            self.assertTrue(win._live_turn_active)
            self.assertEqual(win._live_phase, "acting")
            self.assertFalse(win._live_idle_timer.isActive())
            win._on_live_idle_timeout()
            self.assertTrue(win._live_active)

            # Second turn.done finishes the queue and starts 15s idle timer.
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertFalse(win._live_turn_active)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())

            # Backend task.queued(depth=2) keeps turn active across 2 turn.done events, idles on 3rd.
            win._dispatch_live_task("First", source="voice", queue=False)
            win._dispatch_event({"event": "task.queued", "text": "Second", "depth": 1})
            win._dispatch_event({"event": "task.queued", "text": "Third", "depth": 2})
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertEqual(win._live_queued_count, 1)
            self.assertTrue(win._live_turn_active)
            self.assertEqual(win._live_phase, "acting")
            self.assertFalse(win._live_idle_timer.isActive())
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertEqual(win._live_queued_count, 0)
            self.assertTrue(win._live_turn_active)
            self.assertEqual(win._live_phase, "acting")
            self.assertFalse(win._live_idle_timer.isActive())
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertFalse(win._live_turn_active)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())

            # Pending tasks guard blocks idle timer directly.
            win._live_pending_tasks = [("Later", "typed", False)]
            self.assertFalse(win._can_run_live_idle_timer())
        finally:
            win.close()

    def test_utterance_early_return_stt_off_restores_listening_and_idle_timer(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._dispatch_event({"event": "live.ready"})

            win._on_live_speech_start()
            self.assertTrue(win._live_speech_active)
            self.assertEqual(win._live_phase, "hearing")
            self.assertFalse(win._live_idle_timer.isActive())

            with patch.object(win, "_active_stt", return_value="off"):
                win._on_live_utterance(b"RIFF0000", 0.09, 600)
            self.assertFalse(win._live_speech_active)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())
        finally:
            win.close()

    def test_command_result_formats_observed_dict_and_redacts_typed_text(self) -> None:
        win = self._make_window()
        try:
            win._log.write = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._dispatch_event(
                {
                    "event": "command.result",
                    "cmd_id": "c1",
                    "verb": "open",
                    "line": "open Brave",
                    "observed": {"opened_app": "Brave", "via": "desktop"},
                    "ok": True,
                }
            )
            cmd_logs = [str(c) for c in win._log.write.call_args_list if "command" in str(c)]
            self.assertTrue(any("opened_app=Brave" in s and "via=desktop" in s for s in cmd_logs))
            self.assertFalse(any("{'opened_app'" in s for s in cmd_logs))

            win._log.write.reset_mock()
            win._dispatch_event(
                {
                    "event": "command.result",
                    "cmd_id": "c2",
                    "verb": "status",
                    "line": "focus",
                    "observed": {"focused": "Terminal"},
                    "ok": True,
                }
            )
            cmd_logs = [str(c) for c in win._log.write.call_args_list]
            self.assertTrue(any('{"focused": "Terminal"}' in s for s in cmd_logs))
            self.assertFalse(any("{'focused'" in s for s in cmd_logs))

            win._log.write.reset_mock()
            win._dispatch_event(
                {
                    "event": "command.result",
                    "cmd_id": "c3",
                    "verb": "type",
                    "line": 'type "super-secret-passphrase"',
                    "observed": "",
                    "ok": True,
                }
            )
            all_logs = [str(c) for c in win._log.write.call_args_list]
            self.assertFalse(any("super-secret-passphrase" in s for s in all_logs))
            self.assertTrue(any("[REDACTED]" in s for s in all_logs))
        finally:
            win.close()

    def test_reply_confirm_approved_in_drive_preserves_safety_collapse(self) -> None:
        win = self._make_window(start_expanded=True)
        try:
            win._active_run_mode = "drive"
            win._running = True
            win._process = MagicMock()
            win._pending_confirm_id = "cf_safe"
            win.confirm_banner.setVisible(True)
            win._reply_confirm(True)
            self.assertFalse(win._expanded)
        finally:
            win.close()

    def test_short_burst_speech_discarded_restores_listening_and_idle_timer(self) -> None:
        win = self._make_window()
        try:
            win._write_stdin_json = lambda _p: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._live_active = True
            win._live_gen = 1
            win._live_stt_stream = MagicMock()  # type: ignore[assignment]
            win._live_stt_stream.continuous = False
            win._dispatch_event({"event": "live.ready"})

            win._on_live_speech_start()
            seq = win._live_utterance_seq
            self.assertTrue(win._live_speech_active)
            self.assertEqual(win._live_phase, "hearing")
            self.assertFalse(win._live_idle_timer.isActive())

            win._on_live_speech_discarded()
            self.assertFalse(win._live_speech_active)
            self.assertEqual(win._live_phase, "listening")
            self.assertTrue(win._live_idle_timer.isActive())
            win._live_stt_stream.cancel_turn.assert_called_with(seq)
        finally:
            win.close()

    def test_continuous_coalescing_joins_fragments_and_stop_cancels_immediately(self) -> None:
        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 1
            mock_stream = MagicMock()
            mock_stream.is_running = True
            mock_stream.continuous = True
            win._live_stt_stream = mock_stream  # type: ignore[assignment]

            win._on_live_stt_result(1, "Quiero que abras Telegram", 0.04, 1200, utt_seq=1001)
            self.assertEqual(sent, [])
            self.assertTrue(win._live_coalesce_timer.isActive())

            win._on_live_stt_result(1, "y entres en el primer chat", 0.04, 1100, utt_seq=1002)
            self.assertEqual(sent, [])
            win._flush_coalesced_voice()
            self.assertEqual(
                sent,
                [{"op": "task", "text": "Quiero que abras Telegram y entres en el primer chat", "queue": True}],
            )

            # Stop command cancels immediately without waiting for coalescing.
            win._on_live_stt_result(1, "Abre Brave", 0.04, 800, utt_seq=1003)
            self.assertTrue(win._live_coalesce_timer.isActive())
            win._on_live_interim_result(1, 1004, "para", 0.06, 400)
            self.assertFalse(win._live_coalesce_timer.isActive())
            self.assertEqual(win._live_coalesced_parts, [])
            self.assertEqual(sent[-1], {"op": "cancel"})
        finally:
            win.close()

    def test_continuous_flush_does_not_leak_inflight_and_speech_start_extends_coalesce(self) -> None:
        import freefall_gui  # noqa: PLC0415

        win = self._make_window()
        try:
            self.assertEqual(freefall_gui.LIVE_COALESCE_FAST_MS, 220)
            self.assertEqual(freefall_gui.LIVE_COALESCE_CONTINUE_MS, 900)
            self.assertEqual(win._live_coalesce_timer.interval(), freefall_gui.LIVE_COALESCE_FAST_MS)
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 1
            win._live_phase = "listening"
            mock_stream = MagicMock()
            mock_stream.is_running = True
            mock_stream.continuous = True
            win._live_stt_stream = mock_stream  # type: ignore[assignment]

            # Local utterance flush in continuous mode must not bump _live_stt_inflight.
            win._on_live_speech_start()
            seq = win._live_utterance_seq
            win._on_live_utterance(b"RIFF", 0.08, 600)
            mock_stream.flush_turn.assert_called_once_with(1, seq, 0.08, 600)
            self.assertEqual(win._live_stt_inflight, 0)
            self.assertEqual(win._live_phase, "listening")

            # Resuming speech during active coalesce must stop idle timer and extend coalesce to 900 ms.
            win._on_live_stt_result(1, "Quiero que abras Telegram", 0.05, 1100, utt_seq=2001)
            self.assertTrue(win._live_coalesce_timer.isActive())
            self.assertEqual(win._live_coalesce_timer.interval(), freefall_gui.LIVE_COALESCE_FAST_MS)
            self.assertFalse(win._live_idle_timer.isActive())
            win._live_idle_timer.start()
            win._on_live_speech_start()
            self.assertTrue(win._live_coalesce_timer.isActive())
            self.assertEqual(win._live_coalesce_timer.interval(), freefall_gui.LIVE_COALESCE_CONTINUE_MS)
            self.assertFalse(win._live_idle_timer.isActive())
            self.assertEqual(win._live_stt_inflight, 0)
        finally:
            win.close()

    def test_adaptive_coalescing_delays_and_interim_preservation(self) -> None:
        import freefall_gui  # noqa: PLC0415

        win = self._make_window()
        try:
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 1
            mock_stream = MagicMock()
            mock_stream.is_running = True
            mock_stream.continuous = True
            win._live_stt_stream = mock_stream  # type: ignore[assignment]

            # Complete final while not speaking uses fast 220 ms delay.
            win._live_speech_active = False
            self.assertEqual(win._coalesce_delay_ms("Abrí Telegram."), freefall_gui.LIVE_COALESCE_FAST_MS)
            win._on_live_stt_result(1, "Abrí Telegram.", 0.05, 700, utt_seq=3001)
            self.assertEqual(win._live_coalesce_timer.interval(), freefall_gui.LIVE_COALESCE_FAST_MS)
            win._clear_coalesced_voice()

            # Active speech forces 900 ms delay even for complete text.
            win._live_speech_active = True
            self.assertEqual(win._coalesce_delay_ms("Abrí Telegram."), freefall_gui.LIVE_COALESCE_CONTINUE_MS)
            win._live_speech_active = False

            # Dangling ES/EN connectors and trailing comma use 900 ms delay.
            for fragment in ("Abrí Telegram y", "Open Brave and", "Abrí Telegram,", "y.", "and."):
                win._clear_coalesced_voice()
                win._on_live_stt_result(1, fragment, 0.05, 700, utt_seq=3002)
                self.assertEqual(
                    win._live_coalesce_timer.interval(),
                    freefall_gui.LIVE_COALESCE_CONTINUE_MS,
                    f"expected 900ms coalesce for {fragment!r}",
                )

            # Interim result must never shrink an active 900 ms continuation interval down to 220 ms.
            win._on_live_interim_result(1, 3003, "entrá al primer chat", 0.05, 500)
            self.assertTrue(win._live_coalesce_timer.isActive())
            self.assertEqual(win._live_coalesce_timer.interval(), freefall_gui.LIVE_COALESCE_CONTINUE_MS)
        finally:
            win.close()

    def test_silent_repaint_throttling_in_on_live_level_and_waveform(self) -> None:
        import freefall_gui  # noqa: PLC0415

        win = self._make_window()
        try:
            win._live_active = True
            win._live_muted = False

            with (
                patch.object(win.live_level_bar, "setValue", wraps=win.live_level_bar.setValue) as spy_bar,
                patch.object(win.pill_waveform, "set_level", wraps=win.pill_waveform.set_level) as spy_wave,
            ):
                # Loud speech updates both bar and waveform.
                win._on_live_level(0.18, True)
                self.assertEqual(spy_bar.call_count, 1)
                self.assertEqual(spy_wave.call_count, 1)

                # Identical non-silent level skips redundant live_level_bar.setValue.
                win._on_live_level(0.18, True)
                self.assertEqual(spy_bar.call_count, 1)
                self.assertEqual(spy_wave.call_count, 2)

                # Silent frames decay waveform to 0.0, then skip redundant silent updates.
                spy_bar.reset_mock()
                spy_wave.reset_mock()
                for _ in range(40):
                    win._on_live_level(0.0, False)
                self.assertEqual(win.live_level_bar.value(), 0)
                self.assertEqual(win.pill_waveform.current_level(), 0.0)
                self.assertEqual(spy_bar.call_count, 1)
                calls_before = spy_wave.call_count
                self.assertGreater(calls_before, 0)
                self.assertLess(calls_before, 40)

                win._on_live_level(0.0, False)
                win._on_live_level(0.0, False)
                self.assertEqual(spy_bar.call_count, 1)
                self.assertEqual(spy_wave.call_count, calls_before)

            # Direct VoiceWaveformWidget.set_level only calls update() when _level changes.
            widget = freefall_gui.VoiceWaveformWidget()
            with patch.object(widget, "update") as spy_update:
                widget.set_level(0.5)
                self.assertEqual(spy_update.call_count, 1)
                widget.set_level(0.5)
                self.assertEqual(spy_update.call_count, 1)
                for _ in range(40):
                    widget.set_level(0.0)
                self.assertEqual(widget.current_level(), 0.0)
                updates_after_decay = spy_update.call_count
                widget.set_level(0.0)
                self.assertEqual(spy_update.call_count, updates_after_decay)
        finally:
            win.close()



if __name__ == "__main__":
    unittest.main()
