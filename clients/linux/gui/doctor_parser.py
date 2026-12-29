"""Structured parser for `freefall doctor` output (pure Python stdlib).

Converts raw `freefall doctor` terminal lines into typed rows with merged
wrapped continuations and accurate status classification so the Linux GUI can
render genuine failures, warnings, healthy checks, and unused optional items
distinctly without truncating output.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

STATUS_OK = "ok"
STATUS_FAIL = "fail"
STATUS_WARN = "warn"
STATUS_OPTIONAL = "optional"
STATUS_INFO = "info"

_BANNER_RE = re.compile(r"^freefall\s+\S+\s+doctor\b", re.IGNORECASE)
_FIX_HEADER_RE = re.compile(r"^To fix(?:\s*\((\d+)\))?:\s*$", re.IGNORECASE)
_FIX_ITEM_RE = re.compile(r"^\s*(\d+)\.\s+(.*)$")
_PERM_ROW_RE = re.compile(
    r"^\s{1,6}([A-Za-z][A-Za-z0-9 _/-]{1,32}?)\s+(ok|optional|MISSING|DENIED|limited|not determined|error|fail(?:ed)?|warn(?:ing)?)\b\s*(.*)$",
    re.IGNORECASE,
)
_KV_ROW_RE = re.compile(r"^\s{1,4}([a-z][a-z0-9_-]*)\s{2,}(.+)$")
_AGENT_CLI_RE = re.compile(r"^\s{1,2}([A-Za-z0-9][A-Za-z0-9 _.()-]*?):\s*(.+)$")
_EXPLICIT_FAIL_RE = re.compile(r"\bFAIL:")
_ALERT_PREFIX_RE = re.compile(r"^(?:WARNING|WARN|ERROR|FAIL):", re.IGNORECASE)
_FAIL_PREFIX_RE = re.compile(r"^(?:ERROR|FAIL):", re.IGNORECASE)
_WARN_PREFIX_RE = re.compile(r"^(?:WARNING|WARN):", re.IGNORECASE)
_WARN_WORD_RE = re.compile(r"\b(?:warn|warning)\b", re.IGNORECASE)
_NOTE_PREFIX_RE = re.compile(r"^Note:\s*", re.IGNORECASE)
_DISPLAY_ROW_RE = re.compile(r"^\s{1,4}(?:id\s+\d+\b|cursor at\b|Live screen capture\b)", re.IGNORECASE)


@dataclass(frozen=True)
class DoctorItem:
    """One logical row extracted from `freefall doctor` output."""

    section: str
    label: str
    detail: str
    status: str  # "ok" | "fail" | "warn" | "optional" | "info"
    raw: str


@dataclass(frozen=True)
class DoctorReport:
    """Structured summary of a complete `freefall doctor` run."""

    items: list[DoctorItem]
    ok_count: int
    warn_count: int
    fail_count: int
    optional_count: int
    summary: str
    fix_items: list[str]
    passed: bool


def _clean_line(line: str) -> str:
    return line.rstrip("\r\n")


def _join_wrapped(prev: str, cont: str) -> str:
    left = prev.rstrip()
    right = cont.strip()
    if not left:
        return right
    if not right:
        return left
    return f"{left} {right}"


def _classify_permission(status_token: str, detail: str) -> str:
    tok = status_token.strip().lower()
    if tok == "ok":
        return STATUS_OK
    if tok == "optional":
        return STATUS_OPTIONAL
    if tok == "limited":
        return STATUS_WARN
    if tok in ("missing", "denied", "error", "fail", "failed"):
        return STATUS_FAIL
    if tok in ("warn", "warning"):
        return STATUS_WARN
    low = detail.lower()
    if "fail" in low or "error" in low or "missing" in low:
        return STATUS_FAIL
    return STATUS_INFO


def _classify_provider_key(detail: str) -> str:
    low = detail.lower()
    if _EXPLICIT_FAIL_RE.search(detail):
        return STATUS_FAIL
    if "found in $" in low:
        return STATUS_OK
    if low.startswith("missing"):
        return STATUS_OPTIONAL
    if _WARN_WORD_RE.search(detail):
        return STATUS_WARN
    return STATUS_INFO


def _classify_local_server(detail: str) -> str:
    low = detail.lower()
    if _EXPLICIT_FAIL_RE.search(detail):
        return STATUS_FAIL
    if "not running" in low or "not reachable" in low or "no models" in low:
        return STATUS_OPTIONAL
    if "running" in low or "answers" in low or re.search(r"\bok\b", low):
        return STATUS_OK
    if _WARN_WORD_RE.search(detail):
        return STATUS_WARN
    if "error" in low:
        return STATUS_WARN
    return STATUS_INFO


def _classify_selected_line(text: str) -> tuple[str, str, str]:
    if text.startswith("Selected model:"):
        label = "Selected model"
        detail = text[len("Selected model:") :].strip()
    elif text.startswith("Freefall.app uses"):
        label = "Freefall.app"
        detail = text[len("Freefall.app") :].strip()
    else:
        label = "Configured"
        detail = text
    low = detail.lower()
    if _EXPLICIT_FAIL_RE.search(text) or "is not set" in low or "no " in low and "is saved" in low:
        return label, detail, STATUS_FAIL
    if "needs no key" in low or "is available here" in low or "is saved in the keychain" in low:
        return label, detail, STATUS_OK
    if "could not check" in low or _WARN_WORD_RE.search(detail):
        return label, detail, STATUS_WARN
    return label, detail, STATUS_INFO


def _classify_brain_line(detail: str) -> str:
    low = detail.lower()
    if _EXPLICIT_FAIL_RE.search(detail):
        return STATUS_FAIL
    if "stopped" in low or "not running" in low:
        return STATUS_OK
    if "running" in low:
        return STATUS_WARN
    return STATUS_INFO


def _classify_pointer_line(detail: str) -> str:
    low = detail.lower()
    if low.startswith("off") or "(optional:" in low:
        return STATUS_OPTIONAL
    if "misconfigured:" in low or "not reachable:" in low or _EXPLICIT_FAIL_RE.search(detail):
        return STATUS_FAIL
    if _WARN_WORD_RE.search(detail):
        return STATUS_WARN
    if re.search(r"\bok\b", low):
        return STATUS_OK
    return STATUS_INFO


def _classify_voice_line(detail: str) -> str:
    low = detail.lower()
    if (
        _EXPLICIT_FAIL_RE.search(detail)
        or "key missing" in low
        or "not ready" in low
        or "refused" in low
        or "not answering" in low
    ):
        return STATUS_FAIL
    if low.startswith("off (") or low == "off":
        return STATUS_OPTIONAL
    if _WARN_WORD_RE.search(detail):
        return STATUS_WARN
    if "scripted" in low or "ready" in low or "answers" in low or "sent to " in low:
        return STATUS_OK
    return STATUS_INFO


def _classify_chatgpt_line(detail: str) -> str:
    low = detail.lower()
    selected = "; selected" in low
    if "signed in with chatgpt" in low:
        return STATUS_OK
    if "skipped" in low:
        return STATUS_WARN if selected else STATUS_OPTIONAL
    if "not found" in low or "(optional:" in low:
        return STATUS_FAIL if selected else STATUS_OPTIONAL
    if "not signed in" in low or "sign-in state unknown" in low:
        return STATUS_FAIL if selected else STATUS_OPTIONAL
    if "signed in with an api key" in low:
        return STATUS_INFO
    if _WARN_WORD_RE.search(detail):
        return STATUS_WARN
    return STATUS_INFO


def _classify_agent_cli(label: str, detail: str) -> str:
    low = detail.lower()
    if _EXPLICIT_FAIL_RE.search(detail):
        return STATUS_FAIL
    if "not found" in low or "not signed in" in low or "signed out" in low or "missing" in low:
        return STATUS_OPTIONAL
    if label.lower() == "agy" or "(agy)" in label.lower():
        return STATUS_INFO
    if "signed in" in low:
        return STATUS_INFO
    if _WARN_WORD_RE.search(detail):
        return STATUS_WARN
    return STATUS_INFO


def _classify_data_folder(detail: str) -> str:
    low = detail.lower()
    if _EXPLICIT_FAIL_RE.search(detail) or "not writable" in low:
        return STATUS_FAIL
    if "private" in low and "writable" in low:
        return STATUS_OK
    if _WARN_WORD_RE.search(detail) or "world" in low or "group" in low or "open" in low:
        return STATUS_WARN
    return STATUS_INFO


def _group_logical_entries(lines: list[str]) -> list[tuple[str, str, str]]:
    """Group raw terminal lines into (section, kind, merged_text) entries.

    `kind` is a hint describing how to parse the entry (`banner`, `permission`,
    `provider_key`, `local_server`, `data_folder`, `data_store`, `display`,
    `configured`, `selected`, `brain`, `ping`, `pointer`, `voice`, `chatgpt`,
    `agent_cli`, `fix`, `note`, `all_good`, `raw`).
    """
    entries: list[tuple[str, str, str]] = []
    section = "Overview"
    pending_section_header = False

    def append_to_last(text: str) -> None:
        sec, kind, prev = entries[-1]
        entries[-1] = (sec, kind, _join_wrapped(prev, text))

    for raw_line in lines:
        line = _clean_line(raw_line)
        stripped = line.strip()
        if not stripped:
            continue

        lead = len(line) - len(line.lstrip(" \t"))
        has_indent = lead > 0

        # Explicit top-level section headers and standalone entries
        if not has_indent:
            if _BANNER_RE.match(stripped):
                section = "Overview"
                pending_section_header = False
                entries.append((section, "banner", stripped))
                continue
            if _ALERT_PREFIX_RE.match(stripped):
                pending_section_header = False
                entries.append((section, "raw", stripped))
                continue
            if (
                stripped.startswith("Permissions of ")
                or stripped.startswith("Permissions (")
                or stripped.startswith("Permissions:")
                or (stripped.startswith("Permissions") and not stripped.endswith(":"))
            ):
                section = "Permissions"
                pending_section_header = not stripped.endswith(":")
                continue
            if stripped.startswith("Displays:"):
                section = "Displays"
                pending_section_header = False
                rest = stripped[len("Displays:") :].strip()
                if rest:
                    entries.append((section, "display", rest))
                continue
            if stripped.startswith("Provider keys"):
                section = "Provider keys"
                pending_section_header = not stripped.endswith(":")
                continue
            if stripped.startswith("Local OpenAI-compatible servers:") or stripped.startswith("Local servers:"):
                section = "Local servers"
                pending_section_header = False
                continue
            if stripped.startswith("Data folder:"):
                section = "Data folder"
                pending_section_header = False
                entries.append((section, "data_folder", stripped))
                continue
            if stripped.startswith("Configured:"):
                section = "Configured"
                pending_section_header = False
                entries.append((section, "configured", stripped))
                continue
            if stripped.startswith("Selected model:") or stripped.startswith("Freefall.app uses"):
                section = "Configured"
                pending_section_header = False
                entries.append((section, "selected", stripped))
                continue
            if stripped.startswith("Brain on "):
                section = "Local servers"
                pending_section_header = False
                entries.append((section, "brain", stripped))
                continue
            if stripped.startswith("Ping ("):
                section = "Ping"
                pending_section_header = not stripped.endswith(":")
                continue
            if stripped.startswith("Pointer lane:"):
                section = "Configured"
                pending_section_header = False
                entries.append((section, "pointer", stripped))
                continue
            if stripped.startswith("Voice (speech-to-text):") or stripped.startswith("Voice:"):
                section = "Voice"
                pending_section_header = False
                entries.append((section, "voice", stripped))
                continue
            if stripped.startswith("ChatGPT plan:"):
                section = "Configured"
                pending_section_header = False
                entries.append((section, "chatgpt", stripped))
                continue
            if (
                stripped.startswith("Agent CLIs signed in")
                or stripped.startswith("Agent CLIs:")
                or stripped.startswith("Agent CLIs (")
            ):
                section = "Agent CLIs"
                pending_section_header = not stripped.endswith(":")
                continue
            if _FIX_HEADER_RE.match(stripped):
                section = "To fix"
                pending_section_header = False
                continue
            if stripped.startswith("Note:") or stripped.startswith("Note ("):
                section = "Notes"
                pending_section_header = False
                entries.append((section, "note", stripped))
                continue
            if stripped.startswith("All good."):
                section = "Summary"
                pending_section_header = False
                entries.append((section, "all_good", stripped))
                continue
            if _EXPLICIT_FAIL_RE.search(stripped):
                pending_section_header = False
                entries.append((section, "raw", stripped))
                continue
            if pending_section_header:
                # Consume wrapped continuation of a section header (e.g. "freefall run here):")
                # without attaching it to the preceding item (such as the Overview banner).
                pending_section_header = not stripped.endswith(":")
                continue

            # Unindented line that does not start any known header/entry:
            # merge as a wrapped continuation token (e.g. hard-wrapped terminal output).
            if entries:
                append_to_last(stripped)
            else:
                entries.append((section, "raw", stripped))
            continue

        # Any indented line ends a pending wrapped section header.
        pending_section_header = False

        # Indented lines depend on the active section.
        if section == "To fix":
            m = _FIX_ITEM_RE.match(line)
            if m:
                entries.append((section, "fix", m.group(2).strip()))
            elif entries and entries[-1][1] == "fix":
                append_to_last(stripped)
            else:
                entries.append((section, "fix", stripped))
            continue

        if section == "Permissions":
            if lead <= 6 and _PERM_ROW_RE.match(line):
                entries.append((section, "permission", line))
            elif entries and entries[-1][1] == "permission":
                append_to_last(stripped)
            else:
                entries.append((section, "permission", line))
            continue

        if section == "Provider keys":
            if lead <= 4 and _KV_ROW_RE.match(line):
                entries.append((section, "provider_key", line))
            elif entries and entries[-1][1] == "provider_key":
                append_to_last(stripped)
            else:
                entries.append((section, "provider_key", line))
            continue

        if section == "Local servers":
            if entries and entries[-1][1] == "brain":
                append_to_last(stripped)
            elif lead <= 4 and _KV_ROW_RE.match(line):
                entries.append((section, "local_server", line))
            elif entries and entries[-1][1] == "local_server":
                append_to_last(stripped)
            else:
                entries.append((section, "local_server", line))
            continue

        if section == "Data folder":
            if lead >= 4 and entries and entries[-1][1] == "data_store":
                append_to_last(stripped)
            elif (
                lead <= 2
                and entries
                and entries[-1][1] == "data_folder"
                and not re.match(r"^\s{1,2}(?:nothing stored yet|\S+\s{2,})", line)
            ):
                append_to_last(stripped)
            else:
                entries.append((section, "data_store", stripped))
            continue

        if section == "Displays":
            if _DISPLAY_ROW_RE.match(line) or not (entries and entries[-1][0] == "Displays"):
                entries.append((section, "display", stripped))
            else:
                append_to_last(stripped)
            continue

        if section == "Agent CLIs":
            if lead <= 2 and _AGENT_CLI_RE.match(line):
                entries.append((section, "agent_cli", line))
            elif entries and entries[-1][1] == "agent_cli":
                append_to_last(stripped)
            else:
                entries.append((section, "agent_cli", line))
            continue

        if section == "Ping":
            if lead <= 4 and _KV_ROW_RE.match(line):
                entries.append((section, "ping", line))
            elif entries and entries[-1][1] == "ping":
                append_to_last(stripped)
            else:
                entries.append((section, "ping", line))
            continue

        # Single-item top-level sections wrap with leading spaces (`rest="  "`).
        if (
            entries
            and entries[-1][0] == section
            and entries[-1][1]
            in {
                "configured",
                "selected",
                "pointer",
                "voice",
                "chatgpt",
                "note",
                "all_good",
                "banner",
                "raw",
            }
        ):
            append_to_last(stripped)
        else:
            entries.append((section, "raw", stripped))

    return entries


def _build_item(section: str, kind: str, text: str) -> DoctorItem:
    raw = text.strip()

    if kind == "banner":
        return DoctorItem(section, raw, "", STATUS_INFO, raw)

    if kind == "permission":
        m = _PERM_ROW_RE.match(text)
        if m:
            label = m.group(1).strip()
            status_tok = m.group(2).strip()
            detail = m.group(3).strip()
            status = _classify_permission(status_tok, detail)
            shown_detail = detail if status == STATUS_OK else (f"{status_tok}: {detail}" if detail else status_tok)
            return DoctorItem(section, label, shown_detail, status, raw)
        low = raw.lower()
        status = STATUS_FAIL if ("missing" in low or "fail" in low or "error" in low) else STATUS_INFO
        return DoctorItem(section, "Permission", raw, status, raw)

    if kind == "provider_key":
        m = _KV_ROW_RE.match(text)
        if m:
            label, detail = m.group(1).strip(), m.group(2).strip()
            return DoctorItem(section, label, detail, _classify_provider_key(detail), raw)
        return DoctorItem(section, raw, "", _classify_provider_key(raw), raw)

    if kind == "local_server":
        m = _KV_ROW_RE.match(text)
        if m:
            label, detail = m.group(1).strip(), m.group(2).strip()
            return DoctorItem(section, label, detail, _classify_local_server(detail), raw)
        return DoctorItem(section, raw, "", _classify_local_server(raw), raw)

    if kind == "brain":
        label, sep, detail = raw.partition(":")
        # Brain line looks like "Brain on 127.0.0.1:8765: not running (...)"
        m = re.match(r"^(Brain on [^:]+:\d+):\s*(.*)$", raw)
        if m:
            label, detail = m.group(1).strip(), m.group(2).strip()
        elif sep:
            label, detail = label.strip(), detail.strip()
        else:
            label, detail = "Brain", raw
        return DoctorItem(section, label, detail, _classify_brain_line(detail), raw)

    if kind == "data_folder":
        _, sep, detail = raw.partition(":")
        detail = detail.strip() if sep else raw
        return DoctorItem(section, "Data folder", detail, _classify_data_folder(detail), raw)

    if kind == "data_store":
        m = re.match(r"^(\S+)\s{2,}(\S+(?:\s+[KMGT]?B)?)\s{2,}(.+)$", raw)
        if m:
            label = m.group(1)
            detail = f"{m.group(2)} — {m.group(3)}"
        else:
            label = "Store"
            detail = raw
        status = STATUS_WARN if _WARN_WORD_RE.search(detail) else STATUS_INFO
        return DoctorItem(section, label, detail, status, raw)

    if kind == "display":
        low = raw.lower()
        if "error" in low or _EXPLICIT_FAIL_RE.search(raw):
            status = STATUS_FAIL
        else:
            status = STATUS_INFO
        return DoctorItem(section, "Displays", raw, status, raw)

    if kind == "configured":
        _, sep, detail = raw.partition(":")
        detail = detail.strip() if sep else raw
        return DoctorItem(section, "Configured", detail, STATUS_INFO, raw)

    if kind == "selected":
        label, detail, status = _classify_selected_line(raw)
        return DoctorItem(section, label, detail, status, raw)

    if kind == "pointer":
        _, sep, detail = raw.partition(":")
        detail = detail.strip() if sep else raw
        return DoctorItem(section, "Pointer lane", detail, _classify_pointer_line(detail), raw)

    if kind == "voice":
        label, sep, detail = raw.partition(":")
        label = label.strip() if sep else "Voice"
        detail = detail.strip() if sep else raw
        return DoctorItem(section, label, detail, _classify_voice_line(detail), raw)

    if kind == "chatgpt":
        _, sep, detail = raw.partition(":")
        detail = detail.strip() if sep else raw
        return DoctorItem(section, "ChatGPT plan", detail, _classify_chatgpt_line(detail), raw)

    if kind == "agent_cli":
        m = _AGENT_CLI_RE.match(text)
        if m:
            label, detail = m.group(1).strip(), m.group(2).strip()
            return DoctorItem(section, label, detail, _classify_agent_cli(label, detail), raw)
        return DoctorItem(section, raw, "", STATUS_INFO, raw)

    if kind == "ping":
        m = _KV_ROW_RE.match(text)
        if m:
            label, detail = m.group(1).strip(), m.group(2).strip()
            low = detail.lower()
            status = STATUS_FAIL if ("fail" in low or "error" in low) else STATUS_OK
            return DoctorItem(section, label, detail, status, raw)
        return DoctorItem(section, "Ping", raw, STATUS_INFO, raw)

    if kind == "fix":
        return DoctorItem(section, "To fix", raw, STATUS_FAIL, raw)

    if kind == "note":
        detail = _NOTE_PREFIX_RE.sub("", raw)
        return DoctorItem(section, "Note", detail, STATUS_INFO, raw)

    if kind == "all_good":
        return DoctorItem(section, "Status", raw, STATUS_OK, raw)

    if _FAIL_PREFIX_RE.match(raw) or _EXPLICIT_FAIL_RE.search(raw):
        return DoctorItem(section, section, raw, STATUS_FAIL, raw)
    if _WARN_PREFIX_RE.match(raw) or _WARN_WORD_RE.search(raw):
        return DoctorItem(section, section, raw, STATUS_WARN, raw)
    return DoctorItem(section, section, raw, STATUS_INFO, raw)


def _format_summary(ok_count: int, warn_count: int, fail_count: int, exit_code: int) -> str:
    if fail_count > 0:
        noun = "issue needs" if fail_count == 1 else "issues need"
        return f"{fail_count} {noun} attention"
    if exit_code != 0:
        return f"Doctor exited with code {exit_code}"
    check_noun = "check" if ok_count == 1 else "checks"
    if warn_count > 0:
        warn_noun = "warning" if warn_count == 1 else "warnings"
        return f"System ready ({warn_count} {warn_noun}) — {ok_count} {check_noun} passed"
    return f"System ready — {ok_count} {check_noun} passed"


def parse_doctor_output(lines: list[str], exit_code: int = 0) -> DoctorReport:
    """Parse raw `freefall doctor` output lines into a structured `DoctorReport`."""
    entries = _group_logical_entries(lines)
    items: list[DoctorItem] = []
    fix_items: list[str] = []

    for section, kind, text in entries:
        item = _build_item(section, kind, text)
        items.append(item)
        if kind == "fix" and item.detail:
            fix_items.append(item.detail)

    ok_count = sum(1 for item in items if item.status == STATUS_OK)
    warn_count = sum(1 for item in items if item.status == STATUS_WARN)
    fail_count = sum(1 for item in items if item.status == STATUS_FAIL)
    optional_count = sum(1 for item in items if item.status == STATUS_OPTIONAL)
    passed = exit_code == 0 and fail_count == 0
    summary = _format_summary(ok_count, warn_count, fail_count, exit_code)

    return DoctorReport(
        items=items,
        ok_count=ok_count,
        warn_count=warn_count,
        fail_count=fail_count,
        optional_count=optional_count,
        summary=summary,
        fix_items=fix_items,
        passed=passed,
    )
