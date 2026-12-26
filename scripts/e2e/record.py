"""Read a Freefall run log (the JSONL the brain writes to --runs-dir) into what
the suite records per case: the agent's record (asked, answer), steps with a
latency split, request to first action and total task time.

A step is one turn of the loop: capture a frame, encode it, the model round
trip, the actions it wrote, and the verify wait until the screen reacted.

  capture_ms   grabbing the frame (the turn event's grab_ms)
  encode_ms    JPEG encoding it (encode_ms)
  model_ms     request sent -> the turn's last command line complete
  action_ms    sum of the turn's dispatch clocks (gate + posting input)
  verify_ms    last input posted -> first changed frame after it
  step_ms      frame captured -> screen reacted (or last input posted)

Stdlib only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ACTING = {
    "click",
    "double",
    "right",
    "drag",
    "scroll",
    "type",
    "press",
    "hold",
    "release",
    "open",
    "copy",
    "focus",
    "key",
}
# What counts as the agent's written answer: its last done or answer line and
# the closing summary of its last run (and of its task list), never narration
# (a say line, or a done line the run went on after) on the way there.
ANSWER_LINE = re.compile(r'^\s*(answer|done)\s+"(.*)"\s*$')


def read_jsonl(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a line cut off when the run was stopped
    return out


def _ms(a, b):
    if a is None or b is None:
        return None
    return round((b - a) * 1000.0, 1)


def _sum(values: list) -> float | None:
    xs = [v for v in values if v is not None]
    return round(sum(xs), 1) if xs else None


def _verb(command: str) -> str:
    return (command or "").strip().split(" ", 1)[0]


def parse(events: list[dict]) -> dict:
    turns: dict[int, dict] = {}
    timings_by_turn: dict[int, list[dict]] = {}
    order: list[int] = []
    asked = False
    final_line = ""
    last_summary = ""
    last_list = ""
    statuses: list[str] = []
    task_t = events[0]["t"] if events else 0.0
    task_seen = False
    done_t = None
    # Turn numbers restart for each request (followups); key them in log order.
    seq = 0
    current: dict[int, int] = {}
    for ev in events:
        kind = ev.get("type")
        if kind in ("task", "task_start") and not task_seen:
            # The request: the suite's own mark, or the app's first task.
            task_t, task_seen = ev["t"], True
        elif kind == "turn":
            seq += 1
            current[ev["turn"]] = seq
            turns[seq] = ev
            order.append(seq)
        elif kind == "turn_done":
            for line in (ev.get("text") or "").splitlines():
                m = ANSWER_LINE.match(line)
                if m:
                    final_line = m.group(2)
        elif kind == "timing":
            key = current.get(ev.get("turn"), ev.get("turn"))
            timings_by_turn.setdefault(key, []).append(ev)
        elif kind == "confirm_asked":
            asked = True
        elif kind == "list_done":
            last_list = str(ev.get("summary") or "")  # the task list's closing line
        elif kind == "run_done":
            statuses.append(ev.get("status") or "")
            if ev.get("status") == "asked":
                asked = True
            last_summary = str(ev.get("summary") or "")
            done_t = ev["t"]
    steps = []
    first_action_t = None
    for key in order:
        turn = turns[key]
        ts = timings_by_turn.get(key, [])
        line_done = [t.get("line_done_t") for t in ts if t.get("line_done_t") is not None]
        dispatched = [t.get("dispatched_t") for t in ts if t.get("dispatched_t") is not None]
        reacted = [t.get("app_response_t") for t in ts if t.get("app_response_t") is not None]
        for t in ts:
            if _verb(t.get("command", "")) in ACTING and t.get("dispatched_t") is not None:
                if first_action_t is None or t["dispatched_t"] < first_action_t:
                    first_action_t = t["dispatched_t"]
        dispatch = [(t.get("clocks") or {}).get("dispatch") for t in ts if _verb(t.get("command", "")) in ACTING]
        waits = [(t.get("clocks") or {}).get("dispatch") for t in ts if _verb(t.get("command", "")) == "wait"]
        end = max(reacted) if reacted else (max(dispatched) if dispatched else None)
        steps.append(
            {
                "commands": [t.get("command", "") for t in ts],
                "capture_ms": turn.get("grab_ms"),
                "encode_ms": turn.get("encode_ms"),
                "observation_ms": _ms(turn.get("frame_t"), turn.get("request_t")),
                "model_ms": _ms(turn.get("request_t"), max(line_done)) if line_done else None,
                "action_ms": _sum(dispatch),
                "wait_ms": _sum(waits),
                "verify_ms": _ms(max(dispatched), max(reacted)) if dispatched and reacted else None,
                "step_ms": _ms(turn.get("frame_t"), end),
            }
        )
    unique = list(dict.fromkeys(a.strip() for a in (final_line, last_summary, last_list) if a and a.strip()))
    return {
        "asked": asked,
        "answer": " ".join(unique),
        "statuses": statuses,
        "steps": steps,
        "commands": sum(len(s["commands"]) for s in steps),
        # The CLI and the in-process sim have no overlay: no hotkey to time.
        "hotkey_to_overlay_ms": None,
        "request_to_first_action_ms": _ms(task_t, first_action_t),
        "total_task_ms": _ms(task_t, done_t),
    }


TIME_FIELDS = (
    "t",
    "frame_t",
    "request_t",
    "headers_t",
    "line_start_t",
    "line_done_t",
    "dispatched_t",
    "app_response_t",
    "feedback_t",
)


def join(parts: list[tuple[float | None, list[dict]]]) -> list[dict]:
    """Several run logs (each on its own session clock) as one, in order.
    Each part is (when its request was sent, wall-clock seconds, or None;
    its events). A part's times move by its send time after the first
    part's; a part with no send time starts where the previous one ended.
    Totals and the first action are then read across the whole case."""
    out: list[dict] = []
    base = next((w for w, _ in parts if w is not None), None)
    end = 0.0
    for wall, events in parts:
        shift = (wall - base) if wall is not None and base is not None else end
        for ev in events:
            moved = dict(ev)
            for k in TIME_FIELDS:
                if isinstance(moved.get(k), (int, float)):
                    moved[k] = moved[k] + shift
            out.append(moved)
            end = max(end, moved.get("t") or 0.0)
    return out


def parse_file(path: Path | str) -> dict:
    return parse(read_jsonl(Path(path).read_text(encoding="utf-8")))


def percentile(values: list[float], q: float) -> float | None:
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    if len(xs) == 1:
        return round(xs[0], 1)
    k = (len(xs) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)
