"""Headless unit tests for native Wayland / click-through overlay and coordinate projection."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("FREEFALL_DISABLE_GLOBAL_HOTKEY", "1")

_GUI_DIR = Path(__file__).resolve().parent
if str(_GUI_DIR) not in sys.path:
    sys.path.insert(0, str(_GUI_DIR))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import freefall_gui  # noqa: E402
import overlay  # noqa: E402


class OverlayProjectionTests(unittest.TestCase):
    def test_logical_from_frame_at_dpr_1_0_1_25_and_1_5(self) -> None:
        # 1.0 DPR: 1920x1080 frame on 1920x1080 logical display.
        self.assertEqual(
            overlay.logical_from_frame(192, 108, 384, 216, (1920, 1080), (1920, 1080), dpr=1.0),
            (192.0, 108.0, 384.0, 216.0),
        )

        # 1.25 DPR: 2560x1440 physical display -> 2048x1152 logical size;
        # frame downscaled to 1920x1080 (--max-width 1920) still maps to exact logical bounds.
        lx, ly, lw, lh = overlay.logical_from_frame(
            960,
            540,
            480,
            270,
            frame_size=(1920, 1080),
            logical_size=(2048, 1152),
            dpr=1.25,
        )
        self.assertAlmostEqual(lx, 1024.0)
        self.assertAlmostEqual(ly, 576.0)
        self.assertAlmostEqual(lw, 512.0)
        self.assertAlmostEqual(lh, 288.0)

        # 1.5 DPR: 1920x1080 frame without explicit logical_size divides by DPR.
        lx2, ly2, lw2, lh2 = overlay.logical_from_frame(
            900,
            600,
            300,
            150,
            frame_size=(1920, 1080),
            logical_size=None,
            dpr=1.5,
        )
        self.assertAlmostEqual(lx2, 600.0)
        self.assertAlmostEqual(ly2, 400.0)
        self.assertAlmostEqual(lw2, 200.0)
        self.assertAlmostEqual(lh2, 100.0)

        # Explicit logical_size matching 1.5 DPR (1280x720 from 1920x1080 physical).
        lx3, ly3, lw3, lh3 = overlay.logical_from_frame(
            900,
            600,
            300,
            150,
            frame_size=(1920, 1080),
            logical_size=(1280, 720),
            dpr=1.5,
        )
        self.assertAlmostEqual(lx3, 600.0)
        self.assertAlmostEqual(ly3, 400.0)
        self.assertAlmostEqual(lw3, 200.0)
        self.assertAlmostEqual(lh3, 100.0)

    def test_logical_from_frame_respects_multimonitor_region_and_origin(self) -> None:
        # Secondary display starts at global logical (1920, 0), size 1280x720.
        lx, ly, lw, lh = overlay.logical_from_frame(
            960,
            540,
            192,
            108,
            frame_size=(1920, 1080),
            logical_size=(1280, 720),
            dpr=1.5,
            region=(1920.0, 0.0, 1280.0, 720.0),
            screen_origin=(1920.0, 0.0),
        )
        self.assertAlmostEqual(lx, 640.0)
        self.assertAlmostEqual(ly, 360.0)
        self.assertAlmostEqual(lw, 128.0)
        self.assertAlmostEqual(lh, 72.0)


class OverlayStateAndRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_draw_primitives_erase_keep_and_stroke_clearing(self) -> None:
        st = overlay.OverlayState()
        st.apply_draw("box", {"x": 10, "y": 20, "w": 100, "h": 40, "id": "b1", "keep": True}, now_ms=100.0)
        st.apply_draw("circle", {"x": 300, "y": 300, "r": 25, "color": "green"}, now_ms=100.0)
        st.apply_draw("stroke", {"pts": [[10, 10], [30, 40], [60, 20]]}, now_ms=100.0)
        st.apply_draw("pen", {"x": 50, "y": 50, "moves": [[20, 0], [10, 15]], "speed": 700}, now_ms=100.0)
        st.apply_draw("answer", {"text": "Click **Save**"}, now_ms=100.0)
        self.assertEqual(len(st.items), 4)
        self.assertIsNotNone(st.answer_bubble)

        # @id replacement keeps count stable.
        st.apply_draw("box", {"x": 15, "y": 25, "w": 110, "h": 45, "id": "b1", "keep": True}, now_ms=200.0)
        self.assertEqual(len(st.items), 4)

        # Non-keep strokes expire while keep items remain.
        changed = st.prune_expired(now_ms=10_000.0)
        self.assertTrue(changed)
        self.assertEqual([it.item_id for it in st.items], ["b1"])
        self.assertIsNone(st.answer_bubble)

        # Erase by @id and clear strokes.
        st.apply_draw("marker", {"x": 100, "y": 100, "moves": [[40, 0]]}, now_ms=10_100.0)
        st.apply_draw("erase", {"id": "b1"}, now_ms=10_200.0)
        self.assertEqual(len(st.items), 1)
        st.clear_strokes()
        self.assertEqual(len(st.items), 0)
        self.assertFalse(st.has_content())

    def test_element_anchoring_say_partial_and_ink_draw(self) -> None:
        st = overlay.OverlayState()
        st.apply_draw(
            "circle",
            {"el": 2, "label": "Settings"},
            frame_size=(1280, 800),
            element={"n": 2, "role": "button", "x": 100, "y": 200, "w": 80, "h": 30},
            now_ms=50.0,
        )
        self.assertEqual(len(st.items), 1)
        self.assertAlmostEqual(st.items[0].args["x"], 140.0)
        self.assertAlmostEqual(st.items[0].args["y"], 215.0)

        st.apply_say_partial("Working on it", now_ms=60.0)
        self.assertTrue(st.answer_bubble is not None and st.answer_bubble.is_partial)
        st.apply_say_partial("", withdrawn=True, now_ms=70.0)
        self.assertIsNone(st.answer_bubble)

        st.apply_say_partial("Opening", now_ms=80.0)
        st.apply_say_complete("Opening Settings now.", now_ms=90.0)
        self.assertIsNotNone(st.answer_bubble)
        self.assertFalse(st.answer_bubble.is_partial)
        self.assertEqual(st.answer_bubble.text, "Opening Settings now.")

        st.apply_ink_draw("rect", {"x": 10, "y": 10, "w": 40, "h": 20}, color="#4285ff", ttl_ms=1200, now_ms=100.0)
        self.assertEqual(st.items[-1].verb, "box")
        self.assertTrue(st.prune_expired(now_ms=1350.0))

    def test_skydive_overlay_window_click_through_and_rendering(self) -> None:
        ov = overlay.SkydiveOverlayWindow()
        try:
            self.assertEqual(ov.backend_name, "widget")
            w = ov.widget
            self.assertIsNotNone(w)
            assert w is not None
            flags = w.windowFlags()
            self.assertTrue(bool(flags & Qt.WindowType.WindowTransparentForInput))
            self.assertTrue(bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus))
            self.assertTrue(w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
            self.assertTrue(w.mask().isEmpty())

            ov.apply_draw_event(
                {
                    "event": "draw",
                    "verb": "arrow",
                    "args": {"x1": 100, "y1": 100, "x2": 400, "y2": 260, "label": "Click"},
                    "frame": [1280, 800],
                }
            )
            ov.apply_draw_event(
                {
                    "event": "draw",
                    "verb": "step",
                    "args": {"n": 1, "x": 400, "y": 260, "label": "Open"},
                    "frame": [1280, 800],
                }
            )
            ov.apply_draw_event(
                {
                    "event": "draw",
                    "verb": "card",
                    "args": {"x": 120, "y": 320, "text": "Settings card"},
                    "frame": [1280, 800],
                }
            )
            ov.add_click_ripple(400, 260, frame_size=[1280, 800])
            self.assertTrue(ov.is_visible())

            # Exercise full QPainter pipeline at DPR 1.25.
            img = QImage(640, 400, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            painter = QPainter(img)
            try:
                overlay.render_overlay(painter, ov.state, (640.0, 400.0), 1.25, overlay._now_ms())
            finally:
                painter.end()

            ov.clear()
            self.assertFalse(ov.state.has_content())
            self.assertFalse(ov.is_visible())
        finally:
            ov.close()


class PlatformSelectionTests(unittest.TestCase):
    def test_configure_qt_platform_prefers_wayland_with_layer_shell_without_forcing_global_shell_integration(
        self,
    ) -> None:
        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, clear=True),
            mock.patch.object(overlay, "is_layer_shell_available", return_value=True),
        ):
            freefall_gui._configure_qt_platform([])
            self.assertEqual(os.environ.get("QT_QPA_PLATFORM"), "wayland")
            self.assertNotIn("QT_WAYLAND_SHELL_INTEGRATION", os.environ)

    def test_configure_qt_platform_xcb_flag_overrides_wayland(self) -> None:
        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, clear=True),
            mock.patch.object(overlay, "is_layer_shell_available", return_value=True),
        ):
            freefall_gui._configure_qt_platform(["--xcb"])
            self.assertEqual(os.environ.get("QT_QPA_PLATFORM"), "xcb")

    def test_parse_args_accepts_xcb_and_wayland_flags(self) -> None:
        parsed_xcb = freefall_gui._parse_args(["--xcb", "--mode", "guide"])
        self.assertTrue(parsed_xcb.xcb)
        self.assertFalse(parsed_xcb.wayland)
        self.assertEqual(parsed_xcb.mode, "guide")

        parsed_wayland = freefall_gui._parse_args(["--wayland"])
        self.assertTrue(parsed_wayland.wayland)
        self.assertFalse(parsed_wayland.xcb)


class OverlayBridgeIntegrationTests(unittest.TestCase):
    def test_window_dispatch_routes_draw_events_and_passes_enable_draw(self) -> None:
        import tempfile  # noqa: PLC0415

        QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}):
                win = freefall_gui.FreefallWindow(start_expanded=False, initial_mode="guide", warmup_tts=False)
                self.addCleanup(win.close)

                captured: list[tuple[str, list[str], dict[str, str]]] = []
                win._start_process = lambda prog, args, env: captured.append((prog, list(args), dict(env)))  # type: ignore[method-assign]
                win._speaker.is_available = lambda: False  # type: ignore[method-assign]
                win.prompt_input.setText("point at Settings")
                with (
                    mock.patch.object(
                        freefall_gui.config_store,
                        "has_key_for_provider",
                        return_value=(True, None),
                    ),
                    mock.patch.object(
                        freefall_gui,
                        "_find_freefall_backend",
                        return_value=("/opt/Freefall.AppImage", [], True),
                    ),
                ):
                    win.submit_prompt()

                self.assertEqual(len(captured), 1)
                self.assertIn("--enable-draw", captured[0][1])

                win._dispatch_event(
                    {
                        "event": "draw",
                        "verb": "circle",
                        "args": {"x": 200, "y": 150, "r": 30, "label": "Settings"},
                        "frame": [1280, 800],
                    }
                )
                self.assertEqual(len(win._overlay.state.items), 1)
                self.assertTrue(win._overlay.is_visible())

                win._dispatch_event({"event": "say.partial", "text": "Here is Settings"})
                self.assertIsNotNone(win._overlay.state.answer_bubble)
                self.assertTrue(win._overlay.state.answer_bubble.is_partial)

                win._dispatch_event({"event": "say", "text": "Here is Settings on the top right."})
                self.assertIsNotNone(win._overlay.state.answer_bubble)
                self.assertFalse(win._overlay.state.answer_bubble.is_partial)

                win._dispatch_event({"event": "stopped", "reason": "Esc pressed twice"})
                self.assertFalse(win._overlay.state.has_content())
                self.assertFalse(win._overlay.is_visible())


if __name__ == "__main__":
    unittest.main()
