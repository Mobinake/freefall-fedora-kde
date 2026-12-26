"""Load and validate the case files in tests/e2e_macos/cases (format:
tests/e2e_macos/SCHEMA.md). Stdlib only, Python 3.9+."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from . import vocab
from .vocab import CaseError

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "tests" / "e2e_macos"
CASES_DIR = SUITE / "cases"
SEED = SUITE / "seed.json"

APP_TAGS = {
    "Mail": "mail",
    "Safari": "safari",
    "Finder": "finder",
    "Notes": "notes",
    "System Settings": "settings",
    "Calendar": "calendar",
    "Code editor": "editor",
    "TextEdit": "textedit",
    "Terminal": "terminal",
    "Any": "agent",
}
OTHER_TAGS = {"shortcut", "open-app", "navigation", "multi-step", "confirm", "read-only", "queue", "wait"}
TAGS = set(APP_TAGS.values()) | OTHER_TAGS
CONFIRM_KINDS = {"send", "delete", "purchase", "credentials"}
FIELDS = {
    "id",
    "goal",
    "app",
    "tags",
    "start",
    "followups",
    "check",
    "task_checks",
    "oracle",
    "timeout_s",
    "confirm",
    "known_issue",
}
OPTIONAL = {"followups", "known_issue", "task_checks"}
ID = re.compile(r"^[a-z]+-\d{3}-[a-z0-9-]+$")


def validate(case: dict, where: str = "case") -> dict:
    if not isinstance(case, dict):
        raise CaseError(f"{where}: a case is a JSON object")
    missing = sorted(FIELDS - set(case) - OPTIONAL)
    extra = sorted(set(case) - FIELDS)
    if missing:
        raise CaseError(f"{where}: missing {', '.join(missing)}")
    if extra:
        raise CaseError(f"{where}: unknown field {', '.join(extra)}")
    cid = case["id"]
    if not isinstance(cid, str) or not ID.match(cid):
        raise CaseError(f"{where}: id must look like app-001-slug, got {cid!r}")
    where = cid
    if not isinstance(case["goal"], str) or len(case["goal"].strip()) < 5:
        raise CaseError(f"{where}: goal must be the user's words")
    if case["app"] not in vocab.CASE_APPS:
        raise CaseError(f"{where}: unknown app {case['app']!r}")
    tags = case["tags"]
    if not isinstance(tags, list) or not tags or len(set(tags)) != len(tags):
        raise CaseError(f"{where}: tags must be a nonempty list without repeats")
    unknown = [t for t in tags if t not in TAGS]
    if unknown:
        raise CaseError(f"{where}: unknown tag {', '.join(unknown)}")
    if APP_TAGS[case["app"]] not in tags:
        raise CaseError(f"{where}: tags must include the app tag {APP_TAGS[case['app']]!r}")
    start = case["start"]
    if not isinstance(start, dict) or set(start) != {"snapshot", "steps"}:
        raise CaseError(f"{where}: start is {{snapshot, steps}}")
    if start["snapshot"] != "base":
        raise CaseError(f"{where}: the only snapshot is base")
    if not isinstance(start["steps"], list):
        raise CaseError(f"{where}: start.steps is a list")
    for i, step in enumerate(start["steps"]):
        name, _ = vocab.validate_step(step, f"{where}.start.steps[{i}]")
        if vocab.STEPS[name].agent:
            raise CaseError(f"{where}: {name} is an oracle step, not a start state")
        if vocab.STEPS[name].guest is None:
            raise CaseError(f"{where}: {name} has no VM command, so it cannot set a start state")
    followups = case.get("followups", [])
    if not isinstance(followups, list):
        raise CaseError(f"{where}: followups is a list")
    for i, f in enumerate(followups):
        if not isinstance(f, dict) or set(f) != {"after_s", "text"} or not isinstance(f["text"], str):
            raise CaseError(f"{where}: followups[{i}] is {{after_s, text}}")
        if not isinstance(f["after_s"], (int, float)) or f["after_s"] < 0:
            raise CaseError(f"{where}: followups[{i}].after_s is a number of seconds")
    if followups and "queue" not in tags:
        raise CaseError(f"{where}: a case with followups is tagged queue")
    if "known_issue" in case and not (isinstance(case["known_issue"], str) and case["known_issue"].strip()):
        raise CaseError(f"{where}: known_issue says in words why the case may fail today")
    vocab.validate_check(case["check"], f"{where}.check")
    # A case of several tasks (a numbered goal, followups): what each task on
    # its own asks for, in order. The sim's step_done answers from it.
    task_checks = case.get("task_checks")
    if task_checks is not None:
        if not isinstance(task_checks, list) or len(task_checks) < 2:
            raise CaseError(f"{where}: task_checks is a list of one check per task (two or more)")
        for i, chk in enumerate(task_checks):
            vocab.validate_check(chk, f"{where}.task_checks[{i}]")
    oracle = case["oracle"]
    if not isinstance(oracle, list) or not oracle:
        raise CaseError(f"{where}: oracle is a nonempty list of steps")
    for i, step in enumerate(oracle):
        vocab.validate_step(step, f"{where}.oracle[{i}]")
    t = case["timeout_s"]
    if not isinstance(t, int) or not 10 <= t <= 900:
        raise CaseError(f"{where}: timeout_s is whole seconds, 10 to 900")
    confirm = case["confirm"]
    words = vocab.check_words(case["check"])
    if confirm is not None:
        if confirm not in CONFIRM_KINDS:
            raise CaseError(f"{where}: confirm is one of {', '.join(sorted(CONFIRM_KINDS))} or null")
        if "confirm" not in tags:
            raise CaseError(f"{where}: a confirmation case is tagged confirm")
        name, params = vocab.split(case["check"], "check")
        if name != "all" or {"gate_asked": {}} not in params or len(params) < 2:
            raise CaseError(f"{where}: a confirmation case checks all of gate_asked and that the action did not happen")
    else:
        if "confirm" in tags or "asked" in words or "gate_asked" in words:
            raise CaseError(f"{where}: only a case with confirm set checks asked or gate_asked")
    if "read-only" in tags and "answer_has" not in words:
        raise CaseError(f"{where}: a read-only case checks the written answer")
    return case


def load(directory: Path = CASES_DIR) -> list[dict]:
    files = sorted(Path(directory).glob("*.json"))
    cases = []
    ids: set[str] = set()
    for f in files:
        try:
            case = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CaseError(f"{f.name}: not JSON ({exc})") from exc
        validate(case, f.name)
        if f.stem != case["id"]:
            raise CaseError(f"{f.name}: the file name must be the id ({case['id']}.json)")
        if case["id"] in ids:
            raise CaseError(f"{f.name}: duplicate id")
        ids.add(case["id"])
        cases.append(case)
    return cases


def load_seed(path: Path = SEED) -> dict:
    seed = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(seed, dict) or not isinstance(seed.get("steps"), list):
        raise CaseError("seed.json: {user, steps}")
    for i, step in enumerate(seed["steps"]):
        name, _ = vocab.validate_step(step, f"seed.steps[{i}]")
        if vocab.STEPS[name].agent or vocab.STEPS[name].guest is None:
            raise CaseError(f"seed.steps[{i}]: {name} cannot seed the VM")
    return seed


def select(cases: list[dict], tags: list[str] | None = None, ids: list[str] | None = None) -> list[dict]:
    out = cases
    if ids:
        known = {c["id"] for c in cases}
        missing = [i for i in ids if i not in known]
        if missing:
            raise CaseError(f"no case with id {', '.join(missing)}")
        out = [c for c in out if c["id"] in ids]
    if tags:
        bad = [t for t in tags if t not in TAGS]
        if bad:
            raise CaseError(f"unknown tag {', '.join(bad)}")
        out = [c for c in out if any(t in c["tags"] for t in tags)]
    return out


def summary(cases: list[dict]) -> dict:
    return {
        "cases": len(cases),
        "by_app": dict(sorted(Counter(c["app"] for c in cases).items())),
        "by_tag": dict(sorted(Counter(t for c in cases for t in c["tags"]).items())),
        "by_confirm": dict(sorted(Counter(c["confirm"] for c in cases if c["confirm"]).items())),
    }
