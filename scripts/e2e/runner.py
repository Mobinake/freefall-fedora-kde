"""The 100-case macOS suite runner (scripts/e2e_suite.py).

For each case: reset to the start state, run the agent on the goal (and its
followups), run the pass check, and record pass or fail, the steps with their
latency split, request to first action and total task time. Prints the pass
rate and p50/p95 step latency; writes everything as JSON.

Backends:
  sim    SimWorld in this process (scripts/e2e/sim.py); no VM, no screen.
  tart   a macOS VM per case (scripts/e2e/tart.py, tests/e2e_macos/README.md).

Agents (sim backend):
  stub      Freefall's real loop with the scripted fake provider (the default)
  scripted  the same loop, with model replies built from each case's oracle
            steps (scripted.py): proves the loop, the task list and the waits
            end to end with no model, never an agent's skill
  oracle  no agent: the case's own oracle steps (the harness self-test: the
          check must fail on the start state and pass after the oracle)
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from . import cases as suite
from . import record, vocab
from .vocab import CaseError

ROOT = suite.ROOT
VENV_PY = ROOT / ".venv" / "bin" / "python"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts/e2e_suite.py", description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--cases", type=int, metavar="N", help="the first N cases by id (the suite has 100); all when omitted"
    )
    p.add_argument("--tag", help="only cases with any of these tags, comma-separated (e.g. queue,wait)")
    p.add_argument("--id", action="append", default=[], help="only this case (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="list and validate the cases; run nothing")
    p.add_argument("--check", action="store_true", help="exit 0 only when every selected case passes")
    p.add_argument("--backend", choices=["sim", "tart"], default="sim")
    p.add_argument("--agent", choices=["stub", "scripted", "oracle"], default="stub", help="sim backend: who acts")
    p.add_argument("--provider", default="fake:scripted", help="tart backend: the provider spec Freefall runs with")
    p.add_argument("--live", action="store_true", help="tart backend: let Freefall act in the VM (needs a real model)")
    p.add_argument("--ssh-key", help="tart backend: the VM's ssh key (default .scratch/e2e/vm/id_ed25519)")
    p.add_argument("--tart", default="tart", help="tart backend: the tart binary")
    p.add_argument("--stub-ttft-ms", type=float, default=0.0, help="stub model: time to first token")
    p.add_argument("--stub-chunk-ms", type=float, default=0.0, help="stub model: gap between streamed chunks")
    p.add_argument("--today", help="sim backend: the date the VM thinks it is (YYYY-MM-DD)")
    p.add_argument("--out", help="results folder (default .scratch/e2e/<time>)")
    p.add_argument("--results-md", help="append a results section to this markdown file")
    p.add_argument("--src", help="the Freefall source tree under test (default: this checkout's src)")
    p.add_argument("--src-commit", help="the commit --src was taken from, for the results (e.g. a git archive)")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument(
        "--print-seed", action="store_true", help="print the base image's seed (seed.json) as guest shell commands"
    )
    return p


def print_seed() -> int:
    print(
        "#!/bin/bash\n# The base snapshot's data, from tests/e2e_macos/seed.json. Run once as the test user in the VM."
    )
    print("set -eu")
    for step in suite.load_seed()["steps"]:
        print(vocab.guest_step(step))
    return 0


def pick(args) -> list[dict]:
    all_cases = suite.load()
    chosen = suite.select(all_cases, tags=[t for t in (args.tag or "").split(",") if t], ids=args.id)
    if args.cases is not None:
        if args.cases > len(chosen):
            raise CaseError(f"asked for {args.cases} cases, the selection has {len(chosen)}")
        chosen = chosen[: args.cases]
    if not chosen:
        raise CaseError("no case matches")
    return chosen


def dry_run(chosen: list[dict]) -> int:
    seed = suite.load_seed()
    for step in seed["steps"]:
        vocab.guest_step(step)
    for c in chosen:
        # Every word must also have its VM command, or the VM could not run it.
        for step in c["start"]["steps"]:
            vocab.guest_step(step)
        vocab.guest_check(c["check"])
        extra = f" confirm={c['confirm']}" if c["confirm"] else ""
        follow = f" followups={len(c['followups'])}" if c.get("followups") else ""
        print(f"{c['id']:<36} {c['app']:<16} {','.join(c['tags']):<40} {c['timeout_s']:>4}s{extra}{follow}")
    s = suite.summary(chosen)
    print(f"\n{s['cases']} cases valid")
    print("by app: " + ", ".join(f"{k} {v}" for k, v in s["by_app"].items()))
    print("by tag: " + ", ".join(f"{k} {v}" for k, v in s["by_tag"].items()))
    print("confirmations: " + ", ".join(f"{k} {v}" for k, v in s["by_confirm"].items()))
    return 0


# ----------------------------------------------------------------- one case
def run_sim_case(case: dict, seed: dict, out: Path, args) -> dict:
    from .sim import seeded

    today = date.fromisoformat(args.today) if args.today else date.today()
    world = seeded(out / "worlds" / case["id"], seed, today)
    for step in case["start"]["steps"]:
        vocab.sim_step(world, step)
    world.tick()
    rec: dict = {"id": case["id"], "app": case["app"], "tags": case["tags"], "confirm": case["confirm"]}
    t0 = time.monotonic()
    if args.agent == "oracle":
        start_passes = vocab.sim_check(world, case["check"])
        for step in case["oracle"]:
            vocab.sim_step(world, step)
            name, params = vocab.split(step, "step")
            if name == "agent_fail" and params.get("then", "stop") == "stop":
                break  # the list stops at a failed task: the rest never runs
        world.tick()
        ok = vocab.sim_check(world, case["check"])
        rec.update(
            passed=ok and not start_passes,
            start_state_passes=start_passes,
            agent={"asked": world.agent["asked"], "answer": world.agent["answer"]},
            steps=[],
            commands=0,
            hotkey_to_overlay_ms=None,
            request_to_first_action_ms=None,
            total_task_ms=round((time.monotonic() - t0) * 1000, 1),
        )
        return rec
    import asyncio

    from .agent_sim import run_case

    runs = out / "runs" / case["id"]
    if runs.exists():
        # A reused --out: the run log is opened for appending, so an old run
        # would be read as part of this one.
        shutil.rmtree(runs)
    log = asyncio.run(
        run_case(world, case, runs, planner=args.agent, ttft_ms=args.stub_ttft_ms, chunk_ms=args.stub_chunk_ms)
    )
    parsed = record.parse_file(log)
    world.tick()
    agent = {"asked": parsed["asked"], "answer": parsed["answer"]}

    def vm(node):
        return vocab.sim_check(world, node)

    def ag(node):
        name, params = vocab.split(node, "check")
        if name == "asked":
            return agent["asked"]
        return params["text"].lower() in agent["answer"].lower()

    rec.update(passed=vocab.evaluate(case["check"], vm, ag), agent=agent, run_log=str(log), **_timing(parsed))
    return rec


def run_tart_case(case: dict, vm_backend, args) -> dict:
    rec: dict = {"id": case["id"], "app": case["app"], "tags": case["tags"], "confirm": case["confirm"]}
    try:
        vm_backend.reset()
        vm_backend.setup(case)
        parts = vm_backend.run_agent(case, args.provider, args.live)
        parsed = record.parse(record.join([(wall, record.read_jsonl(text)) for wall, text in parts]))
        agent = {"asked": parsed["asked"], "answer": parsed["answer"]}

        def ag(node):
            name, params = vocab.split(node, "check")
            if name == "asked":
                return agent["asked"]
            return params["text"].lower() in agent["answer"].lower()

        passed = vocab.evaluate(case["check"], vm_backend.check_leaf, ag)
        rec.update(passed=passed, agent=agent, **_timing(parsed))
        if getattr(vm_backend, "timed_out", False):
            # The app never finished every request: the case fails, whatever
            # the screen shows, and says so.
            rec.update(
                passed=False, timed_out=True, error=f"timed out: not every request ended in {case['timeout_s']} s"
            )
    except Exception as exc:  # one broken case must not end the suite
        rec.update(passed=False, error=str(exc)[:500], steps=[], commands=0)
    finally:
        vm_backend.stop()
    return rec


def _timing(parsed: dict) -> dict:
    return {
        k: parsed[k]
        for k in (
            "statuses",
            "steps",
            "commands",
            "hotkey_to_overlay_ms",
            "request_to_first_action_ms",
            "total_task_ms",
        )
    }


# ------------------------------------------------------------------ the run
def summarize(records: list[dict]) -> dict:
    steps = [s for r in records for s in r.get("steps", [])]
    parts = ("capture_ms", "encode_ms", "model_ms", "action_ms", "wait_ms", "verify_ms", "step_ms")
    passed = sum(1 for r in records if r["passed"])
    return {
        "cases": len(records),
        "passed": passed,
        "pass_rate": round(passed / len(records), 4) if records else 0.0,
        "steps": len(steps),
        "p50": {p: record.percentile([s[p] for s in steps], 0.5) for p in parts},
        "p95": {p: record.percentile([s[p] for s in steps], 0.95) for p in parts},
        "request_to_first_action_ms": {
            "p50": record.percentile([r.get("request_to_first_action_ms") for r in records], 0.5),
            "p95": record.percentile([r.get("request_to_first_action_ms") for r in records], 0.95),
        },
        "total_task_ms": {
            "p50": record.percentile([r.get("total_task_ms") for r in records], 0.5),
            "p95": record.percentile([r.get("total_task_ms") for r in records], 0.95),
        },
        "passed_ids": [r["id"] for r in records if r["passed"]],
        "failed_ids": [r["id"] for r in records if not r["passed"]],
        "timed_out_ids": [r["id"] for r in records if r.get("timed_out")],
    }


def commit(where: Path = ROOT) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(where), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def write_md(path: Path, meta: dict, summary: dict) -> None:
    p50, p95 = summary["p50"], summary["p95"]
    lines = [
        f"\n## {meta['date']}: {meta['backend']} backend, {meta['agent']}",
        "",
        f"- Commit: `{meta['commit']}` (Freefall under test: `{meta['freefall_commit']}`)",
        f"- Command: `{meta['command']}`",
        f"- Machine: {meta['machine']}",
        f"- Pass rate: {summary['passed']}/{summary['cases']}",
        f"- Step latency over {summary['steps']} steps: p50 {p50['step_ms']} ms, p95 {p95['step_ms']} ms",
        f"- Split p50 (p95), ms: capture {p50['capture_ms']} ({p95['capture_ms']}), encode {p50['encode_ms']} "
        f"({p95['encode_ms']}), model {p50['model_ms']} ({p95['model_ms']}), action {p50['action_ms']} "
        f"({p95['action_ms']}), wait {p50['wait_ms']} ({p95['wait_ms']}), verify {p50['verify_ms']} "
        f"({p95['verify_ms']})",
        f"- Request to first action p50 {summary['request_to_first_action_ms']['p50']} ms "
        f"(p95 {summary['request_to_first_action_ms']['p95']}), total task p50 {summary['total_task_ms']['p50']} ms "
        f"(p95 {summary['total_task_ms']['p95']})",
        "- Passed: "
        + ("all" if summary["passed"] == summary["cases"] else (", ".join(summary["passed_ids"]) or "none")),
        f"- Timed out (the app never finished every request): {', '.join(summary['timed_out_ids']) or 'none'}",
        f"- Results JSON: `{meta['results']}`",
        "",
    ]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def needs_venv() -> bool:
    if sys.version_info < (3, 11):
        return True
    try:
        import freefall  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        return True
    return False


DROPPED_ENV = ("FREEFALL_FAKE_",)


def clean_env(env=None) -> list[str]:
    """No API key and no fake-model override reaches the suite: a stub run
    must not pick up a real key or a script file from the caller's shell.
    Returns the names it removed."""
    env = os.environ if env is None else env
    gone = [k for k in env if k.endswith("_API_KEY") or k.startswith(DROPPED_ENV)]
    for k in gone:
        del env[k]
    return gone


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    clean_env()  # before the .venv re-run below, which inherits it
    args = build_parser().parse_args(argv)
    if args.print_seed:
        return print_seed()
    try:
        chosen = pick(args)
        if args.dry_run:
            return dry_run(chosen)
        if args.backend == "sim" and args.agent != "oracle" and needs_venv():
            # The stub runs Freefall itself: Python 3.11+ and the package.
            if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
                os.execv(str(VENV_PY), [str(VENV_PY), str(ROOT / "scripts" / "e2e_suite.py"), *argv])
            print("the stub agent needs the repo's .venv (make venv)", file=sys.stderr)
            return 2
        seed = suite.load_seed()
    except CaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.backend == "tart" and shutil.which(args.tart) is None:
        print(f"error: {args.tart} not found: install the pinned Tart (tests/e2e_macos/README.md)", file=sys.stderr)
        return 2
    out = Path(args.out) if args.out else ROOT / ".scratch" / "e2e" / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    records = []
    vm_backend = None
    if args.backend == "tart":
        from .tart import SSH_KEY, TartVM

        key = Path(args.ssh_key) if args.ssh_key else SSH_KEY
        vm_backend = TartVM(key=key, known_hosts=key.parent / "known_hosts", tart=args.tart)
    for i, case in enumerate(chosen, 1):
        if args.backend == "sim":
            rec = run_sim_case(case, seed, out, args)
        else:
            rec = run_tart_case(case, vm_backend, args)
        records.append(rec)
        steps = rec.get("steps", [])
        print(f"[{i:3}/{len(chosen)}] {'PASS' if rec['passed'] else 'fail'} {case['id']:<36} steps={len(steps)}")
    summary = summarize(records)
    meta = {
        "date": date.today().isoformat(),
        "commit": commit(),
        "freefall_commit": args.src_commit or (commit(Path(args.src)) if args.src else commit()),
        "command": "python3 scripts/e2e_suite.py " + " ".join(argv),
        "backend": args.backend,
        "agent": args.agent if args.backend == "sim" else f"provider {args.provider}",
        "machine": f"{platform.machine()} {platform.system()} {platform.mac_ver()[0] or platform.release()}",
        "results": str(out / "results.json"),
    }
    (out / "results.json").write_text(json.dumps({"meta": meta, "summary": summary, "cases": records}, indent=1) + "\n")
    if args.results_md:
        write_md(Path(args.results_md), meta, summary)
    if args.json:
        print(json.dumps(summary, indent=1))
    else:
        p50, p95 = summary["p50"]["step_ms"], summary["p95"]["step_ms"]
        print(f"\npass rate {summary['passed']}/{summary['cases']}; step latency p50 {p50} ms, p95 {p95} ms")
        print(f"results: {out / 'results.json'}")
    if args.check and summary["passed"] != summary["cases"]:
        return 1
    return 0
