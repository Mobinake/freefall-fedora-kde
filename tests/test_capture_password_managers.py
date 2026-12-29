"""freefall run on macOS leaves password managers out of its ScreenCaptureKit frames.

No screen is captured here: a stand-in module takes ScreenCaptureKit's place,
and the test checks which apps the backend's filter excludes.
"""

import sys
import types

from freefall.capture import backends


def test_password_managers_are_always_excluded(monkeypatch):
    monkeypatch.setitem(sys.modules, "ScreenCaptureKit", types.ModuleType("ScreenCaptureKit"))
    for asked in (None, [], ["com.example.notes"]):
        b = backends.SCKBackend(asked)
        assert backends.PASSWORD_MANAGER_BUNDLE_IDS <= b.exclude
        assert set(asked or []) <= b.exclude
