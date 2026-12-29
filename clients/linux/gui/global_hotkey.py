"""Wayland/desktop global shortcut registration via org.freedesktop.portal.GlobalShortcuts.

Uses GDBus (`gi.repository.Gio`) on a dedicated daemon GLib.MainLoop thread so
complex `a(sa{sv})` portal payloads marshal natively without blocking Qt's main
loop. Gracefully degrades to a no-op when running offscreen, when
FREEFALL_DISABLE_GLOBAL_HOTKEY=1 is set, when `gi` is absent, or when the
portal is unavailable.
"""

from __future__ import annotations

import os
import re
import secrets
import threading
from collections.abc import Callable, Mapping
from typing import Any

PORTAL_SERVICE = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
GLOBAL_SHORTCUTS_IFACE = "org.freedesktop.portal.GlobalShortcuts"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"

SHORTCUT_ID = "freefall-voice"
SHORTCUT_DESCRIPTION = "Speak to Freefall (toggle live voice)"
DEFAULT_TRIGGER = "CTRL+space"

_TOKEN_RE = re.compile(r"[^A-Za-z0-9_]+")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def normalize_trigger(trigger: str | None) -> str:
    """Return a clean non-empty XDG GlobalShortcuts preferred_trigger string."""
    cleaned = str(trigger or "").strip()
    return cleaned if cleaned else DEFAULT_TRIGGER


def should_enable_portal(environ: Mapping[str, str] | None = None) -> bool:
    """Return True only when portal global shortcuts should be attempted."""
    env = os.environ if environ is None else environ
    if str(env.get("FREEFALL_DISABLE_GLOBAL_HOTKEY", "")).strip().lower() in _TRUTHY:
        return False
    if str(env.get("QT_QPA_PLATFORM", "")).strip().lower() == "offscreen":
        return False
    if not str(env.get("DBUS_SESSION_BUS_ADDRESS", "")).strip():
        return False
    return True


def build_request_handle(sender_unique_name: str, token: str) -> str:
    """Compute the predictable XDG portal Request object path."""
    sender = sender_unique_name.lstrip(":").replace(".", "_")
    clean_tok = _TOKEN_RE.sub("_", token).strip("_") or "freefall"
    return f"/org/freedesktop/portal/desktop/request/{sender}/{clean_tok}"


def is_matching_activation(
    session_handle: str,
    shortcut_id: str,
    *,
    expected_session: str | None,
    expected_id: str = SHORTCUT_ID,
) -> bool:
    """Return True if an Activated signal matches our registered shortcut and session."""
    if shortcut_id != expected_id:
        return False
    if expected_session and session_handle and session_handle != expected_session:
        return False
    return True


try:
    from PySide6.QtCore import QObject, Signal  # noqa: PLC0415

    _QT_AVAILABLE = True
except ImportError:  # pragma: no cover - pure helper testing without PySide6
    QObject = object  # type: ignore[assignment,misc]
    Signal = None  # type: ignore[assignment]
    _QT_AVAILABLE = False


class GlobalHotkeyManager(QObject):
    """Non-blocking manager for the `freefall-voice` XDG GlobalShortcuts portal binding."""

    if _QT_AVAILABLE:
        activated = Signal()

    def __init__(
        self,
        *,
        trigger: str = DEFAULT_TRIGGER,
        on_log: Callable[[str], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        if _QT_AVAILABLE:
            super().__init__(parent)
        self.trigger = normalize_trigger(trigger)
        self._on_log = on_log
        self._lock = threading.Lock()
        self._bus: Any = None
        self._loop: Any = None
        self._thread: threading.Thread | None = None
        self._subscriptions: list[int] = []
        self._session_handle: str | None = None
        self._active = False
        self._stopping = False

    @property
    def active(self) -> bool:
        return self._active

    def _log(self, message: str) -> None:
        if self._on_log is not None:
            try:
                self._on_log(message)
            except Exception:
                pass  # why: a failing log callback must not break the hotkey path — the event is already handled

    def start(self) -> bool:
        """Start background portal registration. Returns True if worker thread started."""
        with self._lock:
            if self._active or self._thread is not None:
                return self._active
            if not should_enable_portal():
                self._log("GlobalShortcuts portal skipped (disabled/offscreen/no DBus)")
                return False
            try:
                import gi  # noqa: PLC0415

                gi.require_version("Gio", "2.0")
                gi.require_version("GLib", "2.0")
                from gi.repository import Gio, GLib  # noqa: F401,PLC0415
            except Exception as exc:
                self._log(f"GlobalShortcuts portal unavailable (no gi/Gio): {exc}")
                return False

            self._stopping = False
            thread = threading.Thread(
                target=self._run_portal_loop,
                name="freefall-global-hotkey",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return True

    def _subscribe(self, bus: Any, iface: str, member: str, obj_path: str, callback: Callable[..., None]) -> int:
        from gi.repository import Gio  # noqa: PLC0415

        sub_id = int(
            bus.signal_subscribe(
                PORTAL_SERVICE,
                iface,
                member,
                obj_path,
                None,
                Gio.DBusSignalFlags.NONE,
                callback,
            )
        )
        with self._lock:
            self._subscriptions.append(sub_id)
        return sub_id

    def _unsubscribe(self, bus: Any, sub_id: int) -> None:
        try:
            bus.signal_unsubscribe(sub_id)
        except Exception:
            pass  # why: the bus may already be gone — unsubscribing is best effort during cleanup
        with self._lock:
            if sub_id in self._subscriptions:
                self._subscriptions.remove(sub_id)

    def _run_portal_loop(self) -> None:
        from gi.repository import Gio, GLib  # noqa: PLC0415

        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as exc:
            self._log(f"GlobalShortcuts session bus error: {exc}")
            with self._lock:
                self._thread = None
            return

        loop = GLib.MainLoop()
        with self._lock:
            if self._stopping:
                self._thread = None
                return
            self._bus = bus
            self._loop = loop

        def _on_activated(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _sig: str,
            params: Any,
        ) -> None:
            if self._stopping:
                return
            try:
                session_handle, shortcut_id, _ts, _opts = params.unpack()
            except Exception:
                return
            if is_matching_activation(
                str(session_handle),
                str(shortcut_id),
                expected_session=self._session_handle,
                expected_id=SHORTCUT_ID,
            ):
                self._log(f"GlobalShortcuts activated: {shortcut_id}")
                if _QT_AVAILABLE:
                    self.activated.emit()

        self._subscribe(bus, GLOBAL_SHORTCUTS_IFACE, "Activated", PORTAL_PATH, _on_activated)

        unique_name = str(bus.get_unique_name() or "")
        create_tok = f"freefall_hs_{secrets.token_hex(4)}"
        session_tok = f"freefall_s_{secrets.token_hex(4)}"
        create_req = build_request_handle(unique_name, create_tok)
        create_sub_holder: list[int] = []

        def _bind_shortcuts(session_handle: str) -> None:
            if self._stopping:
                return
            bind_tok = f"freefall_bs_{secrets.token_hex(4)}"
            bind_req = build_request_handle(unique_name, bind_tok)
            bind_sub_holder: list[int] = []

            def _on_bind_response(
                _conn: Any,
                _sender: str,
                _path: str,
                _iface: str,
                _sig: str,
                params: Any,
            ) -> None:
                if bind_sub_holder:
                    self._unsubscribe(bus, bind_sub_holder.pop())
                if self._stopping:
                    return
                try:
                    code, _results = params.unpack()
                except Exception:
                    return
                if int(code) != 0:
                    self._log(f"GlobalShortcuts BindShortcuts declined (code={code})")
                    self._active = False
                    return
                self._active = True
                self._log(f"GlobalShortcuts active ({SHORTCUT_ID}, trigger={self.trigger})")

            bind_sub_holder.append(self._subscribe(bus, REQUEST_IFACE, "Response", bind_req, _on_bind_response))
            shortcuts = [
                (
                    SHORTCUT_ID,
                    {
                        "description": GLib.Variant("s", SHORTCUT_DESCRIPTION),
                        "preferred_trigger": GLib.Variant("s", self.trigger),
                    },
                )
            ]
            args = GLib.Variant(
                "(oa(sa{sv})sa{sv})",
                (
                    session_handle,
                    shortcuts,
                    "",
                    {"handle_token": GLib.Variant("s", bind_tok)},
                ),
            )
            try:
                bus.call_sync(
                    PORTAL_SERVICE,
                    PORTAL_PATH,
                    GLOBAL_SHORTCUTS_IFACE,
                    "BindShortcuts",
                    args,
                    GLib.VariantType("(o)"),
                    Gio.DBusCallFlags.NONE,
                    5000,
                    None,
                )
            except Exception as exc:
                self._log(f"GlobalShortcuts BindShortcuts error: {exc}")
                if bind_sub_holder:
                    self._unsubscribe(bus, bind_sub_holder.pop())

        def _on_create_response(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _sig: str,
            params: Any,
        ) -> None:
            if create_sub_holder:
                self._unsubscribe(bus, create_sub_holder.pop())
            if self._stopping:
                return
            try:
                code, results = params.unpack()
            except Exception:
                return
            if int(code) != 0:
                self._log(f"GlobalShortcuts CreateSession declined (code={code})")
                return
            session_handle = str(results.get("session_handle") or "").strip() if isinstance(results, Mapping) else ""
            if not session_handle:
                self._log("GlobalShortcuts CreateSession returned no session_handle")
                return
            with self._lock:
                self._session_handle = session_handle
            _bind_shortcuts(session_handle)

        create_sub_holder.append(self._subscribe(bus, REQUEST_IFACE, "Response", create_req, _on_create_response))
        create_args = GLib.Variant(
            "(a{sv})",
            (
                {
                    "handle_token": GLib.Variant("s", create_tok),
                    "session_handle_token": GLib.Variant("s", session_tok),
                },
            ),
        )
        try:
            bus.call_sync(
                PORTAL_SERVICE,
                PORTAL_PATH,
                GLOBAL_SHORTCUTS_IFACE,
                "CreateSession",
                create_args,
                GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            self._log(f"GlobalShortcuts CreateSession sent (trigger={self.trigger})")
        except Exception as exc:
            self._log(f"GlobalShortcuts CreateSession error: {exc}")
            if create_sub_holder:
                self._unsubscribe(bus, create_sub_holder.pop())
            self._cleanup_bus_state()
            return

        try:
            loop.run()
        finally:
            self._cleanup_bus_state()

    def _cleanup_bus_state(self) -> None:
        with self._lock:
            bus = self._bus
            subs = list(self._subscriptions)
            session_handle = self._session_handle
            self._subscriptions.clear()
            self._session_handle = None
            self._bus = None
            self._loop = None
            self._thread = None
            self._active = False
        if bus is None:
            return
        for sub_id in subs:
            try:
                bus.signal_unsubscribe(sub_id)
            except Exception:
                pass  # why: the bus may already be closed — cleanup unsubscribes every id it can
        if session_handle:
            try:
                from gi.repository import Gio  # noqa: PLC0415

                bus.call(
                    PORTAL_SERVICE,
                    session_handle,
                    SESSION_IFACE,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                    None,
                )
            except Exception:
                pass  # why: closing the portal session is best effort — the portal may already be gone

    def stop(self) -> None:
        """Unsubscribe portal signals, close session handle, and stop GLib loop."""
        with self._lock:
            self._stopping = True
            self._active = False
            loop = self._loop
            thread = self._thread
        if loop is not None:
            try:
                loop.quit()
            except Exception:
                pass  # why: the loop may have ended already — stopping must not raise
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._cleanup_bus_state()
