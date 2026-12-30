"""Local-only JSONL log of timings and events. Nothing ever leaves the machine.

One file per session under `runs/`. Each line is a JSON object with `t`
(session seconds), `type` and fields. Frames are not stored, only their
sizes and timestamps. Typed text is never stored: every string goes through
typed_text.scrub, which keeps only its length and a kind
(`[typed 12 chars: password]`). The logs still hold what you asked, what the
model said and the names of what it acted on, so they stay owner-only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from codecs import BOM_UTF8
from collections.abc import Iterator
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from .clock import SessionClock
from .redact import redact_value
from .typed_text import scrub, scrub_obj
from .private_dir import make_private_dir


class Telemetry:
    def __init__(self, runs_dir: str | Path, clock: SessionClock, session_id: str | None = None, enabled: bool = True):
        self.clock = clock
        self.session_id = session_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.enabled = enabled
        self.path: Path | None = None
        self._fh = None
        if enabled:
            d = Path(runs_dir)
            # Requests and model replies land here: a new runs dir and every log are owner-only.
            # An existing dir keeps the mode its owner gave it.
            make_private_dir(d)
            self.path = d / f"{self.session_id}.jsonl"
            fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            self._fh = os.fdopen(fd, "a", encoding="utf-8")

    def event(self, type_: str, **fields: Any) -> None:
        if not self._fh:
            return
        rec = {"t": round(self.clock.now(), 4), "type": type_, **scrub_obj(fields)}
        # default: an object (a parsed line) is written as its scrubbed str().
        # Backstop: no key reaches runs/, whatever a caller put in any field.
        # Each string is scrubbed (round-tripped through JSON first, so objects
        # are covered), and the line stays valid JSON.
        rec = redact_value(json.loads(json.dumps(rec, default=lambda o: scrub(str(o)))))
        self._fh.write(json.dumps(rec) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


class RunRecordError(ValueError):
    def __init__(self, line: int, message: str, *, unterminated: bool = False) -> None:
        super().__init__(f"line {line}: {message}")
        self.unterminated = unterminated


def iter_run(path: str | Path) -> Iterator[dict[str, Any]]:
    """Read events in order, identifying a possibly interrupted final write."""
    path = Path(path)
    if path.exists() and not path.is_file():
        # A device such as /dev/zero, or a FIFO: reading it never ends, so it
        # is not a run log. Reported like any other unreadable record.
        raise RunRecordError(0, "not a regular file")
    with path.open("rb") as fh:
        for lineno, row in enumerate(fh, 1):
            # Windows PowerShell may prepend a BOM to the file, never to each record.
            if lineno == 1:
                row = row.removeprefix(BOM_UTF8)
            if not row.strip():
                continue
            unterminated = not row.endswith(b"\n")
            # Decode each record separately so a partial UTF-8 sequence at EOF
            # does not prevent earlier records from being read.
            try:
                line = row.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RunRecordError(
                    lineno,
                    "invalid UTF-8",
                    unterminated=unterminated and exc.reason == "unexpected end of data",
                ) from None
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                raise RunRecordError(lineno, "invalid JSON record", unterminated=unterminated) from None
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise RunRecordError(lineno, "expected an event object with a string type")
            yield record


def read_run(path: str | Path) -> list[dict[str, Any]]:
    return list(iter_run(path))


VISUAL_RING_MAX_SESSIONS = 5
VISUAL_RING_MAX_BYTES = 25 * 1024 * 1024
VISUAL_RING_PROMPT_SUMMARY_CHARS = 500
VISUAL_RING_DROP_REASONS = frozenset({"stale", "repeat", "interrupted", "batch_barrier_skipped", "rejected"})
_SESSION_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TURN_FILE_RE = re.compile(r"^turn_(\d+)_(?:input\.jpg|annotated\.jpg|meta\.json)$")


def default_visual_ring_dir() -> Path:
    """Return the default XDG data directory for local visual ring-buffer runs."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "freefall" / "last_runs"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_session_id(session_id: str | None) -> str:
    raw = (session_id or "").strip()
    cleaned = _SESSION_ID_SAFE_RE.sub("_", raw).strip("._-")
    if cleaned:
        return cleaned[:128]
    return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]


def _ensure_ring_dir(path: Path) -> None:
    """Create `path` and ensure owner-only 0o700 permissions on POSIX."""
    make_private_dir(path)
    if os.name != "nt" and path.is_dir() and not path.is_symlink():
        try:
            if path.stat().st_uid == os.getuid():
                os.chmod(path, 0o700)
        except OSError:
            pass  # why: chmod is best-effort if the directory lives on a filesystem that rejects mode changes


def _write_private_bytes(path: Path, payload: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass  # why: chmod after open guarantees 0o600 even under a permissive umask


def _redact_obj(value: Any) -> Any:
    """Scrub typed values and redact secrets while keeping valid JSON structure."""
    scrubbed = scrub_obj(value)
    return redact_value(json.loads(json.dumps(scrubbed, default=lambda o: scrub(str(o)))))


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, n)


def _normalize_tokens(tokens: dict[str, Any] | None = None, timing: Any = None) -> dict[str, int]:
    inp = 0
    out = 0
    reas = 0
    explicit_total: int | None = None
    if timing is not None:
        inp = _nonneg_int(getattr(timing, "input_tokens", None))
        out = _nonneg_int(getattr(timing, "output_tokens", None))
        reas = _nonneg_int(getattr(timing, "reasoning_tokens", None))
    if isinstance(tokens, dict):
        if "input" in tokens and tokens["input"] is not None:
            inp = _nonneg_int(tokens["input"])
        if "output" in tokens and tokens["output"] is not None:
            out = _nonneg_int(tokens["output"])
        if "reasoning" in tokens and tokens["reasoning"] is not None:
            reas = _nonneg_int(tokens["reasoning"])
        if "total" in tokens and tokens["total"] is not None:
            explicit_total = _nonneg_int(tokens["total"])
    total = explicit_total if (explicit_total is not None and explicit_total > 0) else (inp + out + reas)
    return {"input": inp, "output": out, "reasoning": reas, "total": total}


def extract_visual_action(cmd: Any) -> dict[str, Any]:
    """Extract a structured action dict (including x/y when spatial) from a Command."""
    verb = str(getattr(cmd, "verb", "") or "")
    raw = str(getattr(cmd, "raw", "") or "")
    args = getattr(cmd, "args", None) or {}
    entry: dict[str, Any] = {"verb": verb, "raw": raw}
    el = args.get("element")
    if isinstance(el, dict) and all(isinstance(el.get(k), (int, float)) for k in ("x", "y", "w", "h")):
        entry["x"] = int(round(el["x"] + el["w"] / 2))
        entry["y"] = int(round(el["y"] + el["h"] / 2))
    elif isinstance(args.get("x"), (int, float)) and isinstance(args.get("y"), (int, float)):
        entry["x"] = int(round(args["x"]))
        entry["y"] = int(round(args["y"]))
    elif isinstance(args.get("x1"), (int, float)) and isinstance(args.get("y1"), (int, float)):
        entry["x"] = int(round(args["x1"]))
        entry["y"] = int(round(args["y1"]))
        if isinstance(args.get("x2"), (int, float)) and isinstance(args.get("y2"), (int, float)):
            entry["x2"] = int(round(args["x2"]))
            entry["y2"] = int(round(args["y2"]))
    return entry


def _has_xy(action: dict[str, Any]) -> bool:
    x, y = action.get("x"), action.get("y")
    return (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and isinstance(y, (int, float))
        and not isinstance(y, bool)
    )


def _action_label(action: dict[str, Any]) -> str:
    verb = str(action.get("verb") or "action")
    target = action.get("target")
    target_str = " ".join(str(target).split()).strip() if isinstance(target, str) else ""
    if _has_xy(action):
        base = f"{verb} ({int(round(action['x']))}, {int(round(action['y']))})"
        if target_str:
            return f'"{target_str}" -> {base}'
        return base
    if target_str:
        return f'"{target_str}" -> {verb}'
    return verb


def _annotate_frame(jpeg_bytes: bytes, actions: list[dict[str, Any]], status: str = "ok") -> bytes:
    """Composite red target crosshairs/circles (or a status badge) onto a JPEG frame.

    Uses PIL.Image.alpha_composite only (never ImageMath).
    """
    from PIL import Image, ImageDraw, ImageFont

    try:
        base = Image.open(BytesIO(jpeg_bytes)).convert("RGBA")
    except (OSError, ValueError):
        return jpeg_bytes
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()
    spatial = [a for a in actions if _has_xy(a)]

    if spatial:
        radius = 16
        arm = radius + 8
        for action in spatial:
            cx = int(round(action["x"]))
            cy = int(round(action["y"]))
            draw.ellipse(
                (cx - radius, cy - radius, cx + radius, cy + radius),
                fill=(255, 32, 32, 72),
                outline=(255, 0, 0, 235),
                width=3,
            )
            draw.line((cx - arm, cy, cx + arm, cy), fill=(255, 0, 0, 245), width=2)
            draw.line((cx, cy - arm, cx, cy + arm), fill=(255, 0, 0, 245), width=2)
            draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=(255, 0, 0, 255))

            label = _action_label(action)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            lx = cx + radius + 6
            ly = cy - radius - 4
            if lx + tw + 10 > w:
                lx = max(4, cx - radius - tw - 16)
            if ly < 4:
                ly = min(max(4, h - th - 10), cy + radius + 6)
            draw.rectangle(
                (lx, ly, lx + tw + 8, ly + th + 6),
                fill=(16, 16, 16, 210),
                outline=(255, 48, 48, 230),
                width=1,
            )
            draw.text((lx + 4, ly + 3), label, fill=(255, 255, 255, 255), font=font)
    else:
        verbs = ", ".join(dict.fromkeys(str(a.get("verb") or "action") for a in actions)) if actions else "none"
        label = f"{verbs} | {status}"
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        border = (255, 64, 64, 235) if status != "ok" else (64, 160, 255, 235)
        x0, y0 = 10, 10
        draw.rectangle(
            (x0, y0, x0 + tw + 12, y0 + th + 8),
            fill=(18, 22, 30, 220),
            outline=border,
            width=2,
        )
        draw.text((x0 + 6, y0 + 4), label, fill=(255, 255, 255, 255), font=font)

    composited = Image.alpha_composite(base, overlay).convert("RGB")
    buf = BytesIO()
    composited.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _dir_size_and_mtime(path: Path) -> tuple[int, int]:
    total = 0
    latest_mtime = 0
    try:
        latest_mtime = path.stat().st_mtime_ns
    except OSError:
        return 0, 0
    for child in path.rglob("*"):
        if child.is_symlink():
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        if child.is_file():
            total += st.st_size
        if st.st_mtime_ns > latest_mtime:
            latest_mtime = st.st_mtime_ns
    return total, latest_mtime


class VisualRingBuffer:
    """Local owner-only ring buffer of the last runs (images + redacted metadata)."""

    def __init__(
        self,
        root_dir: str | Path | None = None,
        *,
        session_id: str | None = None,
        max_sessions: int = VISUAL_RING_MAX_SESSIONS,
        max_bytes: int = VISUAL_RING_MAX_BYTES,
        model: str = "",
        task: str = "",
        scenario_id: str | None = None,
    ) -> None:
        self.root_dir = (
            Path(root_dir) if (root_dir is not None and str(root_dir).strip()) else default_visual_ring_dir()
        )
        self.session_id = _safe_session_id(session_id)
        self.session_dir = self.root_dir / self.session_id
        self.max_sessions = max(1, int(max_sessions))
        self.max_bytes = max(0, int(max_bytes))
        self.model = model
        self.task = task
        self.scenario_id = scenario_id
        self.started_at: str | None = None
        self._turns = 0
        self._total_latency_ms = 0.0
        self._tokens = {"input": 0, "output": 0, "reasoning": 0, "total": 0}
        self._used = False

    @property
    def used(self) -> bool:
        return self._used

    def _prepare_dirs(self) -> None:
        _ensure_ring_dir(self.root_dir)
        _ensure_ring_dir(self.session_dir)

    def _compact_summary(self, text: str) -> str:
        # why: redact before truncating so a secret cut across the cap cannot survive as a prefix.
        cleaned = " ".join(str(_redact_obj(text or "")).split())
        if len(cleaned) <= VISUAL_RING_PROMPT_SUMMARY_CHARS:
            return cleaned
        return cleaned[: VISUAL_RING_PROMPT_SUMMARY_CHARS - 1] + "…"

    def record_turn(
        self,
        *,
        turn: int,
        jpeg_bytes: bytes,
        width: int,
        height: int,
        seq: int = 0,
        task: str | None = None,
        model: str | None = None,
        status: str = "ok",
        prompt_summary: str = "",
        raw_response: str = "",
        actions: list[dict[str, Any]] | None = None,
        tokens: dict[str, Any] | None = None,
        timing: Any = None,
        latency_ms: float = 0.0,
        planner_ms: float | None = None,
        grounder_ms: float | None = None,
        grounding_mode: str | None = None,
        grounder_target: str | None = None,
        grounder_fallback: str | None = None,
        changed_rect: list[int] | tuple[int, ...] | None = None,
        drop_reasons: list[dict[str, Any]] | None = None,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        ts = timestamp or _utc_now_iso()
        if self.started_at is None:
            self.started_at = ts
        if task is not None:
            self.task = task
        if model is not None:
            self.model = model
        self._used = True
        self._prepare_dirs()

        turn_num = max(0, int(turn))
        prefix = f"turn_{turn_num:02d}"
        norm_actions: list[dict[str, Any]] = []
        for item in actions or []:
            if not isinstance(item, dict):
                continue
            entry: dict[str, Any] = {
                "verb": str(item.get("verb") or ""),
                "raw": str(item.get("raw") or ""),
            }
            if _has_xy(item):
                entry["x"] = int(round(item["x"]))
                entry["y"] = int(round(item["y"]))
            target = item.get("target")
            if isinstance(target, str) and target.strip():
                # why: redact before truncating so secrets split at the cap never leak as a prefix.
                cleaned_target = " ".join(str(_redact_obj(target)).split())
                if cleaned_target:
                    entry["target"] = cleaned_target[:64]
            norm_actions.append(entry)

        norm_drops: list[dict[str, Any]] = []
        for drop in drop_reasons or []:
            if not isinstance(drop, dict):
                continue
            reason = str(drop.get("reason") or "rejected")
            if reason not in VISUAL_RING_DROP_REASONS:
                reason = "rejected"
            norm_drops.append({"raw": str(drop.get("raw") or ""), "reason": reason})

        tok = _normalize_tokens(tokens=tokens, timing=timing)
        lat = round(max(0.0, float(latency_ms)), 1)
        rect_out = list(changed_rect) if changed_rect is not None else None

        input_path = self.session_dir / f"{prefix}_input.jpg"
        annotated_path = self.session_dir / f"{prefix}_annotated.jpg"
        meta_path = self.session_dir / f"{prefix}_meta.json"

        _write_private_bytes(input_path, bytes(jpeg_bytes))
        annotated_bytes = _annotate_frame(bytes(jpeg_bytes), norm_actions, status=status)
        _write_private_bytes(annotated_path, annotated_bytes)

        meta: dict[str, Any] = {
            "session_id": self.session_id,
            "task": self.task,
            "turn": turn_num,
            "timestamp": ts,
            "model": self.model,
            "status": str(status),
            "prompt_summary": self._compact_summary(prompt_summary),
            "raw_response": raw_response,
            "actions": norm_actions,
            "tokens": tok,
            "latency_ms": lat,
            "changed_rect": rect_out,
            "drop_reasons": norm_drops,
            "frame": {"width": int(width), "height": int(height), "seq": int(seq)},
        }
        if planner_ms is not None and not isinstance(planner_ms, bool):
            meta["planner_ms"] = round(max(0.0, float(planner_ms)), 1)
        if grounder_ms is not None and not isinstance(grounder_ms, bool):
            meta["grounder_ms"] = round(max(0.0, float(grounder_ms)), 1)
        if isinstance(grounding_mode, str) and grounding_mode.strip():
            meta["grounding_mode"] = grounding_mode.strip()
        if isinstance(grounder_target, str) and grounder_target.strip():
            meta["grounder_target"] = " ".join(grounder_target.split())[:160]
        if isinstance(grounder_fallback, str) and grounder_fallback.strip():
            meta["grounder_fallback"] = grounder_fallback.strip()[:80]
        meta = _redact_obj(meta)
        _write_private_bytes(meta_path, json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8"))

        self._turns = max(self._turns + 1, turn_num)
        self._total_latency_ms += lat
        for k in ("input", "output", "reasoning", "total"):
            self._tokens[k] += tok[k]
        self._enforce_retention()
        return meta

    def finish_session(
        self,
        *,
        status: str = "done",
        success: bool | None = None,
        task: str | None = None,
        scenario_id: str | None = None,
        model: str | None = None,
        turns: int | None = None,
        total_latency_ms: float | None = None,
        tokens: dict[str, Any] | None = None,
        ended_at: str | None = None,
    ) -> dict[str, Any]:
        ts = ended_at or _utc_now_iso()
        if self.started_at is None:
            self.started_at = ts
        if task is not None:
            self.task = task
        if scenario_id is not None:
            self.scenario_id = scenario_id
        if model is not None:
            self.model = model
        self._used = True
        self._prepare_dirs()

        ok = (status == "done") if success is None else bool(success)
        tok = _normalize_tokens(tokens=tokens) if tokens is not None else dict(self._tokens)
        total_lat = round(max(0.0, float(self._total_latency_ms if total_latency_ms is None else total_latency_ms)), 1)
        meta: dict[str, Any] = {
            "session_id": self.session_id,
            "task": self.task,
            "scenario_id": self.scenario_id,
            "model": self.model,
            "started_at": self.started_at,
            "ended_at": ts,
            "status": str(status),
            "success": ok,
            "turns": int(self._turns if turns is None else turns),
            "total_latency_ms": total_lat,
            "tokens": tok,
        }
        meta = _redact_obj(meta)
        meta_path = self.session_dir / "session_meta.json"
        _write_private_bytes(meta_path, json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8"))
        self._enforce_retention()
        return meta

    def _enforce_retention(self) -> None:
        if not self.root_dir.is_dir():
            return
        sessions: list[tuple[bool, int, str, Path, int]] = []
        total_bytes = 0
        for child in self.root_dir.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            size, mtime_ns = _dir_size_and_mtime(child)
            total_bytes += size
            sessions.append((child == self.session_dir, mtime_ns, child.name, child, size))
        sessions.sort(key=lambda item: (item[0], item[1], item[2]))

        while len(sessions) > self.max_sessions:
            _is_cur, _mtime, _name, victim, victim_size = sessions.pop(0)
            shutil.rmtree(victim, ignore_errors=True)
            total_bytes = max(0, total_bytes - victim_size)

        while total_bytes > self.max_bytes and len(sessions) > 1:
            _is_cur, _mtime, _name, victim, victim_size = sessions.pop(0)
            shutil.rmtree(victim, ignore_errors=True)
            total_bytes = max(0, total_bytes - victim_size)

        if total_bytes > self.max_bytes and self.session_dir.is_dir():
            turn_groups: dict[int, list[tuple[Path, int]]] = {}
            other_files: list[tuple[Path, int]] = []
            for f in sorted(self.session_dir.iterdir(), key=lambda p: p.name):
                if f.is_symlink() or not f.is_file():
                    continue
                try:
                    sz = f.stat().st_size
                except OSError:
                    continue
                m = _TURN_FILE_RE.match(f.name)
                if m:
                    turn_groups.setdefault(int(m.group(1)), []).append((f, sz))
                else:
                    other_files.append((f, sz))
            for turn_no in sorted(turn_groups):
                if total_bytes <= self.max_bytes:
                    break
                for f, sz in turn_groups[turn_no]:
                    try:
                        f.unlink()
                        total_bytes = max(0, total_bytes - sz)
                    except OSError:
                        pass
            for f, sz in other_files:
                if total_bytes <= self.max_bytes:
                    break
                try:
                    f.unlink()
                    total_bytes = max(0, total_bytes - sz)
                except OSError:
                    pass
