#!/usr/bin/env python3
"""Phase 0 baseline evaluation harness for Freefall.

Consumes the frozen `last_runs/` directory contract:
- Default path: `$XDG_DATA_HOME/freefall/last_runs` (fallback `~/.local/share/freefall/last_runs`)
- Per-session directory: `<last_runs>/<session_id>/`
  - `turn_XX_input.jpg`, `turn_XX_annotated.jpg`
  - `turn_XX_meta.json`
  - `session_meta.json`

Modes:
- `--list`: print the 12 reproducible scenarios from `evals/scenarios.json`.
- `--mode collect --runs-dir <dir> [--output <md>]`: aggregate sessions into Markdown.
- `--mode synthetic [--output <md>]`: generate deterministic synthetic sessions in a
  temporary directory (never touching `$HOME` or real `last_runs/`) and run the collector.
- `--mode live`: refuses to run unless `--confirm-live` is explicitly passed.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_SCENARIOS_PATH = HERE / "scenarios.json"
TOKEN_KEYS = ("input", "output", "reasoning", "total")

# Minimal valid 1x1 JPEG bytes so synthetic runs exercise the full file layout using stdlib only.
_TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAUDBAQEAwUEBAQFBQUGBwwIBwcHBw8LCwkMEQ8SEhEPERETFhwXExQaFRERGCEYGh0dHx8fExciJCIeJB"
    "weHx7/2wBDAQUFBQcGBw4ICA4eFBEUHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh7/wAARCAABAAEDASIA"
    "AhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0"
    "KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWm"
    "p6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8"
    "QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElK"
    "U1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6O"
    "nq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwAooooA/9k="
)


def default_runs_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "freefall" / "last_runs"


def load_scenarios(path: Path = DEFAULT_SCENARIOS_PATH) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("scenarios"), list):
        return data["scenarios"]
    if isinstance(data, list):
        return data
    raise ValueError(f"Unsupported scenarios format in {path}")


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_tokens(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {"input": 0, "output": 0, "reasoning": 0, "total": 0}
    inp = _to_int(raw.get("input"), 0)
    out = _to_int(raw.get("output"), 0)
    reasoning = _to_int(raw.get("reasoning"), 0)
    total_raw = raw.get("total")
    total = inp + out + reasoning if total_raw is None else _to_int(total_raw, inp + out + reasoning)
    return {"input": inp, "output": out, "reasoning": reasoning, "total": total}


def _sum_tokens(items: list[dict[str, int]]) -> dict[str, int]:
    result = {k: 0 for k in TOKEN_KEYS}
    for item in items:
        for k in TOKEN_KEYS:
            result[k] += item.get(k, 0)
    return result


@dataclass
class SessionRecord:
    session_id: str
    scenario_id: str | None
    task: str
    model: str
    status: str
    success: bool
    turns: int
    total_latency_ms: float
    turn_latencies_ms: list[float] = field(default_factory=list)
    tokens: dict[str, int] = field(default_factory=lambda: {k: 0 for k in TOKEN_KEYS})
    drop_reasons: Counter[str] = field(default_factory=Counter)


@dataclass
class BaselineReport:
    runs_dir: str
    source_label: str
    sessions: list[SessionRecord]
    warnings: list[str]
    known_scenarios: list[dict[str, Any]]

    @property
    def total_sessions(self) -> int:
        return len(self.sessions)

    @property
    def successful_sessions(self) -> int:
        return sum(1 for s in self.sessions if s.success)

    @property
    def success_rate_pct(self) -> float:
        if not self.sessions:
            return 0.0
        return (self.successful_sessions / self.total_sessions) * 100.0

    @property
    def total_turns(self) -> int:
        return sum(s.turns for s in self.sessions)

    @property
    def avg_turns(self) -> float:
        if not self.sessions:
            return 0.0
        return self.total_turns / self.total_sessions

    @property
    def total_latency_ms(self) -> float:
        return sum(s.total_latency_ms for s in self.sessions)

    @property
    def mean_turn_latency_ms(self) -> float:
        observed = [lat for s in self.sessions for lat in s.turn_latencies_ms]
        if observed:
            return sum(observed) / len(observed)
        if self.total_turns > 0:
            return self.total_latency_ms / self.total_turns
        return 0.0

    @property
    def total_tokens(self) -> dict[str, int]:
        return _sum_tokens([s.tokens for s in self.sessions])

    @property
    def drop_reasons(self) -> Counter[str]:
        total: Counter[str] = Counter()
        for s in self.sessions:
            total.update(s.drop_reasons)
        return total


def _extract_drop_reasons(turn_meta: dict[str, Any]) -> Counter[str]:
    counts: Counter[str] = Counter()
    raw_items = turn_meta.get("drop_reasons")
    if not isinstance(raw_items, list):
        return counts
    for item in raw_items:
        if isinstance(item, dict):
            reason = str(item.get("reason") or "unknown").strip() or "unknown"
        elif isinstance(item, str):
            reason = item.strip() or "unknown"
        else:
            reason = "unknown"
        counts[reason] += 1
    return counts


def collect_runs(
    runs_dir: Path,
    *,
    scenarios: list[dict[str, Any]] | None = None,
    source_label: str = "COLLECTED",
) -> BaselineReport:
    if not runs_dir.exists():
        raise FileNotFoundError(f"Runs directory does not exist: {runs_dir}")
    if not runs_dir.is_dir():
        raise NotADirectoryError(f"Runs path is not a directory: {runs_dir}")

    sessions: list[SessionRecord] = []
    warnings: list[str] = []

    for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue

        session_meta_path = entry / "session_meta.json"
        turn_paths = sorted(entry.glob("turn_*_meta.json"))
        if not session_meta_path.is_file() and not turn_paths:
            continue

        session_meta: dict[str, Any] = {}
        if session_meta_path.is_file():
            try:
                loaded = json.loads(session_meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    session_meta = loaded
                else:
                    warnings.append(f"{entry.name}/session_meta.json: expected JSON object")
            except json.JSONDecodeError as exc:
                warnings.append(f"{entry.name}/session_meta.json: invalid JSON ({exc.msg})")

        turn_metas: list[dict[str, Any]] = []
        turn_latencies: list[float] = []
        turn_tokens_list: list[dict[str, int]] = []
        session_drops: Counter[str] = Counter()

        for tp in turn_paths:
            try:
                loaded = json.loads(tp.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                warnings.append(f"{entry.name}/{tp.name}: invalid JSON ({exc.msg})")
                continue
            if not isinstance(loaded, dict):
                warnings.append(f"{entry.name}/{tp.name}: expected JSON object")
                continue
            turn_metas.append(loaded)
            lat = _to_float(loaded.get("latency_ms"))
            if lat is not None:
                turn_latencies.append(lat)
            turn_tokens_list.append(_normalize_tokens(loaded.get("tokens")))
            session_drops.update(_extract_drop_reasons(loaded))

        if not session_meta and not turn_metas:
            continue

        session_id = str(session_meta.get("session_id") or entry.name)
        raw_scenario = session_meta.get("scenario_id")
        scenario_id = str(raw_scenario) if raw_scenario not in (None, "") else None
        task = str(session_meta.get("task") or (turn_metas[0].get("task") if turn_metas else "") or "")
        model = str(session_meta.get("model") or (turn_metas[0].get("model") if turn_metas else "") or "unknown")
        status = str(session_meta.get("status") or ("incomplete" if not session_meta else "unknown"))

        # why: tolerate older or incomplete session_meta files omitting explicit success bool
        if isinstance(session_meta.get("success"), bool):
            success = session_meta["success"]
        else:
            success = status == "done"

        turns_raw = session_meta.get("turns")
        turns = _to_int(turns_raw, len(turn_metas)) if turns_raw is not None else len(turn_metas)

        lat_raw = _to_float(session_meta.get("total_latency_ms"))
        total_latency_ms = lat_raw if lat_raw is not None else sum(turn_latencies)

        if isinstance(session_meta.get("tokens"), dict):
            tokens = _normalize_tokens(session_meta["tokens"])
        else:
            tokens = _sum_tokens(turn_tokens_list)

        sessions.append(
            SessionRecord(
                session_id=session_id,
                scenario_id=scenario_id,
                task=task,
                model=model,
                status=status,
                success=success,
                turns=turns,
                total_latency_ms=total_latency_ms,
                turn_latencies_ms=turn_latencies,
                tokens=tokens,
                drop_reasons=session_drops,
            )
        )

    return BaselineReport(
        runs_dir=str(runs_dir),
        source_label=source_label,
        sessions=sessions,
        warnings=warnings,
        known_scenarios=list(scenarios or []),
    )


def render_markdown_report(report: BaselineReport) -> str:
    tokens = report.total_tokens
    lines: list[str] = []

    if report.source_label == "SYNTHETIC":
        lines.append("# Freefall Phase 0 Baseline Report — SYNTHETIC")
        lines.append("")
        lines.append("> **SYNTHETIC**: Pipeline validation only. These figures are NOT real desktop metrics.")
    else:
        lines.append("# Freefall Phase 0 Baseline Report")
    lines.append("")
    lines.append(f"- Source: `{report.source_label}`")
    lines.append(f"- Runs dir: `{report.runs_dir}`")
    lines.append("")

    lines.append("## Summary Metrics")
    lines.append("")
    lines.append("| Métrica | Valor |")
    lines.append("| --- | --- |")
    lines.append(f"| Sesiones | {report.total_sessions} |")
    lines.append(
        f"| % éxito | {report.success_rate_pct:.1f}% ({report.successful_sessions}/{report.total_sessions}) |"
    )
    lines.append(f"| Turnos totales | {report.total_turns} |")
    lines.append(f"| Turnos promedio | {report.avg_turns:.2f} |")
    lines.append(f"| Latencia media por turno | {report.mean_turn_latency_ms:.1f} ms |")
    lines.append(f"| Latencia total | {report.total_latency_ms:.1f} ms |")
    lines.append(
        f"| Tokens totales (input / output / reasoning / total) | "
        f"{tokens['input']} / {tokens['output']} / {tokens['reasoning']} / {tokens['total']} |"
    )
    lines.append("")

    lines.append("## Drop Reasons")
    lines.append("")
    if report.drop_reasons:
        lines.append("| Razón | Cantidad |")
        lines.append("| --- | --- |")
        for reason, count in sorted(report.drop_reasons.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| `{reason}` | {count} |")
    else:
        lines.append("No drop reasons recorded.")
    lines.append("")

    lines.append("## Per-Scenario Breakdown")
    lines.append("")
    lines.append("| Scenario ID | Sesiones | % éxito | Turnos prom. | Latencia media/turno (ms) | Latencia total (ms) | Tokens (total) |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")

    grouped: dict[str, list[SessionRecord]] = defaultdict(list)
    for session in report.sessions:
        key = session.scenario_id if session.scenario_id else "(unmapped)"
        grouped[key].append(session)

    ordered_keys: list[str] = []
    seen: set[str] = set()
    for sc in report.known_scenarios:
        sid = str(sc.get("id") or "")
        if sid and sid in grouped:
            ordered_keys.append(sid)
            seen.add(sid)
    for key in sorted(grouped):
        if key not in seen:
            ordered_keys.append(key)

    if ordered_keys:
        for key in ordered_keys:
            items = grouped[key]
            ok_count = sum(1 for s in items if s.success)
            rate = (ok_count / len(items)) * 100.0
            turns_sum = sum(s.turns for s in items)
            avg_t = turns_sum / len(items)
            lat_sum = sum(s.total_latency_ms for s in items)
            obs_lats = [lat for s in items for lat in s.turn_latencies_ms]
            mean_lat = sum(obs_lats) / len(obs_lats) if obs_lats else (lat_sum / turns_sum if turns_sum else 0.0)
            tok_total = sum(s.tokens["total"] for s in items)
            lines.append(
                f"| `{key}` | {len(items)} | {rate:.1f}% ({ok_count}/{len(items)}) | "
                f"{avg_t:.2f} | {mean_lat:.1f} | {lat_sum:.1f} | {tok_total} |"
            )
    else:
        lines.append("| *(sin sesiones)* | 0 | 0.0% (0/0) | 0.00 | 0.0 | 0.0 | 0 |")

    if report.warnings:
        lines.append("")
        lines.append("## Warnings")
        lines.append("")
        for msg in report.warnings:
            lines.append(f"- {msg}")

    return "\n".join(lines) + "\n"


def _write_synthetic_runs(root: Path) -> None:
    """Populate a deterministic multi-session `last_runs/` tree inside `root`."""
    specs = [
        {
            "session_id": "syn-01-small-button",
            "scenario_id": "small-button-synthetic",
            "task": "Click the small 20x20 target button in the synthetic eval app.",
            "model": "synthetic/mock-vlm-1",
            "status": "done",
            "success": True,
            "started_at": "2026-12-29T20:00:00Z",
            "ended_at": "2026-12-29T20:00:02Z",
            "turns": [
                {
                    "turn": 1,
                    "latency_ms": 420.0,
                    "tokens": {"input": 500, "output": 60, "reasoning": 40, "total": 600},
                    "actions": [{"verb": "click", "raw": "click(210, 180)", "x": 210, "y": 180}],
                    "drop_reasons": [],
                },
                {
                    "turn": 2,
                    "latency_ms": 380.0,
                    "tokens": {"input": 520, "output": 40, "reasoning": 0, "total": 560},
                    "actions": [{"verb": "done", "raw": "done()"}],
                    "drop_reasons": [],
                },
            ],
        },
        {
            "session_id": "syn-02-form",
            "scenario_id": "web-form-and-checkbox",
            "task": "Fill 3-field offline web form and check checkbox.",
            "model": "synthetic/mock-vlm-1",
            "status": "done",
            "success": True,
            "started_at": "2026-12-29T20:01:00Z",
            "ended_at": "2026-12-29T20:01:04Z",
            "turns": [
                {
                    "turn": 1,
                    "latency_ms": 510.0,
                    "tokens": {"input": 600, "output": 90, "reasoning": 20, "total": 710},
                    "actions": [{"verb": "type", "raw": "type('Ada Lovelace')"}],
                    "drop_reasons": [{"raw": "click(10, 10)", "reason": "stale"}],
                },
                {
                    "turn": 2,
                    "latency_ms": 490.0,
                    "tokens": {"input": 610, "output": 80, "reasoning": 10, "total": 700},
                    "actions": [{"verb": "click", "raw": "click(140, 320)", "x": 140, "y": 320}],
                    "drop_reasons": [],
                },
                {
                    "turn": 3,
                    "latency_ms": 300.0,
                    "tokens": {"input": 580, "output": 30, "reasoning": 0, "total": 610},
                    "actions": [{"verb": "done", "raw": "done()"}],
                    "drop_reasons": [],
                },
            ],
        },
        {
            "session_id": "syn-03-checkbox-fail",
            "scenario_id": "checkbox-no-double-toggle",
            "task": "Check the offline confirmation checkbox once and stop.",
            "model": "synthetic/mock-vlm-1",
            "status": "max_turns",
            "success": False,
            "started_at": "2026-12-29T20:02:00Z",
            "ended_at": "2026-12-29T20:02:03Z",
            "turns": [
                {
                    "turn": 1,
                    "latency_ms": 450.0,
                    "tokens": {"input": 480, "output": 55, "total": 535},
                    "actions": [{"verb": "click", "raw": "click(90, 290)", "x": 90, "y": 290}],
                    "drop_reasons": [{"raw": "click(90, 290)", "reason": "repeat"}],
                },
                {
                    "turn": 2,
                    "latency_ms": 550.0,
                    "tokens": {"input": 490, "output": 65, "reasoning": 0, "total": 555},
                    "actions": [{"verb": "click", "raw": "click(90, 290)", "x": 90, "y": 290}],
                    "drop_reasons": [{"raw": "click(90, 290)", "reason": "rejected"}],
                },
            ],
        },
        {
            "session_id": "syn-04-unmapped",
            "scenario_id": None,
            "task": "Open KCalc via desktop entry.",
            "model": "synthetic/mock-vlm-1",
            "status": "done",
            "success": True,
            "started_at": "2026-12-29T20:03:00Z",
            "ended_at": "2026-12-29T20:03:01Z",
            "turns": [
                {
                    "turn": 1,
                    "latency_ms": 400.0,
                    "tokens": {"input": 400, "output": 50, "reasoning": 0, "total": 450},
                    "actions": [{"verb": "open_app", "raw": "open_app('org.kde.kcalc.desktop')"}],
                    "drop_reasons": [],
                },
            ],
        },
    ]

    for spec in specs:
        session_dir = root / spec["session_id"]
        session_dir.mkdir(parents=True, exist_ok=True)
        norm_turns = []
        total_lat = 0.0
        for turn in spec["turns"]:
            idx = turn["turn"]
            (session_dir / f"turn_{idx:02d}_input.jpg").write_bytes(_TINY_JPEG)
            (session_dir / f"turn_{idx:02d}_annotated.jpg").write_bytes(_TINY_JPEG)
            turn_meta = {
                "session_id": spec["session_id"],
                "task": spec["task"],
                "turn": idx,
                "timestamp": spec["started_at"],
                "model": spec["model"],
                "status": "ok",
                "prompt_summary": spec["task"][:60],
                "raw_response": f"synthetic turn {idx}",
                "actions": turn["actions"],
                "tokens": turn["tokens"],
                "latency_ms": turn["latency_ms"],
                "changed_rect": None,
                "drop_reasons": turn["drop_reasons"],
                "frame": {"width": 1280, "height": 720, "seq": idx},
            }
            (session_dir / f"turn_{idx:02d}_meta.json").write_text(
                json.dumps(turn_meta, indent=2) + "\n",
                encoding="utf-8",
            )
            norm_turns.append(_normalize_tokens(turn["tokens"]))
            total_lat += float(turn["latency_ms"])

        session_meta = {
            "session_id": spec["session_id"],
            "task": spec["task"],
            "scenario_id": spec["scenario_id"],
            "model": spec["model"],
            "started_at": spec["started_at"],
            "ended_at": spec["ended_at"],
            "status": spec["status"],
            "success": spec["success"],
            "turns": len(spec["turns"]),
            "total_latency_ms": total_lat,
            "tokens": _sum_tokens(norm_turns),
        }
        (session_dir / "session_meta.json").write_text(
            json.dumps(session_meta, indent=2) + "\n",
            encoding="utf-8",
        )


def _print_scenarios(scenarios: list[dict[str, Any]]) -> None:
    print(f"Total scenarios: {len(scenarios)}")
    for idx, sc in enumerate(scenarios, start=1):
        fixture = sc.get("fixture") or "-"
        print(
            f"{idx:2d}. {sc['id']} [{sc['language']}] ({sc['category']}) "
            f"| app: {sc['target_app']} | fixture: {fixture} | {sc['title']}"
        )


def _emit_report(markdown: str, output_path: Path | None) -> None:
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8")
    sys.stdout.write(markdown)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freefall Phase 0 baseline evaluation harness.")
    parser.add_argument("--scenarios", type=Path, default=DEFAULT_SCENARIOS_PATH)
    parser.add_argument("--list", action="store_true", help="List all scenarios and exit.")
    parser.add_argument("--mode", choices=("collect", "synthetic", "live"), default=None)
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=None,
        help="Path to last_runs/ directory for --mode collect (defaults to XDG data path).",
    )
    parser.add_argument("--output", type=Path, default=None, help="Optional Markdown report output path.")
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="Explicitly confirm approval before --mode live may proceed.",
    )
    args = parser.parse_args(argv)

    scenarios = load_scenarios(args.scenarios)

    if args.list:
        _print_scenarios(scenarios)
        return 0

    if args.mode is None:
        parser.error("one of --list or --mode {collect,synthetic,live} is required")

    if args.mode == "synthetic":
        with tempfile.TemporaryDirectory(prefix="freefall_eval_synthetic_") as tmp:
            runs_dir = Path(tmp) / "last_runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            _write_synthetic_runs(runs_dir)
            report = collect_runs(runs_dir, scenarios=scenarios, source_label="SYNTHETIC")
            _emit_report(render_markdown_report(report), args.output)
        return 0

    if args.mode == "collect":
        runs_dir = args.runs_dir if args.runs_dir is not None else default_runs_dir()
        try:
            report = collect_runs(runs_dir, scenarios=scenarios, source_label="COLLECTED")
        except (FileNotFoundError, NotADirectoryError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        _emit_report(render_markdown_report(report), args.output)
        return 0

    if args.mode == "live":
        if not args.confirm_live:
            print(
                "Refusing to run --mode live without --confirm-live.\n"
                "Live baseline execution drives the real desktop (decision A3 requires explicit approval).\n"
                "To validate the reporting pipeline safely without touching the desktop, run:\n"
                "  python3 evals/run_baseline.py --mode synthetic\n"
                "Once approved by the user, re-run with:\n"
                "  python3 evals/run_baseline.py --mode live --confirm-live",
                file=sys.stderr,
            )
            return 2

        runs_dir = args.runs_dir if args.runs_dir is not None else default_runs_dir()
        print("Live baseline confirmed (--confirm-live).")
        print(f"Scenarios ({len(scenarios)}): {args.scenarios}")
        print(f"Expected ring-buffer directory: {runs_dir}")
        print("This harness does not hijack the desktop automatically; execute each scenario with Freefall,")
        print("verify `FREEFALL_DEBUG_VISUAL_RING=1`, then collect results with:")
        print(f"  python3 evals/run_baseline.py --mode collect --runs-dir \"{runs_dir}\" --output docs/EVAL_BASELINE_LIVE.md")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
