"""Pure-stdlib unit tests for Freefall Linux GUI helpers (no display required)."""

from __future__ import annotations

import io
import json
import math
import os
import stat
import struct
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest import mock

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

_TEST_DATA_DIR: tempfile.TemporaryDirectory[str] | None = None
_ORIG_XDG_DATA_HOME: str | None = None


def setUpModule() -> None:  # noqa: N802
    global _TEST_DATA_DIR, _ORIG_XDG_DATA_HOME
    _ORIG_XDG_DATA_HOME = os.environ.get("XDG_DATA_HOME")
    _TEST_DATA_DIR = tempfile.TemporaryDirectory(prefix="freefall-gui-tests-")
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

import apps_catalog  # noqa: E402
import config_store  # noqa: E402
import voice_stt  # noqa: E402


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
        self.assertEqual(cfg["stt"], config_store.DEFAULT_STT)
        self.assertEqual(cfg["stt_language"], "")

    def test_write_config_stt_and_child_env(self) -> None:
        config_store.write_config(
            "openrouter:deepseek/deepseek-v4.1-flash-1214",
            "local",
            1280,
            self.cfg_path,
            stt="openrouter:nvidia/parakeet-tdt-0.6b-v3",
            stt_language="es",
        )
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["stt"], "openrouter:nvidia/parakeet-tdt-0.6b-v3")
        self.assertEqual(cfg["stt_language"], "es")

        env = config_store.build_child_env(
            {"PATH": "/usr/bin"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env["FREEFALL_STT"], "openrouter:nvidia/parakeet-tdt-0.6b-v3")
        self.assertEqual(env["FREEFALL_STT_LANGUAGE"], "es")

        env_auto = config_store.build_child_env(
            {"PATH": "/usr/bin", "FREEFALL_STT_LANGUAGE": "es"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
            stt_language="",
        )
        self.assertNotIn("FREEFALL_STT_LANGUAGE", env_auto)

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


class OfficialIconTests(unittest.TestCase):
    def test_packaging_svg_uses_official_brand_geometry(self) -> None:
        svg_path = GUI_DIR.parent / "packaging" / "freefall.svg"
        svg = svg_path.read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 256 256"', svg)
        self.assertIn("#1C233B", svg)
        self.assertIn("#FF6233", svg)
        self.assertIn("M 3 3 L 18.43 7.34 A 9 9 0 1 1 7.34 18.43 Z", svg)
        self.assertNotIn("#1d4ed8", svg.lower())


class VoiceSttTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wav = Path(self._tmp.name) / "sample.wav"
        self.wav.write_bytes(b"RIFF" + b"\x00" * 1500)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_stt_spec(self) -> None:
        self.assertEqual(
            voice_stt.parse_stt_spec("openrouter:openai/whisper-large-v3-turbo"),
            ("openrouter", "openai/whisper-large-v3-turbo"),
        )
        self.assertEqual(voice_stt.parse_stt_spec("whisper-local"), ("whisper-local", "whisper-1"))
        self.assertEqual(voice_stt.parse_stt_spec("whisper-local:small"), ("whisper-local", "small"))
        self.assertEqual(voice_stt.parse_stt_spec("off"), ("off", ""))
        self.assertEqual(voice_stt.parse_stt_spec(""), ("off", ""))
        with self.assertRaises(ValueError):
            voice_stt.parse_stt_spec("openrouter:")
        with self.assertRaises(ValueError):
            voice_stt.parse_stt_spec("unknown:model")

    def test_is_loopback_url(self) -> None:
        self.assertTrue(voice_stt.is_loopback_url("http://127.0.0.1:8178/v1"))
        self.assertTrue(voice_stt.is_loopback_url("http://[::1]:8178/v1"))
        self.assertTrue(voice_stt.is_loopback_url("https://127.0.0.2:8443/v1"))
        self.assertFalse(voice_stt.is_loopback_url("http://localhost:8178/v1"))
        self.assertFalse(voice_stt.is_loopback_url("http://192.168.1.10:8178/v1"))
        self.assertFalse(voice_stt.is_loopback_url("http://user:pass@127.0.0.1:8178/v1"))
        self.assertFalse(voice_stt.is_loopback_url("http://127.0.0.1:8178/v1?x=1"))
        self.assertFalse(voice_stt.is_loopback_url("http://127.0.0.1:8178/v1#frag"))
        self.assertFalse(voice_stt.is_loopback_url("http://[::ffff:127.0.0.1]:8178/v1"))
        self.assertFalse(voice_stt.is_loopback_url("file:///etc/passwd"))

    def test_redact_secret(self) -> None:
        secret = "sk-or-v1-supersecret-9999"
        msg = f"Failed auth Authorization: Bearer {secret} key={secret}"
        redacted = voice_stt.redact_secret(msg, (secret,))
        self.assertNotIn(secret, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_transcribe_errors_tiny_and_off(self) -> None:
        tiny = Path(self._tmp.name) / "tiny.wav"
        tiny.write_bytes(b"RIFF123")
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_file(tiny, "openrouter:openai/whisper-large-v3-turbo", env={"OPENROUTER_API_KEY": "sk-test"})
        with self.assertRaises(ValueError):
            voice_stt.transcribe_file(self.wav, "off")

    def test_transcribe_openrouter_payload_and_strip(self) -> None:
        captured: dict[str, object] = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps({"text": "  Hola, abre el navegador. "}).encode("utf-8")

        class _FakeOpener:
            def open(self, req, timeout=30.0):
                captured["url"] = req.full_url
                captured["headers"] = {k.lower(): v for k, v in req.header_items()}
                captured["body"] = req.data
                captured["timeout"] = timeout
                return _FakeResp()

        with mock.patch("urllib.request.build_opener", return_value=_FakeOpener()):
            text = voice_stt.transcribe_file(
                self.wav,
                "openrouter:openai/whisper-large-v3-turbo",
                language="es",
                env={"OPENROUTER_API_KEY": "sk-or-secret-test-key"},
            )
        self.assertEqual(text, "Hola, abre el navegador.")
        self.assertEqual(captured["url"], "https://openrouter.ai/api/v1/audio/transcriptions")
        headers = captured["headers"]
        assert isinstance(headers, dict)
        self.assertEqual(headers["authorization"], "Bearer sk-or-secret-test-key")
        self.assertTrue(headers["content-type"].startswith("multipart/form-data; boundary="))
        body = captured["body"]
        assert isinstance(body, bytes)
        self.assertIn(b'name="model"\r\n\r\nopenai/whisper-large-v3-turbo', body)
        self.assertIn(b'name="language"\r\n\r\nes', body)
        self.assertIn(b'name="response_format"\r\n\r\njson', body)
        self.assertIn(b'name="file"; filename="audio.wav"', body)
        self.assertIn(self.wav.read_bytes(), body)

    def test_remote_base_url_validation(self) -> None:
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_file(
                self.wav,
                "openrouter:openai/whisper-large-v3-turbo",
                env={
                    "OPENROUTER_API_KEY": "sk-or-secret-key",
                    "FREEFALL_OPENROUTER_BASE_URL": "http://example.com/v1",
                },
            )
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_file(
                self.wav,
                "openrouter:openai/whisper-large-v3-turbo",
                env={
                    "OPENROUTER_API_KEY": "sk-or-secret-key",
                    "FREEFALL_OPENROUTER_BASE_URL": "https://user:pass" + "@openrouter.ai/api/v1",
                },
            )

        class _OkResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps({"text": "ok"}).encode("utf-8")

        class _OkOpener:
            def open(self, req, timeout=30.0):
                return _OkResp()

        with mock.patch("urllib.request.build_opener", return_value=_OkOpener()):
            out = voice_stt.transcribe_file(
                self.wav,
                "openrouter:openai/whisper-large-v3-turbo",
                env={
                    "OPENROUTER_API_KEY": "sk-or-secret-key",
                    "FREEFALL_OPENROUTER_BASE_URL": "http://example.com/v1",
                    "FREEFALL_ALLOW_CLEARTEXT_BASE_URL": "1",
                },
            )
        self.assertEqual(out, "ok")

    def test_transcribe_http_error_redacts_before_truncate(self) -> None:
        secret = "sk-or-leak-straddle-1234567890"
        prefix = "x" * 290
        payload = json.dumps({"error": {"message": f"{prefix}{secret} trailing"}})

        class _ErrOpener:
            def open(self, req, timeout=30.0):
                raise urllib.error.HTTPError(
                    req.full_url,
                    401,
                    "Unauthorized",
                    hdrs=None,
                    fp=io.BytesIO(payload.encode("utf-8")),
                )

        with mock.patch("urllib.request.build_opener", return_value=_ErrOpener()):
            with self.assertRaises(voice_stt.SttError) as ctx:
                voice_stt.transcribe_file(
                    self.wav,
                    "openrouter:openai/whisper-large-v3-turbo",
                    env={"OPENROUTER_API_KEY": secret},
                )
        msg = str(ctx.exception)
        self.assertNotIn(secret, msg)
        self.assertNotIn("sk-or-leak", msg)
        self.assertIn("[REDACTED]", msg)

    def test_transcribe_whisper_local_loopback_enforced(self) -> None:
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_file(
                self.wav,
                "whisper-local",
                env={"FREEFALL_WHISPER_LOCAL_BASE_URL": "http://localhost:8178/v1"},
            )

        captured: dict[str, object] = {}

        class _LocalResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps({"text": "  local ok "}).encode("utf-8")

        class _LocalOpener:
            def open(self, req, timeout=30.0):
                captured["url"] = req.full_url
                captured["headers"] = {k.lower(): v for k, v in req.header_items()}
                return _LocalResp()

        with mock.patch("urllib.request.build_opener", return_value=_LocalOpener()) as build_mock:
            out = voice_stt.transcribe_file(
                self.wav,
                "whisper-local",
                env={"FREEFALL_WHISPER_LOCAL_BASE_URL": "http://127.0.0.1:8178/v1"},
            )
        self.assertEqual(out, "local ok")
        self.assertEqual(captured["url"], "http://127.0.0.1:8178/v1/audio/transcriptions")
        headers = captured["headers"]
        assert isinstance(headers, dict)
        self.assertNotIn("authorization", headers)
        self.assertTrue(any(isinstance(h, voice_stt._NoRedirectHandler) for h in build_mock.call_args.args))


class AppsCatalogTests(unittest.TestCase):
    def test_extract_exec_token(self) -> None:
        cases = {
            "/usr/bin/firefox %u": "firefox",
            '"/opt/My App/my-app" --flag %F': "my-app",
            "env FOO=1 BAR=2 /usr/bin/kate -b %U": "kate",
            "flatpak run --branch=stable --arch=x86_64 org.mozilla.firefox @@u %u @@": "firefox",
            'sh -c "exec /usr/bin/konsole --workdir ~"': "konsole",
            "nice -n 5 gedit": "gedit",
        }
        for line, expected in cases.items():
            with self.subTest(line=line):
                self.assertEqual(apps_catalog.extract_exec_token(line), expected)

    def test_discover_and_filter_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            user_apps = home / ".local" / "share" / "applications"
            flatpak_apps = home / ".local" / "share" / "flatpak" / "exports" / "share" / "applications"
            sys_xdg = base / "xdg"
            sys_apps = sys_xdg / "applications"
            for d in (user_apps, flatpak_apps, sys_apps):
                d.mkdir(parents=True)

            # Higher-priority user override
            (sys_apps / "kate.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Kate System\nExec=/usr/bin/kate %U\nIcon=kate\n",
                encoding="utf-8",
            )
            (user_apps / "kate.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Kate User\nName[es]=Editor Kate\n"
                "Exec=kate %U\nIcon=kate\nKeywords=text;editor;\n",
                encoding="utf-8",
            )
            # Hidden / NoDisplay / Freefall excluded
            (sys_apps / "hidden.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Hidden\nExec=hidden\nHidden=true\n",
                encoding="utf-8",
            )
            (sys_apps / "nodisp.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=NoDisp\nExec=nodisp\nNoDisplay=true\n",
                encoding="utf-8",
            )
            (sys_apps / "ai.freefall.app.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Freefall\nExec=freefall-linux\n",
                encoding="utf-8",
            )
            # Flatpak app
            (flatpak_apps / "org.mozilla.firefox.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Firefox\nGenericName=Web Browser\n"
                "Exec=flatpak run --branch=stable org.mozilla.firefox %u\nIcon=firefox\n",
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"LC_ALL": "es_AR.UTF-8"}, clear=False):
                apps = apps_catalog.discover_installed_apps(
                    xdg_data_dirs=[sys_xdg],
                    home=home,
                    running_names={"firefox"},
                )

            ids = [a.desktop_id for a in apps]
            self.assertEqual(ids, ["org.mozilla.firefox", "kate"])  # running first
            self.assertTrue(apps[0].running)
            self.assertEqual(apps[0].exec_token, "firefox")
            self.assertEqual(apps[1].name, "Kate User")
            self.assertEqual(apps[1].localized_name, "Editor Kate")
            self.assertEqual(apps[1].display_name, "Editor Kate")

            self.assertEqual(len(apps_catalog.filter_apps(apps, "")), 2)
            self.assertEqual([a.desktop_id for a in apps_catalog.filter_apps(apps, "browser")], ["org.mozilla.firefox"])
            self.assertEqual([a.desktop_id for a in apps_catalog.filter_apps(apps, "kate user")], ["kate"])
            self.assertEqual(apps_catalog.filter_apps(apps, "nonexistent"), [])


class GuiIconsAndLoggingTests(unittest.TestCase):
    def test_new_ui_icons_are_distinct_and_live_state_styled(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import icons  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")

        required = ("live", "drive", "speaker", "speaker_off", "optional", "refresh")
        svgs: dict[str, str] = {}
        fallback_svg = icons._ui_svg("__nonexistent__", "#FFFFFF")
        for name in required:
            svg = icons._ui_svg(name, "#FFFFFF")
            self.assertIn("<svg", svg)
            self.assertNotEqual(svg, fallback_svg, f"icon {name!r} fell back to dot")
            svgs[name] = svg

        self.assertEqual(len(set(svgs.values())), len(required))
        self.assertNotEqual(svgs["live"], icons._ui_svg("mic", "#FFFFFF"))
        self.assertEqual(icons.state_color("live"), icons.LIVE)
        self.assertIn("#22C89B", icons._drop_svg("live", private=False))

    def test_redact_log_text_and_rotating_log(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")

        secret = "or-custom-secret-token-xyz987"
        raw = (
            f"Authorization: Bearer sk-or-v1-abcdefgh12345678 "
            f"api_key={secret} bare=sk-proj-1234567890"
        )
        redacted = freefall_gui._redact_log_text(raw, (secret,))
        self.assertNotIn(secret, redacted)
        self.assertNotIn("sk-or-v1-abcdefgh12345678", redacted)
        self.assertNotIn("sk-proj-1234567890", redacted)
        self.assertIn("[REDACTED]", redacted)

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "freefall" / "gui.log"
            logger = freefall_gui._GuiSessionLog(path=log_path, max_bytes=16 * 1024)
            logger.write("event:say", f"Hello secret={secret}")
            self.assertTrue(log_path.is_file())
            mode = stat.S_IMODE(os.lstat(log_path).st_mode)
            self.assertEqual(mode, 0o600)
            content = log_path.read_text(encoding="utf-8")
            self.assertIn("[event:say]", content)
            self.assertNotIn(secret, content)

    def test_redact_log_text_json_url_and_google_keys(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")

        cases = [
            (
                '{"api_key": "1234567890abcdef"}',
                '{"api_key": "[REDACTED]"}',
                ("1234567890abcdef",),
            ),
            (
                '{"api_key":"abcDEF123456","access_token":"xyz987654321"}',
                '{"api_key":"[REDACTED]","access_token":"[REDACTED]"}',
                ("abcDEF123456", "xyz987654321"),
            ),
            (
                "https://example.test/v1?key=secretValue999&foo=bar",
                "https://example.test/v1?key=[REDACTED]&foo=bar",
                ("secretValue999",),
            ),
            (
                "https://example.test/v1?api_key=secretApiKey888&foo=bar",
                "https://example.test/v1?api_key=[REDACTED]&foo=bar",
                ("secretApiKey888",),
            ),
            (
                "AIzaSyDummyKeyValue1234567890abcd",
                "[REDACTED]",
                ("AIzaSyDummyKeyValue1234567890abcd",),
            ),
            (
                '{"refresh_token": "ref987654321", "password": "pwSecretValue"}',
                '{"refresh_token": "[REDACTED]", "password": "[REDACTED]"}',
                ("ref987654321", "pwSecretValue"),
            ),
            (
                '{"authorization": "Bearer sk-or-v1-abcdefgh12345678"}',
                '{"authorization": "Bearer [REDACTED]"}',
                ("sk-or-v1-abcdefgh12345678",),
            ),
        ]
        for raw, expected, secrets in cases:
            with self.subTest(raw=raw):
                redacted = freefall_gui._redact_log_text(raw)
                self.assertEqual(redacted, expected)
                for secret in secrets:
                    self.assertNotIn(secret, redacted)

    def test_parse_args_supports_mode_and_smoke_flags(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")

        parsed = freefall_gui._parse_args(
            [
                "--expanded",
                "--mode",
                "guide",
                "--smoke-live-preview",
                "--smoke-doctor-sample",
                "--smoke-settings-screenshot",
                "/tmp/s.png",
                "--smoke-resized-screenshot",
                "/tmp/r.png",
            ]
        )
        self.assertTrue(parsed.expanded)
        self.assertEqual(parsed.mode, "guide")
        self.assertTrue(parsed.smoke_live_preview)
        self.assertTrue(parsed.smoke_doctor_sample)
        self.assertEqual(parsed.smoke_settings_screenshot, "/tmp/s.png")
        self.assertEqual(parsed.smoke_resized_screenshot, "/tmp/r.png")

    def test_wav_peak_rms_and_ms(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")

        sample_rate = 16000
        with tempfile.TemporaryDirectory() as tmp:
            silent_wav = Path(tmp) / "silent.wav"
            with wave.open(str(silent_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(b"\x00\x00" * (sample_rate // 2))
            peak, ms = freefall_gui._wav_peak_rms_and_ms(silent_wav)
            self.assertEqual(peak, 0.0)
            self.assertEqual(ms, 500)
            self.assertTrue(freefall_gui._should_skip_ptt_audio(peak, ms))

            tone_wav = Path(tmp) / "tone.wav"
            frames = bytearray()
            for i in range(sample_rate // 2):
                sample = int(16000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
                frames.extend(struct.pack("<h", sample))
            with wave.open(str(tone_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(bytes(frames))
            tone_peak, tone_ms = freefall_gui._wav_peak_rms_and_ms(tone_wav)
            self.assertGreater(tone_peak, 0.2)
            self.assertEqual(tone_ms, 500)
            self.assertFalse(freefall_gui._should_skip_ptt_audio(tone_peak, tone_ms))

            short_wav = Path(tmp) / "short.wav"
            with wave.open(str(short_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(bytes(frames[: (sample_rate // 10) * 2]))
            short_peak, short_ms = freefall_gui._wav_peak_rms_and_ms(short_wav)
            self.assertGreater(short_peak, 0.2)
            self.assertEqual(short_ms, 100)
            self.assertTrue(freefall_gui._should_skip_ptt_audio(short_peak, short_ms))

            bad_wav = Path(tmp) / "bad.wav"
            bad_wav.write_bytes(b"not a wav")
            self.assertEqual(freefall_gui._wav_peak_rms_and_ms(bad_wav), (0.0, 0))

    def test_ptt_silence_hallucination_rejected(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import live_voice  # noqa: PLC0415
        except ImportError:
            self.skipTest("live_voice not importable")

        self.assertTrue(live_voice.is_likely_hallucination("Thank you.", 0.012, 600))
        self.assertTrue(live_voice.is_likely_hallucination("Thank you.", 0.05, 300))
        self.assertFalse(live_voice.is_likely_hallucination("Thank you.", 0.12, 1200))
        self.assertFalse(live_voice.is_likely_hallucination("Open Brave browser", 0.02, 1000))


class WindowResizePersistenceTests(unittest.TestCase):
    def _ensure_qapp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication  # noqa: PLC0415
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")
        app = QApplication.instance() or QApplication([])
        return app, freefall_gui

    def test_clamp_popover_size_bounds_and_auto_height(self) -> None:
        _app, freefall_gui = self._ensure_qapp()
        # Default / 0 width falls back to WINDOW_WIDTH; 0 height stays auto-fit.
        self.assertEqual(freefall_gui._clamp_popover_size(0, 0), (freefall_gui.WINDOW_WIDTH, 0))
        # Tiny dimensions clamp to minimums.
        self.assertEqual(freefall_gui._clamp_popover_size(120, 80), (config_store.WINDOW_WIDTH_MIN, 320))
        # Huge dimensions clamp to global maxima.
        self.assertEqual(freefall_gui._clamp_popover_size(2400, 1800), (1100, 900))
        # Screen-available bounds clamp tighter when provided.
        self.assertEqual(
            freefall_gui._clamp_popover_size(1050, 850, avail_w=800, avail_h=600),
            (776, 540),
        )

    def test_save_and_restore_window_geometry_preserves_other_config(self) -> None:
        _app, freefall_gui = self._ensure_qapp()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            old_cfg_home = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = tmp
            try:
                ff_dir = Path(tmp) / "freefall"
                ff_dir.mkdir(parents=True, exist_ok=True)
                cfg_path = ff_dir / "config.toml"
                config_store.write_config(
                    "openrouter:test/model",
                    "local",
                    1280,
                    path=cfg_path,
                    stt="whisper-local",
                    stt_language="es",
                    tts="openai:gpt-4o-mini-tts",
                    tts_enabled=False,
                    tts_rate=1.25,
                )
                win = freefall_gui.FreefallWindow(
                    start_expanded=True,
                    warmup_tts=False,
                )
                try:
                    self.assertIsNotNone(win.resize_grip)
                    self.assertIsNotNone(win.pill_resize_handle)
                    win._popover_width = 680
                    win._popover_height = 600
                    win._apply_window_dimensions()
                    self.assertEqual(win.popover.width(), 680)
                    self.assertEqual(win.popover.height(), 600)
                    win._save_window_geometry()

                    saved = config_store.read_config(cfg_path)
                    self.assertEqual(saved["window_width"], 680)
                    self.assertEqual(saved["window_height"], 600)
                    # Unrelated settings must stay intact.
                    self.assertEqual(saved["provider"], "openrouter:test/model")
                    self.assertEqual(saved["decider"], "local")
                    self.assertEqual(saved["max_width"], 1280)
                    self.assertEqual(saved["stt"], "whisper-local")
                    self.assertEqual(saved["stt_language"], "es")
                    self.assertEqual(saved["tts"], "openai:gpt-4o-mini-tts")
                    self.assertFalse(saved["tts_enabled"])
                    self.assertAlmostEqual(saved["tts_rate"], 1.25, places=2)

                    win._reset_window_geometry()
                    self.assertEqual(win._popover_width, freefall_gui.WINDOW_WIDTH)
                    self.assertEqual(win._popover_height, 0)
                    saved_reset = config_store.read_config(cfg_path)
                    self.assertEqual(saved_reset["window_width"], 0)
                    self.assertEqual(saved_reset["window_height"], 0)
                finally:
                    win.close()
            finally:
                if old_cfg_home is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_cfg_home

    def test_extreme_shrink_resize_clamps_to_min_not_default_width(self) -> None:
        _app, freefall_gui = self._ensure_qapp()
        win = freefall_gui.FreefallWindow(
            start_expanded=True,
            warmup_tts=False,
        )
        try:
            for start_w, start_h in ((480, 500), (640, 520)):
                win._popover_width = start_w
                win._popover_height = start_h
                win._resize_start_size = (start_w, start_h)
                win._on_resize_delta(-2000, -2000)
                self.assertEqual((win._popover_width, win._popover_height), (360, 320))

            win._popover_width = 480
            win._resize_start_size = (480, 500)
            win._on_pill_resize_delta(-2000, 0)
            self.assertEqual(win._popover_width, 360)
        finally:
            win.close()


class LiveStreamingDriveTests(unittest.TestCase):
    def _make_window(self, **kwargs):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication  # noqa: PLC0415
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")
        QApplication.instance() or QApplication([])
        kwargs.setdefault("start_expanded", True)
        kwargs.setdefault("warmup_tts", False)
        return freefall_gui.FreefallWindow(**kwargs)

    def test_early_task_buffering_and_flush_on_live_ready(self) -> None:
        from unittest.mock import MagicMock, patch  # noqa: PLC0415

        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = False
            win._live_pending_tasks = []
            win._live_mic = MagicMock()  # type: ignore[assignment]
            win._live_mic.is_running = True
            win._live_mic.start.return_value = True

            win._dispatch_live_task("Open Brave", source="voice", queue=True)
            win._dispatch_live_task("Check mail", source="live-stream", queue=True)
            self.assertEqual(sent, [])
            self.assertEqual(len(win._live_pending_tasks), 2)

            with patch("live_voice.find_live_capture_cmd", return_value=["pw-record", "--raw"]):
                win._dispatch_event({"event": "live.ready"})

            self.assertTrue(win._live_backend_ready)
            self.assertEqual(win._live_pending_tasks, [])
            self.assertEqual(
                sent,
                [
                    {"op": "task", "text": "Open Brave", "queue": True},
                    {"op": "task", "text": "Check mail", "queue": True},
                ],
            )
        finally:
            win.close()

    def test_interim_shows_caption_only_and_final_dispatches_full_utterance(self) -> None:
        from unittest.mock import MagicMock  # noqa: PLC0415

        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 1
            win._live_interim_busy = True

            win._on_live_speech_start()
            seq = win._live_utterance_seq
            win._speaker.stop.assert_called_once()

            win._on_live_interim_result(1, seq, "Open Brave and search Python", 0.08, 900)
            self.assertFalse(win._live_interim_busy)
            self.assertEqual(sent, [])
            self.assertIn("Hearing: Open Brave and search Python", win._live_last_transcript)

            win._on_live_stt_result(1, "Open Brave and search Python", 0.08, 1600, utt_seq=seq)
            self.assertEqual(
                sent,
                [{"op": "task", "text": "Open Brave and search Python", "queue": True}],
            )
        finally:
            win.close()

    def test_interim_voice_stop_cancels_and_clears_pending(self) -> None:
        from unittest.mock import MagicMock  # noqa: PLC0415

        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 3
            win._live_pending_tasks = [("Open mail", "voice", True)]

            win._on_live_speech_start()
            seq = win._live_utterance_seq
            win._speaker.stop.reset_mock()

            win._on_live_interim_result(3, seq, "para", 0.09, 550)
            self.assertEqual(sent, [{"op": "cancel"}])
            self.assertEqual(win._live_pending_tasks, [])
            win._speaker.stop.assert_called_once()

            # Trailing final for same cancelled utterance must not dispatch.
            win._on_live_stt_result(3, "para", 0.09, 600, utt_seq=seq)
            self.assertEqual(sent, [{"op": "cancel"}])
        finally:
            win.close()

    def test_stale_generation_interim_result_preserves_busy_flag(self) -> None:
        win = self._make_window()
        try:
            win._live_active = True
            win._live_gen = 2
            win._live_interim_busy = True
            win._on_live_interim_result(1, 1, "stale text", 0.2, 600)
            self.assertTrue(win._live_interim_busy)
        finally:
            win.close()

    def test_voice_stop_resets_queued_count(self) -> None:
        from unittest.mock import MagicMock  # noqa: PLC0415

        win = self._make_window()
        try:
            win._write_stdin_json = lambda _payload: None  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 4

            win._live_queued_count = 3
            win._on_live_speech_start()
            seq = win._live_utterance_seq
            win._on_live_interim_result(4, seq, "para", 0.09, 550)
            self.assertEqual(win._live_queued_count, 0)

            win._live_queued_count = 2
            win._on_live_speech_start()
            seq2 = win._live_utterance_seq
            win._on_live_stt_result(4, "para", 0.09, 600, utt_seq=seq2)
            self.assertEqual(win._live_queued_count, 0)
        finally:
            win.close()

    def test_back_to_back_utterance_final_uses_retired_extractor(self) -> None:
        from unittest.mock import MagicMock  # noqa: PLC0415

        win = self._make_window()
        try:
            sent: list[dict] = []
            win._write_stdin_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
            win._speaker.stop = MagicMock()  # type: ignore[method-assign]
            win._live_active = True
            win._live_backend_ready = True
            win._live_gen = 2

            win._on_live_speech_start()
            seq1 = win._live_utterance_seq
            win._on_live_interim_result(2, seq1, "Open Brave and then", 0.08, 800)
            self.assertEqual(sent, [])

            # Second utterance starts before first utterance's final STT returns.
            win._on_live_speech_start()
            win._on_live_stt_result(2, "Open Brave and then search Rust", 0.08, 1400, utt_seq=seq1)
            self.assertEqual(
                sent,
                [{"op": "task", "text": "Open Brave and then search Rust", "queue": True}],
            )
        finally:
            win.close()

    def test_task_queued_and_turn_done_update_queue_count(self) -> None:
        win = self._make_window()
        try:
            win._live_active = True
            win._live_queued_count = 0
            win._dispatch_event({"event": "task.queued", "text": "Check email", "depth": 2})
            self.assertEqual(win._live_queued_count, 2)
            self.assertFalse(win.timeline_scroll.isHidden())
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertEqual(win._live_queued_count, 1)
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 1})
            self.assertEqual(win._live_queued_count, 0)
            win._dispatch_event({"event": "turn.done", "ok": True, "actions": 0})
            self.assertEqual(win._live_queued_count, 0)
        finally:
            win.close()

    def test_start_live_mode_switches_guide_to_drive_and_starts_mic_immediately(self) -> None:
        from unittest.mock import MagicMock, patch  # noqa: PLC0415

        win = self._make_window(initial_mode="guide")
        try:
            win._live_mic.start = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._start_process = MagicMock()  # type: ignore[method-assign]
            with (
                patch("config_store.has_key_for_provider", return_value=(True, None)),
                patch(
                    "config_store.secret_status",
                    return_value=config_store.SecretStatus("OPENROUTER_API_KEY", "env", True, "sk-***"),
                ),
                patch("live_voice.find_live_capture_cmd", return_value=["pw-record", "--raw"]),
                patch("freefall_gui._find_freefall_backend", return_value=("/bin/true", [], False)),
            ):
                win.start_live_mode()
            self.assertEqual(win._mode, "drive")
            self.assertTrue(win._live_active)
            self.assertFalse(win._live_backend_ready)
            win._live_mic.start.assert_called_once()
        finally:
            win.close()


class UniversalTtsAndSettingsTests(unittest.TestCase):
    def _ensure_qapp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication  # noqa: PLC0415
            import freefall_gui  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")
        QApplication.instance() or QApplication([])
        return freefall_gui

    def test_say_event_speaks_in_drive_and_live_and_respects_disabled(self) -> None:
        from unittest.mock import MagicMock  # noqa: PLC0415

        freefall_gui = self._ensure_qapp()
        import tts_engine  # noqa: PLC0415

        win = freefall_gui.FreefallWindow(start_expanded=True, warmup_tts=False)
        try:
            self.assertIsInstance(win._speaker, tts_engine.TtsSpeaker)
            win._speaker.speak = MagicMock(return_value=True)  # type: ignore[method-assign]
            win._speaker.is_available = MagicMock(return_value=True)  # type: ignore[method-assign]

            # Regular Drive mode (_live_active=False) must still speak `say`.
            win._live_active = False
            win._set_tts_enabled(True, persist=False)
            win._dispatch_event({"event": "say", "text": "Opened Brave browser."})
            win._speaker.speak.assert_called_once()
            self.assertEqual(win._speaker.speak.call_args.args[0], "Opened Brave browser.")

            # Live mode (_live_active=True) must also speak `say`.
            win._speaker.speak.reset_mock()
            win._live_active = True
            win._dispatch_event({"event": "say", "text": "Sure, I am listening."})
            win._speaker.speak.assert_called_once()
            self.assertEqual(win._speaker.speak.call_args.args[0], "Sure, I am listening.")

            # Disabled TTS must NOT speak.
            win._speaker.speak.reset_mock()
            win._set_tts_enabled(False, persist=False)
            self.assertFalse(win._tts_enabled)
            self.assertFalse(win._live_tts_enabled)
            win._dispatch_event({"event": "say", "text": "Should stay silent."})
            win._speaker.speak.assert_not_called()
        finally:
            win.close()

    def test_settings_dialog_loads_and_saves_tts_fields(self) -> None:
        freefall_gui = self._ensure_qapp()
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg_home = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = tmp
            try:
                cfg = {
                    "provider": "openrouter:deepseek/deepseek-v4.1-flash-1214",
                    "decider": "local",
                    "max_width": 1280,
                    "stt": "whisper-local",
                    "stt_language": "es",
                    "tts": "openai:gpt-4o-mini-tts",
                    "tts_enabled": False,
                    "tts_rate": 1.35,
                }
                dlg = freefall_gui.SettingsDialog(cfg)
                try:
                    self.assertEqual(dlg.tts_box.currentText(), "openai:gpt-4o-mini-tts")
                    self.assertFalse(dlg.tts_enabled_cb.isChecked())
                    self.assertAlmostEqual(dlg.tts_rate_spin.value(), 1.35, places=2)

                    dlg.tts_box.setCurrentText("piper")
                    dlg.tts_enabled_cb.setChecked(True)
                    dlg.tts_rate_spin.setValue(1.15)
                    dlg._on_save()

                    saved = dlg.saved_config()
                    self.assertIsNotNone(saved)
                    assert saved is not None
                    self.assertEqual(saved["tts"], "piper")
                    self.assertTrue(saved["tts_enabled"])
                    self.assertAlmostEqual(saved["tts_rate"], 1.15, places=2)

                    persisted = config_store.read_config(Path(tmp) / "freefall" / "config.toml")
                    self.assertEqual(persisted["tts"], "piper")
                    self.assertTrue(persisted["tts_enabled"])
                    self.assertAlmostEqual(persisted["tts_rate"], 1.15, places=2)
                finally:
                    dlg.close()
            finally:
                if old_cfg_home is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_cfg_home

    def test_header_tts_toggle_syncs_and_persists(self) -> None:
        freefall_gui = self._ensure_qapp()
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg_home = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = tmp
            try:
                win = freefall_gui.FreefallWindow(start_expanded=True, warmup_tts=False)
                try:
                    self.assertIsNotNone(win.tts_toggle_btn)
                    win._toggle_header_tts()
                    first_state = win._tts_enabled
                    self.assertEqual(win._live_tts_enabled, first_state)
                    saved = config_store.read_config(Path(tmp) / "freefall" / "config.toml")
                    self.assertEqual(saved["tts_enabled"], first_state)

                    win._toggle_header_tts()
                    self.assertEqual(win._tts_enabled, not first_state)
                    self.assertEqual(win._live_tts_enabled, not first_state)
                finally:
                    win.close()
            finally:
                if old_cfg_home is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_cfg_home


class PiiConfigAndHelpersTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg_dir = self.base / "freefall"
        self.cfg_path = self.cfg_dir / "config.toml"
        self.sec_path = self.cfg_dir / "secrets.env"
        self.models_dir = self.base / "models"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_config_pii_defaults_when_missing(self) -> None:
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["pii_redaction"], "off")
        self.assertEqual(cfg["pii_redaction_model"], "rfdetr:v11")
        self.assertAlmostEqual(cfg["pii_redaction_threshold"], 0.30)
        self.assertEqual(cfg["pii_redaction_padding"], 0)

    def test_write_and_read_config_pii_round_trip_preserves_existing_keys(self) -> None:
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        self.cfg_path.write_text(
            '# user comment\n'
            'provider = "openrouter:old/model"\n'
            'custom_flag = true\n',
            encoding="utf-8",
        )
        config_store.write_config(
            "openrouter:deepseek/deepseek-v4.1-flash-1214",
            "local",
            1280,
            self.cfg_path,
            pii_redaction="on",
            pii_redaction_model="rfdetr:v38",
            pii_redaction_threshold=0.45,
            pii_redaction_padding=4,
        )
        raw = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("# user comment", raw)
        self.assertIn("custom_flag = true", raw)

        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["pii_redaction"], "on")
        self.assertEqual(cfg["pii_redaction_model"], "rfdetr:v38")
        self.assertAlmostEqual(cfg["pii_redaction_threshold"], 0.45)
        self.assertEqual(cfg["pii_redaction_padding"], 4)

        # Updating unrelated keys preserves existing PII values.
        config_store.write_config(
            "openrouter:anthropic/claude-haiku-5.5",
            "local",
            1600,
            self.cfg_path,
        )
        cfg2 = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg2["pii_redaction"], "on")
        self.assertEqual(cfg2["pii_redaction_model"], "rfdetr:v38")
        self.assertAlmostEqual(cfg2["pii_redaction_threshold"], 0.45)
        self.assertEqual(cfg2["pii_redaction_padding"], 4)

    def test_read_config_normalizes_invalid_pii_values(self) -> None:
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        self.cfg_path.write_text(
            'pii_redaction = "maybe"\n'
            'pii_redaction_model = "   "\n'
            "pii_redaction_threshold = 2.5\n"
            "pii_redaction_padding = -3\n",
            encoding="utf-8",
        )
        cfg = config_store.read_config(self.cfg_path)
        self.assertEqual(cfg["pii_redaction"], "off")
        self.assertEqual(cfg["pii_redaction_model"], "rfdetr:v11")
        self.assertAlmostEqual(cfg["pii_redaction_threshold"], 1.0)
        self.assertEqual(cfg["pii_redaction_padding"], 0)

    def test_build_child_env_propagates_pii_from_config_and_overrides(self) -> None:
        config_store.write_config(
            "fake:demo",
            "local",
            1280,
            self.cfg_path,
            pii_redaction="on",
            pii_redaction_model="rfdetr:v38",
            pii_redaction_threshold=0.50,
            pii_redaction_padding=6,
        )
        env = config_store.build_child_env(
            {"PATH": "/usr/bin"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env["FREEFALL_PII_REDACTION"], "on")
        self.assertEqual(env["FREEFALL_PII_REDACTION_MODEL"], "rfdetr:v38")
        self.assertEqual(env["FREEFALL_PII_REDACTION_THRESHOLD"], "0.50")
        self.assertEqual(env["FREEFALL_PII_REDACTION_PADDING"], "6")

        env_override = config_store.build_child_env(
            {"PATH": "/usr/bin"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
            pii_redaction="off",
            pii_redaction_model="rfdetr:v11",
            pii_redaction_threshold=0.35,
            pii_redaction_padding=2,
        )
        self.assertEqual(env_override["FREEFALL_PII_REDACTION"], "off")
        self.assertEqual(env_override["FREEFALL_PII_REDACTION_MODEL"], "rfdetr:v11")
        self.assertEqual(env_override["FREEFALL_PII_REDACTION_THRESHOLD"], "0.35")
        self.assertEqual(env_override["FREEFALL_PII_REDACTION_PADDING"], "2")

        # Existing explicit env vars win when no override args are supplied.
        env_existing = config_store.build_child_env(
            {
                "PATH": "/usr/bin",
                "FREEFALL_PII_REDACTION": "off",
                "FREEFALL_PII_REDACTION_MODEL": "rfdetr:v11",
                "FREEFALL_PII_REDACTION_THRESHOLD": "0.70",
                "FREEFALL_PII_REDACTION_PADDING": "8",
            },
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env_existing["FREEFALL_PII_REDACTION"], "off")
        self.assertEqual(env_existing["FREEFALL_PII_REDACTION_MODEL"], "rfdetr:v11")
        self.assertEqual(env_existing["FREEFALL_PII_REDACTION_THRESHOLD"], "0.70")
        self.assertEqual(env_existing["FREEFALL_PII_REDACTION_PADDING"], "8")

    def test_pii_redaction_aliases_and_padding_upper_bound_match_brain(self) -> None:
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        for truthy in ('"true"', '"yes"', '"1"', "true"):
            self.cfg_path.write_text(f"pii_redaction = {truthy}\n", encoding="utf-8")
            cfg = config_store.read_config(self.cfg_path)
            self.assertEqual(cfg["pii_redaction"], "on", f"failed for {truthy}")
            env = config_store.build_child_env(
                {"PATH": "/usr/bin"},
                config_path=self.cfg_path,
                secrets_path=self.sec_path,
            )
            self.assertEqual(env["FREEFALL_PII_REDACTION"], "on", f"failed env for {truthy}")

        self.assertEqual(config_store.normalize_pii_redaction(False), "off")
        self.assertEqual(config_store.normalize_pii_redaction("0"), "off")
        self.assertEqual(config_store.clamp_pii_padding(500), 256)
        self.cfg_path.write_text("pii_redaction_padding = 500\n", encoding="utf-8")
        env_pad = config_store.build_child_env(
            {"PATH": "/usr/bin"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env_pad["FREEFALL_PII_REDACTION_PADDING"], "256")

    def test_pii_model_installed_catalog_and_custom_path(self) -> None:
        self.assertFalse(config_store.pii_model_installed("rfdetr:v11", models_dir=self.models_dir))
        target_dir = self.models_dir / "pii-image-redactor"
        target_dir.mkdir(parents=True)
        model_file = target_dir / "rfdetr_v38.onnx"
        model_file.write_bytes(b"x" * 100)
        self.assertFalse(config_store.pii_model_installed("rfdetr:v38", models_dir=self.models_dir))
        os.truncate(model_file, 59870201)
        self.assertTrue(config_store.pii_model_installed("rfdetr:v38", models_dir=self.models_dir))

        # Custom local .onnx path
        custom = self.base / "custom.onnx"
        self.assertFalse(config_store.pii_model_installed(str(custom), models_dir=self.models_dir))
        custom.write_bytes(b"")
        self.assertFalse(config_store.pii_model_installed(str(custom), models_dir=self.models_dir))
        custom.write_bytes(b"onnx-data")
        self.assertTrue(config_store.pii_model_installed(str(custom), models_dir=self.models_dir))

    def test_parse_pii_model_status(self) -> None:
        needs_rt, models = config_store.parse_pii_model_status(
            "needs-runtime\nrfdetr:v11 missing\nrfdetr:v38 ready\n"
        )
        self.assertTrue(needs_rt)
        self.assertEqual(models, {"rfdetr:v11": "missing", "rfdetr:v38": "ready"})

        needs_rt2, models2 = config_store.parse_pii_model_status(
            "rfdetr:v11 ready\n\n# ignored\nnoise\nrfdetr:v38 missing\n"
        )
        self.assertFalse(needs_rt2)
        self.assertEqual(models2, {"rfdetr:v11": "ready", "rfdetr:v38": "missing"})


try:
    from PySide6.QtWidgets import QApplication

    import freefall_gui

    _HAS_PYSIDE6 = True
except ImportError:
    _HAS_PYSIDE6 = False


@unittest.skipUnless(_HAS_PYSIDE6, "PySide6 not installed")
class PiiGuiWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("FREEFALL_DISABLE_GLOBAL_HOTKEY", "1")
        cls._app = QApplication.instance() or QApplication([])

    def test_settings_dialog_has_pii_controls_and_saves_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg = {
                "provider": config_store.DEFAULT_PROVIDER,
                "decider": config_store.DEFAULT_DECIDER,
                "max_width": 1920,
                "stt": config_store.DEFAULT_STT,
                "stt_language": "",
                "pii_redaction": "off",
                "pii_redaction_model": "rfdetr:v11",
                "pii_redaction_threshold": 0.30,
                "pii_redaction_padding": 4,
            }
            dlg = freefall_gui.SettingsDialog(cfg)
            self.addCleanup(dlg.close)

            self.assertFalse(dlg.pii_checkbox.isChecked())
            self.assertEqual(dlg._selected_pii_model(), "rfdetr:v11")
            self.assertAlmostEqual(dlg.pii_threshold_spin.value(), 0.30)
            self.assertIn("CC BY-NC 4.0", dlg.pii_license_label.text())
            self.assertNotIn("@", dlg.pii_license_label.text())

            dlg.pii_checkbox.setChecked(True)
            v38_idx = dlg.pii_model_box.findData("rfdetr:v38")
            self.assertGreaterEqual(v38_idx, 0)
            dlg.pii_model_box.setCurrentIndex(v38_idx)
            dlg.pii_threshold_spin.setValue(0.45)

            with mock.patch.object(config_store, "default_config_path", return_value=cfg_path):
                dlg._on_save()

            saved = dlg.saved_config()
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved["pii_redaction"], "on")
            self.assertEqual(saved["pii_redaction_model"], "rfdetr:v38")
            self.assertAlmostEqual(saved["pii_redaction_threshold"], 0.45)
            self.assertEqual(saved["pii_redaction_padding"], 4)

            reloaded = config_store.read_config(cfg_path)
            self.assertEqual(reloaded["pii_redaction"], "on")
            self.assertEqual(reloaded["pii_redaction_model"], "rfdetr:v38")
            self.assertAlmostEqual(reloaded["pii_redaction_threshold"], 0.45)
            self.assertEqual(reloaded["pii_redaction_padding"], 4)

    def test_settings_dialog_parses_pii_model_process_output(self) -> None:
        dlg = freefall_gui.SettingsDialog({"pii_redaction": "off", "pii_redaction_model": "rfdetr:v11"})
        self.addCleanup(dlg.close)

        dlg._handle_pii_output_line("progress 0.42")
        self.assertIn("42%", dlg.pii_status_label.text())
        dlg._handle_pii_output_line("needs-runtime")
        self.assertIn("runtime", dlg.pii_status_label.text().lower())
        dlg._handle_pii_output_line("error checksum mismatch")
        self.assertIn("checksum mismatch", dlg.pii_status_label.text())
        dlg._handle_pii_output_line("ready")
        self.assertIn("Installed", dlg.pii_status_label.text())
        dlg._handle_pii_output_line("missing")
        self.assertIn("Not downloaded", dlg.pii_status_label.text())

    def test_buddy_window_shows_pii_badge_when_enabled(self) -> None:
        with mock.patch.object(
            config_store,
            "read_config",
            return_value={
                "provider": "fake:demo",
                "decider": "local",
                "max_width": 1280,
                "stt": "off",
                "stt_language": "",
                "pii_redaction": "on",
                "pii_redaction_model": "rfdetr:v11",
                "pii_redaction_threshold": 0.30,
                "pii_redaction_padding": 0,
            },
        ):
            win = freefall_gui.FreefallWindow(start_expanded=True)
            self.addCleanup(win.close)
            self.assertFalse(win.pii_pill_badge.isHidden())
            self.assertIn("PII Shield ON", win.pii_pill_badge.toolTip())
            self.assertFalse(win.pii_popover_badge.isHidden())

            win._cfg["pii_redaction"] = "off"
            win._refresh_status_display()
            self.assertTrue(win.pii_pill_badge.isHidden())
            self.assertTrue(win.pii_popover_badge.isHidden())

    def test_gemini_secret_status_alias_and_provider_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets_path = Path(tmp) / "secrets.env"
            st = config_store.secret_status(
                "GEMINI_API_KEY",
                secrets_path=secrets_path,
                environ={"GOOGLE_API_KEY": "AIzaSyAliasEnvKey1234567890abcd"},
            )
            self.assertTrue(st.is_set)
            self.assertEqual(st.source, "env")
            self.assertEqual(st.masked, "…abcd")

            config_store.write_secrets({"GEMINI_API_KEY": "AIzaSyFileKey1234567890file"}, secrets_path)
            st_file = config_store.secret_status(
                "GEMINI_API_KEY",
                secrets_path=secrets_path,
                environ={"GOOGLE_API_KEY": "AIzaSyAliasEnvKey1234567890abcd"},
            )
            self.assertEqual(st_file.source, "file")
            self.assertEqual(st_file.masked, "…file")

            st_env = config_store.secret_status(
                "GEMINI_API_KEY",
                secrets_path=secrets_path,
                environ={
                    "GEMINI_API_KEY": "AIzaSyDirectEnv1234567890direct",
                    "GOOGLE_API_KEY": "AIzaSyAliasEnvKey1234567890abcd",
                },
            )
            self.assertEqual(st_env.source, "env")
            self.assertEqual(st_env.masked, "…rect")

            ok, key_name = config_store.has_key_for_provider(
                "gemini:gemini-3.5-flash-lite",
                secrets_path=secrets_path,
                environ={"GOOGLE_API_KEY": "AIzaSyAliasEnvKey1234567890abcd"},
            )
            self.assertTrue(ok)
            self.assertEqual(key_name, "GEMINI_API_KEY")

    def test_settings_dialog_collapsible_sections_and_gemini_key_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            secrets_path = Path(tmp) / "secrets.env"
            config_store.write_secrets({"OPENROUTER_API_KEY": "sk-or-keep-1234"}, secrets_path)
            cfg = {
                "provider": config_store.DEFAULT_PROVIDER,
                "decider": config_store.DEFAULT_DECIDER,
                "max_width": 1920,
                "stt": "gemini:gemini-3.5-flash-lite",
                "stt_language": "es",
            }
            with (
                mock.patch.object(config_store, "default_config_path", return_value=cfg_path),
                mock.patch.object(config_store, "default_secrets_path", return_value=secrets_path),
            ):
                dlg = freefall_gui.SettingsDialog(cfg, focus_key=True, focus_key_env="GEMINI_API_KEY")
                self.addCleanup(dlg.close)

                self.assertFalse(dlg.models_section.is_expanded())
                self.assertFalse(dlg.voice_section.is_expanded())
                self.assertTrue(dlg.keys_section.is_expanded())
                self.assertFalse(dlg.privacy_section.is_expanded())
                self.assertLess(dlg.height(), 560)

                dlg.models_section.toggle()
                self.assertTrue(dlg.models_section.is_expanded())
                dlg.provider_box.setCurrentText("gemini:gemini-3.8-flash")
                self.assertIn("gemini-3.8-flash", dlg.models_section.summary_label.text())

                dlg.gemini_key_input.setText("AIzaSySavedGeminiKey1234567890xy")
                from PySide6.QtWidgets import QApplication
                with mock.patch(
                    "voice_stt.verify_gemini_api_key",
                    return_value=(True, "Valid Google API key (42 models; gemini-3.5-flash-lite ready)"),
                ) as verify_mock:
                    dlg._on_verify_gemini_key()
                    for _ in range(50):
                        if dlg.verify_gemini_btn.isEnabled():
                            break
                        QApplication.processEvents()
                        time.sleep(0.01)
                    verify_mock.assert_called_once()
                    self.assertIn("Valid Google API key", dlg.gemini_verify_label.text())
                    self.assertFalse(dlg.gemini_verify_label.isHidden())

                dlg._on_save()
                saved_secrets = config_store.read_secrets(secrets_path)
                self.assertEqual(saved_secrets.get("OPENROUTER_API_KEY"), "sk-or-keep-1234")
                self.assertEqual(saved_secrets.get("GEMINI_API_KEY"), "AIzaSySavedGeminiKey1234567890xy")

                # Verify blank input checks saved key & follows env > file > alias precedence
                dlg2 = freefall_gui.SettingsDialog(cfg)
                self.addCleanup(dlg2.close)
                self.assertTrue(dlg2.remove_gemini_key_cb.isEnabled())
                with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": "AIzaSyAliasShouldLose1234567890"}):
                    self.assertEqual(dlg2._candidate_gemini_key(), "AIzaSySavedGeminiKey1234567890xy")
                with mock.patch.dict(
                    os.environ,
                    {
                        "GEMINI_API_KEY": "AIzaSyEnvShouldWin1234567890zz",
                        "GOOGLE_API_KEY": "AIzaSyAliasShouldLose1234567890",
                    },
                ):
                    self.assertEqual(dlg2._candidate_gemini_key(), "AIzaSyEnvShouldWin1234567890zz")
                dlg2.remove_gemini_key_cb.setChecked(True)
                dlg2._on_save()
                after_remove = config_store.read_secrets(secrets_path)
                self.assertEqual(after_remove.get("OPENROUTER_API_KEY"), "sk-or-keep-1234")
                self.assertNotIn("GEMINI_API_KEY", after_remove)


class ConfirmToggleConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg_dir = self.base / "freefall"
        self.cfg_path = self.cfg_dir / "config.toml"
        self.sec_path = self.cfg_dir / "secrets.env"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_config_confirmation_defaults_and_fail_closed_non_bool(self) -> None:
        cfg_missing = config_store.read_config(self.cfg_path)
        self.assertIs(cfg_missing["confirmations"], True)
        self.assertIs(cfg_missing["confirm_close"], True)

        self.cfg_dir.mkdir(parents=True, mode=0o700)
        for bad_val in ('"false"', '"no"', "0", "1", '"off"'):
            self.cfg_path.write_text(
                f"confirmations = {bad_val}\nconfirm_close = {bad_val}\n",
                encoding="utf-8",
            )
            cfg = config_store.read_config(self.cfg_path)
            self.assertIs(cfg["confirmations"], True, f"confirmations did not fail closed for {bad_val}")
            self.assertIs(cfg["confirm_close"], True, f"confirm_close did not fail closed for {bad_val}")

    def test_write_and_read_config_confirmations_round_trip_preserves_comments(self) -> None:
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        self.cfg_path.write_text(
            "# Safety header\n"
            'provider = "fake:demo" # inline comment\n'
            "custom_flag = true\n"
            "\n"
            "[extra]\n"
            'note = "keep"\n',
            encoding="utf-8",
        )
        config_store.write_config(
            "fake:demo",
            "local",
            1280,
            self.cfg_path,
            confirmations=False,
            confirm_close=False,
        )
        raw = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn("# Safety header", raw)
        self.assertIn("# inline comment", raw)
        self.assertIn("custom_flag = true", raw)
        self.assertIn("[extra]", raw)
        self.assertLess(raw.index("confirmations = false"), raw.index("[extra]"))
        self.assertLess(raw.index("confirm_close = false"), raw.index("[extra]"))

        cfg = config_store.read_config(self.cfg_path)
        self.assertIs(cfg["confirmations"], False)
        self.assertIs(cfg["confirm_close"], False)

        # Updating unrelated keys preserves confirmation booleans.
        config_store.write_config("fake:demo", "local", 1600, self.cfg_path)
        cfg2 = config_store.read_config(self.cfg_path)
        self.assertIs(cfg2["confirmations"], False)
        self.assertIs(cfg2["confirm_close"], False)

        # Setting back to True round-trips cleanly.
        config_store.write_config(
            "fake:demo",
            "local",
            1600,
            self.cfg_path,
            confirmations=True,
            confirm_close=True,
        )
        cfg3 = config_store.read_config(self.cfg_path)
        self.assertIs(cfg3["confirmations"], True)
        self.assertIs(cfg3["confirm_close"], True)

    def test_build_child_env_propagates_confirmations_and_fail_closed_fallback(self) -> None:
        config_store.write_config(
            "fake:demo",
            "local",
            1280,
            self.cfg_path,
            confirmations=False,
            confirm_close=False,
        )
        env = config_store.build_child_env(
            {"PATH": "/usr/bin"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env["FREEFALL_CONFIRMATIONS"], "false")
        self.assertEqual(env["FREEFALL_CONFIRM_CLOSE"], "false")

        # Explicit overrides win over config and existing env vars.
        env_override = config_store.build_child_env(
            {
                "PATH": "/usr/bin",
                "FREEFALL_CONFIRMATIONS": "false",
                "FREEFALL_CONFIRM_CLOSE": "false",
            },
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
            confirmations=True,
            confirm_close=True,
        )
        self.assertEqual(env_override["FREEFALL_CONFIRMATIONS"], "true")
        self.assertEqual(env_override["FREEFALL_CONFIRM_CLOSE"], "true")

        # Existing non-empty env vars win when no override args are supplied.
        env_existing = config_store.build_child_env(
            {
                "PATH": "/usr/bin",
                "FREEFALL_CONFIRMATIONS": "true",
                "FREEFALL_CONFIRM_CLOSE": "true",
            },
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env_existing["FREEFALL_CONFIRMATIONS"], "true")
        self.assertEqual(env_existing["FREEFALL_CONFIRM_CLOSE"], "true")

        # Unreadable/corrupt config fails closed to "true".
        self.cfg_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.cfg_path.write_text("not = [valid toml", encoding="utf-8")
        env_fallback = config_store.build_child_env(
            {"PATH": "/usr/bin"},
            config_path=self.cfg_path,
            secrets_path=self.sec_path,
        )
        self.assertEqual(env_fallback["FREEFALL_CONFIRMATIONS"], "true")
        self.assertEqual(env_fallback["FREEFALL_CONFIRM_CLOSE"], "true")


@unittest.skipUnless(_HAS_PYSIDE6, "PySide6 not installed")
class ConfirmToggleGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("FREEFALL_DISABLE_GLOBAL_HOTKEY", "1")
        cls._app = QApplication.instance() or QApplication([])

    def _make_window(self, cfg_home: Path) -> freefall_gui.FreefallWindow:
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}):
            return freefall_gui.FreefallWindow(start_expanded=True, warmup_tts=False)

    def test_settings_dialog_confirm_toggle_defaults_summary_height_and_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            secrets_path = Path(tmp) / "secrets.env"
            with (
                mock.patch.object(config_store, "default_config_path", return_value=cfg_path),
                mock.patch.object(config_store, "default_secrets_path", return_value=secrets_path),
            ):
                # Default config -> checked, inside models_section, Ask On summary, collapsed height < 560.
                dlg = freefall_gui.SettingsDialog({})
                self.addCleanup(dlg.close)
                self.assertTrue(dlg.models_section.isAncestorOf(dlg.confirm_actions_cb))
                self.assertTrue(dlg.confirm_actions_cb.isChecked())
                self.assertIn("Ask On", dlg.models_section.summary_label.text())
                self.assertLess(dlg.height(), 560)

                # Uncheck -> summary updates to Ask Off and saves both False.
                dlg.confirm_actions_cb.setChecked(False)
                self.assertIn("Ask Off", dlg.models_section.summary_label.text())
                dlg._on_save()
                saved = dlg.saved_config()
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertIs(saved["confirmations"], False)
                self.assertIs(saved["confirm_close"], False)
                reloaded = config_store.read_config(cfg_path)
                self.assertIs(reloaded["confirmations"], False)
                self.assertIs(reloaded["confirm_close"], False)

                # Reopen with False -> unchecked, then re-enable -> saves both True.
                dlg2 = freefall_gui.SettingsDialog(reloaded)
                self.addCleanup(dlg2.close)
                self.assertFalse(dlg2.confirm_actions_cb.isChecked())
                self.assertIn("Ask Off", dlg2.models_section.summary_label.text())
                dlg2.confirm_actions_cb.setChecked(True)
                self.assertIn("Ask On", dlg2.models_section.summary_label.text())
                dlg2._on_save()
                reloaded2 = config_store.read_config(cfg_path)
                self.assertIs(reloaded2["confirmations"], True)
                self.assertIs(reloaded2["confirm_close"], True)

                # Non-bool values fail closed to checked.
                dlg3 = freefall_gui.SettingsDialog({"confirmations": "false", "confirm_close": 0})
                self.addCleanup(dlg3.close)
                self.assertTrue(dlg3.confirm_actions_cb.isChecked())

    def test_window_load_fallback_and_child_env_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp)
            with mock.patch.object(config_store, "read_config", side_effect=OSError("boom")):
                win = self._make_window(cfg_home)
                self.addCleanup(win.close)
                self.assertIs(win._cfg["confirmations"], True)
                self.assertIs(win._cfg["confirm_close"], True)
                self.assertIs(win._active_confirmations(), True)
                self.assertIs(win._active_confirm_close(), True)

            config_store.write_config(
                "fake:demo",
                "local",
                1280,
                cfg_home / "freefall" / "config.toml",
                confirmations=False,
                confirm_close=False,
                stt="off",
            )
            win2 = self._make_window(cfg_home)
            self.addCleanup(win2.close)
            self.assertIs(win2._active_confirmations(), False)
            self.assertIs(win2._active_confirm_close(), False)

            captured: list[tuple[str, list[str], dict[str, str]]] = []
            win2._start_process = lambda prog, args, env: captured.append((prog, list(args), dict(env)))  # type: ignore[method-assign]
            win2.prompt_input.setText("close stremio")
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                mock.patch.object(
                    freefall_gui,
                    "_find_freefall_backend",
                    return_value=("/opt/Freefall.AppImage", [], True),
                ),
            ):
                win2.submit_prompt()
                win2.run_doctor()
                with (
                    mock.patch.object(
                        freefall_gui.live_voice,
                        "find_live_capture_cmd",
                        return_value=["pw-record"],
                    ),
                    mock.patch.object(win2._live_mic, "start", return_value=False),
                ):
                    win2.start_live_mode()
                    win2._live_active = False

            self.assertEqual(len(captured), 3)
            for _prog, args, env in captured:
                self.assertEqual(env["FREEFALL_CONFIRMATIONS"], "false")
                self.assertEqual(env["FREEFALL_CONFIRM_CLOSE"], "false")
                joined_args = " ".join(args)
                self.assertNotIn("FREEFALL_CONFIRM", joined_args)
                self.assertNotIn("confirm_close", joined_args)

    def test_open_settings_resets_owned_brain_or_warns_on_external_or_active(self) -> None:
        from PySide6.QtWidgets import QApplication

        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp)
            win = self._make_window(cfg_home)
            self.addCleanup(win.close)

            def _wait_reset_done() -> None:
                for _ in range(100):
                    QApplication.processEvents()
                    if not win._resetting_brain:
                        return
                    time.sleep(0.01)
                self.fail("Timed out waiting for background brain reset to finish")

            def _make_fake_dialog(new_confirm: bool):
                class _FakeDialog:
                    def __init__(self, *_a, **_kw) -> None:
                        pass

                    def exec(self) -> int:
                        return freefall_gui.QDialog.DialogCode.Accepted

                    def saved_config(self) -> dict[str, object]:
                        return {
                            "provider": "fake:demo",
                            "decider": "local",
                            "confirmations": new_confirm,
                            "confirm_close": new_confirm,
                            "max_width": 1280,
                            "stt": "off",
                            "stt_language": "",
                            "tts": "off",
                            "tts_enabled": False,
                            "tts_rate": 1.1,
                        }

                return _FakeDialog

            # 1) Active session keeps previous mode and warns instead of resetting brain.
            win._running = True
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(False)),
                mock.patch.object(freefall_gui, "_is_tcp_port_open", return_value=True) as port_mock,
                mock.patch.object(freefall_gui, "_reset_stale_brain") as reset_mock,
                mock.patch.object(win, "_show_answer") as show_mock,
            ):
                win.open_settings()
                port_mock.assert_not_called()
                reset_mock.assert_not_called()
                show_mock.assert_called_once()
                self.assertIn("active session", show_mock.call_args.args[0].lower())
            win._running = False

            # 2) Unchanged confirmation setting does not probe port or reset brain.
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(False)),
                mock.patch.object(freefall_gui, "_is_tcp_port_open", return_value=True) as port_mock,
                mock.patch.object(freefall_gui, "_reset_stale_brain") as reset_mock,
                mock.patch.object(win, "_show_answer") as show_mock,
            ):
                win.open_settings()
                port_mock.assert_not_called()
                reset_mock.assert_not_called()
                show_mock.assert_not_called()

            # 3) Idle + port 8765 open + owned AppImage brain cleared -> resets cleanly, no warning.
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(True)),
                mock.patch.object(freefall_gui, "_is_tcp_port_open", return_value=True),
                mock.patch.object(
                    freefall_gui,
                    "_find_freefall_backend",
                    return_value=("/opt/Freefall.AppImage", [], True),
                ),
                mock.patch.object(freefall_gui, "_reset_stale_brain", return_value=(True, "ok")) as reset_mock,
                mock.patch.object(win, "_show_answer") as show_mock,
            ):
                win.open_settings()
                _wait_reset_done()
                reset_mock.assert_called_once_with(("/opt/Freefall.AppImage", [], True))
                show_mock.assert_not_called()

            # 4) Idle + port 8765 remains busy (external brain) -> warns user to restart brain.
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(False)),
                mock.patch.object(freefall_gui, "_is_tcp_port_open", return_value=True),
                mock.patch.object(
                    freefall_gui,
                    "_find_freefall_backend",
                    return_value=("/opt/Freefall.AppImage", [], True),
                ),
                mock.patch.object(freefall_gui, "_reset_stale_brain", return_value=(False, "busy")) as reset_mock,
                mock.patch.object(win, "_show_answer") as show_mock,
            ):
                win.open_settings()
                _wait_reset_done()
                reset_mock.assert_called_once()
                show_mock.assert_called_once()
                msg = show_mock.call_args.args[0].lower()
                self.assertIn("127.0.0.1:8765", msg)
                self.assertIn("restart the external brain", msg)

            # 5) Idle + port 8765 open + non-AppImage backend cleared (ok=True) -> no false warning.
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(True)),
                mock.patch.object(freefall_gui, "_is_tcp_port_open", return_value=True),
                mock.patch.object(
                    freefall_gui,
                    "_find_freefall_backend",
                    return_value=("/usr/bin/freefall-linux", [], False),
                ),
                mock.patch.object(freefall_gui, "_reset_stale_brain", return_value=(True, "ok")) as reset_mock,
                mock.patch.object(win, "_show_answer") as show_mock,
            ):
                win.open_settings()
                _wait_reset_done()
                reset_mock.assert_called_once_with(("/usr/bin/freefall-linux", [], False))
                show_mock.assert_not_called()

    def test_open_settings_reset_runs_off_ui_thread_and_guards_runs(self) -> None:
        from PySide6.QtWidgets import QApplication

        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp)
            win = self._make_window(cfg_home)
            self.addCleanup(win.close)

            def _make_fake_dialog(new_confirm: bool):
                class _FakeDialog:
                    def __init__(self, *_a, **_kw) -> None:
                        pass

                    def exec(self) -> int:
                        return freefall_gui.QDialog.DialogCode.Accepted

                    def saved_config(self) -> dict[str, object]:
                        return {
                            "provider": "fake:demo",
                            "decider": "local",
                            "confirmations": new_confirm,
                            "confirm_close": new_confirm,
                            "max_width": 1280,
                            "stt": "off",
                            "stt_language": "",
                            "tts": "off",
                            "tts_enabled": False,
                            "tts_rate": 1.1,
                        }

                return _FakeDialog

            started = threading.Event()
            release = threading.Event()
            worker_threads: list[threading.Thread] = []
            done_threads: list[threading.Thread] = []
            orig_done = win._on_stale_brain_reset_done

            def _slow_reset(_backend) -> tuple[bool, str]:
                worker_threads.append(threading.current_thread())
                started.set()
                release.wait(timeout=3.0)
                return True, "ok"

            def _wrapped_done(ok: bool, msg: str) -> None:
                done_threads.append(threading.current_thread())
                orig_done(ok, msg)

            win._stale_brain_done_sig.disconnect(win._on_stale_brain_reset_done)
            win._stale_brain_done_sig.connect(_wrapped_done)

            started_processes: list[tuple[str, list[str]]] = []
            win._start_process = lambda prog, args, _env: started_processes.append((prog, list(args)))  # type: ignore[method-assign]

            try:
                with (
                    mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_home)}),
                    mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(False)),
                    mock.patch.object(freefall_gui, "_is_tcp_port_open", return_value=True),
                    mock.patch.object(
                        freefall_gui,
                        "_find_freefall_backend",
                        return_value=("/opt/Freefall.AppImage", [], True),
                    ),
                    mock.patch.object(freefall_gui, "_reset_stale_brain", side_effect=_slow_reset) as reset_mock,
                ):
                    t0 = time.monotonic()
                    win.open_settings()
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 0.5)
                    self.assertTrue(win._resetting_brain)
                    self.assertTrue(started.wait(timeout=1.5))

                    # Guard re-entry into brain reset via open_settings() while reset is active.
                    with mock.patch.object(freefall_gui, "SettingsDialog", _make_fake_dialog(True)):
                        win.open_settings()
                    self.assertEqual(reset_mock.call_count, 1)
                    self.assertIn("in progress", win.answer_title.text().lower())

                    # Guard submit_prompt() and start_live_mode() while _resetting_brain is True.
                    win.prompt_input.setText("open terminal")
                    win.submit_prompt()
                    self.assertEqual(started_processes, [])
                    self.assertIn("resetting brain", win.answer_title.text().lower())

                    win.start_live_mode()
                    self.assertFalse(win._live_active)
                    self.assertEqual(started_processes, [])
                    self.assertIn("resetting brain", win.answer_title.text().lower())

                    release.set()
                    for _ in range(100):
                        QApplication.processEvents()
                        if not win._resetting_brain and done_threads:
                            break
                        time.sleep(0.01)

                self.assertFalse(win._resetting_brain)
                self.assertEqual(len(worker_threads), 1)
                self.assertIsNot(worker_threads[0], threading.main_thread())
                self.assertEqual(done_threads, [threading.main_thread()])
            finally:
                release.set()


if __name__ == "__main__":
    unittest.main()
