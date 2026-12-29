"""Tests for the Phase 0 generalist eval harness and fixtures."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
EVALS_DIR = ROOT / "evals"
SCENARIOS_PATH = EVALS_DIR / "scenarios.json"
HARNESS_PATH = EVALS_DIR / "run_baseline.py"
SYNTHETIC_APP_PATH = EVALS_DIR / "synthetic_app.py"
FORM_FIXTURE_PATH = EVALS_DIR / "fixtures" / "form.html"
BASELINE_DOC_PATH = ROOT / "docs" / "EVAL_BASELINE.md"

MACHINE_PATH_RE = re.compile(
    r"/Users/(?!Shared\b)[A-Za-z0-9._-]+|/home/[a-z][a-z0-9._-]+|[A-Z]:\\{1,2}Users\\{1,2}(?!runneradmin\b)\w+"
)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z][\w.-]*")
EMAIL_OK_RE = re.compile(r"@(example\.(com|org|net)|users\.noreply\.github\.com)$")


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _run_harness(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(HARNESS_PATH), *args],
        cwd=ROOT,
        env=merged_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_scenarios_schema_and_coverage() -> None:
    data = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))
    scenarios = data["scenarios"]
    assert len(scenarios) == 12

    required_fields = {
        "id",
        "title",
        "category",
        "language",
        "target_app",
        "setup",
        "prompt",
        "success_criteria",
        "max_turns",
        "destructive",
        "fixture",
    }

    ids = [s["id"] for s in scenarios]
    assert len(set(ids)) == 12

    for scenario in scenarios:
        assert required_fields.issubset(scenario.keys())
        assert scenario["destructive"] is False
        assert isinstance(scenario["max_turns"], int) and scenario["max_turns"] > 0
        if scenario["fixture"] is not None:
            assert (ROOT / scenario["fixture"]).is_file()

    expected_ids = {
        "play-video-browser",
        "pause-video-browser",
        "small-button-synthetic",
        "small-button-dolphin-kate",
        "web-form-and-checkbox",
        "checkbox-no-double-toggle",
        "switch-windows-copy-text",
        "file-dialog-cancel",
        "kde-settings-nondestructive",
        "launch-app-desktop-discovery",
        "scroll-locate-offscreen",
        "spanish-voseo-parity-synthetic",
    }
    assert set(ids) == expected_ids

    fixtures = {s["fixture"] for s in scenarios if s["fixture"] is not None}
    assert "evals/synthetic_app.py" in fixtures
    assert "evals/fixtures/form.html" in fixtures
    assert any(s["language"].startswith("es") for s in scenarios)


def test_list_outputs_all_scenario_ids() -> None:
    res = _run_harness("--list")
    assert res.returncode == 0, res.stderr
    scenarios = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))["scenarios"]
    for scenario in scenarios:
        assert scenario["id"] in res.stdout


def test_collect_math_and_missing_optional_fields(tmp_path: Path) -> None:
    runs_dir = tmp_path / "last_runs"
    runs_dir.mkdir()

    # Session 1: complete metadata, 2 turns, reasoning tokens, one stale drop.
    s1 = runs_dir / "sess-01"
    s1.mkdir()
    (s1 / "turn_01_meta.json").write_text(
        json.dumps(
            {
                "session_id": "sess-01",
                "task": "click tiny",
                "turn": 1,
                "latency_ms": 200.0,
                "tokens": {"input": 100, "output": 20, "reasoning": 10, "total": 130},
                "drop_reasons": [{"raw": "click(1,1)", "reason": "stale"}],
            }
        ),
        encoding="utf-8",
    )
    (s1 / "turn_02_meta.json").write_text(
        json.dumps(
            {
                "session_id": "sess-01",
                "task": "click tiny",
                "turn": 2,
                "latency_ms": 400.0,
                "tokens": {"input": 150, "output": 30, "reasoning": 0, "total": 180},
                "drop_reasons": [],
            }
        ),
        encoding="utf-8",
    )
    (s1 / "session_meta.json").write_text(
        json.dumps(
            {
                "session_id": "sess-01",
                "task": "click tiny",
                "scenario_id": "small-button-synthetic",
                "model": "test/model",
                "status": "done",
                "success": True,
                "turns": 2,
                "total_latency_ms": 600.0,
                "tokens": {"input": 250, "output": 50, "reasoning": 10, "total": 310},
            }
        ),
        encoding="utf-8",
    )

    # Session 2: missing session_meta.json optional fields (no success/turns/total_latency_ms/tokens)
    # and missing reasoning/total inside turn tokens.
    s2 = runs_dir / "sess-02"
    s2.mkdir()
    (s2 / "turn_01_meta.json").write_text(
        json.dumps(
            {
                "session_id": "sess-02",
                "turn": 1,
                "latency_ms": 300.0,
                "tokens": {"input": 80, "output": 20},
                "drop_reasons": [
                    {"raw": "click(2,2)", "reason": "repeat"},
                    {"raw": "click(2,2)", "reason": "stale"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (s2 / "session_meta.json").write_text(
        json.dumps(
            {
                "session_id": "sess-02",
                "scenario_id": None,
                "status": "failed",
            }
        ),
        encoding="utf-8",
    )

    # Session 3: no session_meta.json at all (crash recovery path).
    s3 = runs_dir / "sess-03"
    s3.mkdir()
    (s3 / "turn_01_meta.json").write_text(
        json.dumps(
            {
                "session_id": "sess-03",
                "turn": 1,
                "latency_ms": 500.0,
                "tokens": {"input": 50, "output": 10, "reasoning": 5, "total": 65},
                "drop_reasons": [{"raw": "type(x)", "reason": "rejected"}],
            }
        ),
        encoding="utf-8",
    )

    harness = _load_module("eval_run_baseline_test", HARNESS_PATH)
    scenarios = harness.load_scenarios(SCENARIOS_PATH)
    report = harness.collect_runs(runs_dir, scenarios=scenarios, source_label="COLLECTED")

    assert report.total_sessions == 3
    assert report.successful_sessions == 1
    assert report.success_rate_pct == pytest.approx(100.0 / 3.0)
    assert report.total_turns == 4
    assert report.avg_turns == pytest.approx(4.0 / 3.0)
    assert report.total_latency_ms == pytest.approx(1400.0)
    assert report.mean_turn_latency_ms == pytest.approx(350.0)
    assert report.total_tokens == {"input": 380, "output": 80, "reasoning": 15, "total": 475}
    assert dict(report.drop_reasons) == {"stale": 2, "repeat": 1, "rejected": 1}

    out_md = tmp_path / "report.md"
    res = _run_harness("--mode", "collect", "--runs-dir", str(runs_dir), "--output", str(out_md))
    assert res.returncode == 0, res.stderr
    text = out_md.read_text(encoding="utf-8")
    assert "33.3% (1/3)" in text
    assert "1.33" in text
    assert "350.0 ms" in text
    assert "1400.0 ms" in text
    assert "380 / 80 / 15 / 475" in text
    assert "`stale` | 2" in text
    assert "`small-button-synthetic`" in text
    assert "`(unmapped)`" in text


def test_synthetic_mode_isolated_from_home(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_xdg = tmp_path / "xdg"
    fake_home.mkdir()
    fake_xdg.mkdir()
    out_md = tmp_path / "synthetic_report.md"

    res = _run_harness(
        "--mode",
        "synthetic",
        "--output",
        str(out_md),
        env={"HOME": str(fake_home), "XDG_DATA_HOME": str(fake_xdg)},
    )
    assert res.returncode == 0, res.stderr
    text = out_md.read_text(encoding="utf-8")
    assert "SYNTHETIC" in text
    assert "% éxito" in text
    assert "Turnos promedio" in text
    assert "Latencia media por turno" in text
    assert "Latencia total" in text
    assert "Tokens totales" in text
    assert "## Drop Reasons" in text
    assert "## Per-Scenario Breakdown" in text
    assert not (fake_home / ".local" / "share" / "freefall" / "last_runs").exists()
    assert not (fake_xdg / "freefall" / "last_runs").exists()


def test_live_mode_refuses_without_confirm_live() -> None:
    res = _run_harness("--mode", "live")
    assert res.returncode != 0
    combined = (res.stdout + res.stderr).lower()
    assert "confirm-live" in combined


def test_collect_missing_runs_dir_fails(tmp_path: Path) -> None:
    res = _run_harness("--mode", "collect", "--runs-dir", str(tmp_path / "does-not-exist"))
    assert res.returncode != 0


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text_inputs: list[str] = []
        self.checkboxes: list[str] = []
        self.buttons: list[str] = []
        self.external_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        for key in ("src", "href", "action"):
            val = attr_map.get(key) or ""
            if val.startswith(("http://", "https://")):
                self.external_urls.append(val)
        if tag == "input":
            input_type = (attr_map.get("type") or "text").lower()
            if input_type == "checkbox":
                self.checkboxes.append(attr_map.get("id") or "")
            elif input_type in {"text", "email"}:
                self.text_inputs.append(attr_map.get("id") or "")
        elif tag == "textarea":
            self.text_inputs.append(attr_map.get("id") or "")
        elif tag == "button":
            self.buttons.append(attr_map.get("id") or "")


def test_form_fixture_offline_and_complete() -> None:
    html = FORM_FIXTURE_PATH.read_text(encoding="utf-8")
    parser = _FormParser()
    parser.feed(html)

    assert len(parser.text_inputs) == 3
    assert len(parser.checkboxes) == 1
    assert "submit-btn" in parser.buttons
    assert "offscreen-target" in parser.buttons
    assert parser.external_urls == []
    assert "preventDefault()" in html
    assert "state-summary" in html
    assert "checkbox_toggle_count" in html


def test_synthetic_app_imports_and_check_passes() -> None:
    mod = _load_module("eval_synthetic_app_test", SYNTHETIC_APP_PATH)
    assert mod.SMALL_BUTTON_SIZE < 24
    assert len(mod.TEXT_FIELD_NAMES) == 3

    res = subprocess.run(
        [sys.executable, str(SYNTHETIC_APP_PATH), "--check"],
        cwd=ROOT,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["small_button_px"][0] < 24
    assert payload["small_button_px"][1] < 24
    assert payload["state"]["tiny_clicks"] == 1
    assert payload["state"]["checkbox_checked"] is True
    assert payload["state"]["checkbox_toggles"] == 1
    assert payload["state"]["file_dialog_result"] == "cancelled"


def test_no_personal_paths_or_emails_in_evals_or_doc() -> None:
    targets = [
        p
        for p in sorted(EVALS_DIR.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    ] + [BASELINE_DOC_PATH]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert MACHINE_PATH_RE.search(text) is None, f"machine path leaked in {path}"
        for match in EMAIL_RE.finditer(text):
            assert EMAIL_OK_RE.search(match.group(0)), f"non-placeholder email {match.group(0)} in {path}"
