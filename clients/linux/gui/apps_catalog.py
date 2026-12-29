"""Installed desktop application catalog & /proc running-state matcher.

Pure Python standard library module so scanning, parsing, sorting, and filtering
can be tested without a display.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FIELD_CODE_RE = re.compile(r"^%[a-zA-Z]$")
_WRAPPER_FLAGS_WITH_VALUE: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "-C", "-S"}),
    "nice": frozenset({"-n"}),
    "ionice": frozenset({"-c", "-n", "-p", "-P", "-u"}),
    "taskset": frozenset({"-c", "-p"}),
}
_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh"})
_FREEFALL_IDS = frozenset({"ai.freefall.app"})
MAX_DESKTOP_BYTES = 256 * 1024


@dataclass(frozen=True)
class AppEntry:
    """Metadata for one installed XDG .desktop application."""

    desktop_id: str
    name: str
    localized_name: str
    generic_name: str
    exec_token: str
    icon_name: str
    keywords: str
    running: bool
    search_text: str

    @property
    def display_name(self) -> str:
        return self.localized_name or self.name


def _tokenize_exec(exec_line: str) -> list[str]:
    try:
        return shlex.split(exec_line)
    except ValueError:
        return exec_line.split()


def extract_exec_token(exec_line: str, *, _depth: int = 0) -> str:
    """Extract a clean executable/match token from a .desktop Exec= line."""
    if _depth > 3 or not exec_line or not exec_line.strip():
        return ""
    tokens = _tokenize_exec(exec_line.strip())
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if not tok or _FIELD_CODE_RE.match(tok):
            idx += 1
            continue
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = os.path.basename(tok)
        if base in _WRAPPER_FLAGS_WITH_VALUE:
            value_flags = _WRAPPER_FLAGS_WITH_VALUE[base]
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if flag in value_flags and idx < len(tokens):
                    idx += 1
            continue
        if base in ("gtk-launch", "exec"):
            idx += 1
            if base == "exec":
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "-a" and idx < len(tokens):
                        idx += 1
            continue
        if base in _SHELL_NAMES and idx + 2 < len(tokens) and tokens[idx + 1] in ("-c", "-lc"):
            return extract_exec_token(tokens[idx + 2], _depth=_depth + 1)
        if base == "flatpak" and idx + 1 < len(tokens) and tokens[idx + 1] == "run":
            idx += 2
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            if idx < len(tokens):
                app_id = tokens[idx].strip()
                if "." in app_id:
                    return app_id.rsplit(".", 1)[-1].lower()
                return os.path.basename(app_id)
            return ""
        return base
    return ""


def running_proc_names(proc_root: Path = Path("/proc")) -> set[str]:
    """Return lowercased names of currently running processes via /proc."""
    names: set[str] = set()
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return names
    for pid in entries:
        if not pid.isdigit():
            continue
        pdir = proc_root / pid
        try:
            comm = (pdir / "comm").read_text(encoding="utf-8", errors="replace").strip().lower()
            if comm:
                names.add(comm)
        except OSError:
            pass  # why: a process can exit between listdir and reading comm — skip it
        try:
            exe = os.readlink(pdir / "exe")
            if exe.endswith(" (deleted)"):
                exe = exe[: -len(" (deleted)")]
            base = os.path.basename(exe).strip().lower()
            if base:
                names.add(base)
        except OSError:
            pass  # why: the exe link is unreadable for kernel threads and exited processes
    return names


def _parse_desktop_entry(path: Path) -> dict[str, str]:
    """Lightweight [Desktop Entry] parser resilient to duplicate/malformed lines."""
    values: dict[str, str] = {}
    in_entry = False
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_DESKTOP_BYTES:
            return values
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_entry:
                break
            in_entry = stripped == "[Desktop Entry]"
            continue
        if not in_entry or "=" not in line:
            continue
        key, val = line.split("=", 1)
        k = key.strip()
        if k and k not in values:
            values[k] = val.strip()
    return values


def _locale_candidates() -> list[str]:
    raw = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or ""
    raw = raw.split(".", 1)[0].split("@", 1)[0].strip()
    if not raw or raw in ("C", "POSIX"):
        return []
    candidates = [raw]
    if "_" in raw:
        candidates.append(raw.split("_", 1)[0])
    return candidates


def _localized_value(entry: dict[str, str], key: str, locales: Sequence[str]) -> str:
    for loc in locales:
        val = entry.get(f"{key}[{loc}]", "").strip()
        if val:
            return val
    return ""


def _default_app_dirs(xdg_data_dirs: Sequence[Path] | None, home: Path) -> list[Path]:
    raw_dirs: list[Path] = [
        home / ".local" / "share" / "applications",
        home / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
    ]
    if xdg_data_dirs is not None:
        for d in xdg_data_dirs:
            raw_dirs.append(d / "applications" if d.name != "applications" else d)
    else:
        raw_dirs.extend(
            [
                Path("/var/lib/flatpak/exports/share/applications"),
                Path("/usr/local/share/applications"),
                Path("/usr/share/applications"),
            ]
        )
        env_dirs = os.environ.get("XDG_DATA_DIRS", "")
        for part in env_dirs.split(":"):
            p = part.strip()
            if p:
                raw_dirs.append(Path(p) / "applications")
    deduped: list[Path] = []
    seen: set[str] = set()
    for d in raw_dirs:
        key = os.path.normpath(str(d))
        if key not in seen:
            seen.add(key)
            deduped.append(d)
    return deduped


def _is_entry_running(desktop_id: str, exec_token: str, running_lower: set[str]) -> bool:
    if not running_lower:
        return False
    if exec_token and exec_token.lower() in running_lower:
        return True
    if desktop_id and desktop_id.lower() in running_lower:
        return True
    return False


def _sort_key(entry: AppEntry) -> tuple[bool, str, str]:
    return (not entry.running, entry.display_name.casefold(), entry.desktop_id.casefold())


def discover_installed_apps(
    xdg_data_dirs: Sequence[Path] | None = None,
    home: Path | None = None,
    running_names: Iterable[str] | None = None,
) -> list[AppEntry]:
    """Scan installed .desktop applications and mark currently running ones."""
    user_home = Path.home() if home is None else Path(home)
    if xdg_data_dirs is not None:
        app_dirs = _default_app_dirs(xdg_data_dirs, user_home)
    else:
        app_dirs = _default_app_dirs(None, user_home)

    running_lower = (
        {str(n).strip().lower() for n in running_names if str(n).strip()}
        if running_names is not None
        else running_proc_names()
    )
    locales = _locale_candidates()
    seen_ids: set[str] = set()
    results: list[AppEntry] = []

    for app_dir in app_dirs:
        if not app_dir.is_dir():
            continue
        try:
            paths = sorted(app_dir.rglob("*.desktop"))
        except OSError:
            continue
        for desktop_file in paths:
            try:
                rel = desktop_file.relative_to(app_dir)
            except ValueError:
                continue
            desktop_id = str(rel).replace(os.sep, "-")
            if desktop_id.endswith(".desktop"):
                desktop_id = desktop_id[: -len(".desktop")]
            if not desktop_id or desktop_id in seen_ids:
                continue
            if desktop_id.lower() in _FREEFALL_IDS:
                continue
            data = _parse_desktop_entry(desktop_file)
            if not data:
                continue
            if data.get("Type", "") != "Application":
                continue
            if data.get("NoDisplay", "").lower() == "true":
                continue
            if data.get("Hidden", "").lower() == "true":
                continue
            name = data.get("Name", "").strip()
            exec_line = data.get("Exec", "").strip()
            if not name or not exec_line:
                continue
            exec_token = extract_exec_token(exec_line)
            if not exec_token:
                continue
            localized_name = _localized_value(data, "Name", locales)
            generic_name = _localized_value(data, "GenericName", locales) or data.get("GenericName", "").strip()
            icon_name = data.get("Icon", "").strip()
            keywords = (_localized_value(data, "Keywords", locales) or data.get("Keywords", "").strip()).replace(
                ";", " "
            )
            running = _is_entry_running(desktop_id, exec_token, running_lower)
            search_text = " ".join(
                part for part in (name, localized_name, generic_name, exec_token, desktop_id, keywords) if part
            ).casefold()
            seen_ids.add(desktop_id)
            results.append(
                AppEntry(
                    desktop_id=desktop_id,
                    name=name,
                    localized_name=localized_name,
                    generic_name=generic_name,
                    exec_token=exec_token,
                    icon_name=icon_name,
                    keywords=keywords,
                    running=running,
                    search_text=search_text,
                )
            )

    results.sort(key=_sort_key)
    return results


def refresh_running_flags(
    entries: Sequence[AppEntry],
    running_names: Iterable[str] | None = None,
) -> list[AppEntry]:
    """Update running indicators on cached AppEntry items and re-sort."""
    running_lower = (
        {str(n).strip().lower() for n in running_names if str(n).strip()}
        if running_names is not None
        else running_proc_names()
    )
    updated = [
        replace(entry, running=_is_entry_running(entry.desktop_id, entry.exec_token, running_lower))
        for entry in entries
    ]
    updated.sort(key=_sort_key)
    return updated


def filter_apps(entries: Sequence[AppEntry], query: str) -> list[AppEntry]:
    """Filter apps using case-insensitive multi-term substring matching."""
    terms = [t for t in (query or "").casefold().split() if t]
    if not terms:
        return list(entries)
    return [entry for entry in entries if all(term in entry.search_text for term in terms)]
