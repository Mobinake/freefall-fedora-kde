"""Pure-stdlib unit tests for Freefall Linux GUI helpers (no display required)."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import tomllib
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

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
            win = freefall_gui.FreefallWindow(fake_default=True, start_expanded=True)
            self.addCleanup(win.close)
            self.assertFalse(win.pii_pill_badge.isHidden())
            self.assertIn("PII Shield ON", win.pii_pill_badge.toolTip())
            self.assertFalse(win.pii_popover_badge.isHidden())

            win._cfg["pii_redaction"] = "off"
            win._refresh_status_display()
            self.assertTrue(win.pii_pill_badge.isHidden())
            self.assertTrue(win.pii_popover_badge.isHidden())


if __name__ == "__main__":
    unittest.main()
