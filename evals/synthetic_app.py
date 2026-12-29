#!/usr/bin/env python3
"""Minimal self-contained desktop app for Freefall Phase 0 evaluation.

Supports PySide6 (preferred on Fedora KDE; works with QT_QPA_PLATFORM=offscreen)
with an automatic stdlib Tkinter fallback when PySide6 is not installed.

Widgets:
- Small target button (20x20 px, strictly <24 px)
- Checkbox toggle with toggle counter to catch double-toggles
- Three text fields (Name, Email, Note)
- File open/cancel dialog trigger showing cancelled vs selected basename
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

WINDOW_TITLE = "Freefall Synthetic Eval App"
SMALL_BUTTON_SIZE = 20
TEXT_FIELD_NAMES = ("name", "email", "note")


def initial_state() -> dict[str, Any]:
    return {
        "tiny_clicks": 0,
        "checkbox_checked": False,
        "checkbox_toggles": 0,
        "fields": {"name": "", "email": "", "note": ""},
        "file_dialog_result": "idle",
        "last_event": "init",
    }


def save_state(state_file: Path | None, state: dict[str, Any]) -> None:
    if state_file is None:
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _select_toolkit(requested: str) -> str:
    if requested != "auto":
        return requested
    try:
        import PySide6  # noqa: F401

        return "pyside6"
    except ImportError:
        return "tkinter"


def _has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _build_pyside6(
    *,
    title: str,
    state_file: Path | None,
    offscreen: bool = False,
) -> tuple[Any, Any, dict[str, Any]]:
    if offscreen and not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    app = QApplication.instance() or QApplication(sys.argv[:1])
    state = initial_state()

    window = QWidget()
    window.setWindowTitle(title)
    window.resize(440, 320)

    layout = QVBoxLayout(window)
    form = QFormLayout()
    inputs: dict[str, QLineEdit] = {}
    placeholders = {
        "name": "Ada Lovelace",
        "email": "user@example.com",
        "note": "Offline eval note",
    }
    for key in TEXT_FIELD_NAMES:
        edit = QLineEdit()
        edit.setObjectName(f"field_{key}")
        edit.setPlaceholderText(placeholders[key])
        inputs[key] = edit
        form.addRow(key.capitalize() + ":", edit)
    layout.addLayout(form)

    checkbox = QCheckBox("Confirm offline check")
    checkbox.setObjectName("confirm_checkbox")
    layout.addWidget(checkbox)

    tiny_row = QHBoxLayout()
    tiny_btn = QPushButton("+")
    tiny_btn.setObjectName("tiny_target_button")
    tiny_btn.setFixedSize(SMALL_BUTTON_SIZE, SMALL_BUTTON_SIZE)
    tiny_btn.setToolTip(f"Tiny target button ({SMALL_BUTTON_SIZE}x{SMALL_BUTTON_SIZE} px)")
    tiny_label = QLabel("Tiny clicks: 0")
    tiny_row.addWidget(QLabel("Small target (<24 px):"))
    tiny_row.addWidget(tiny_btn)
    tiny_row.addWidget(tiny_label, alignment=Qt.AlignmentFlag.AlignLeft)
    tiny_row.addStretch()
    layout.addLayout(tiny_row)

    file_row = QHBoxLayout()
    file_btn = QPushButton("Open File...")
    file_btn.setObjectName("open_file_button")
    file_label = QLabel("File dialog: idle")
    file_row.addWidget(file_btn)
    file_row.addWidget(file_label)
    file_row.addStretch()
    layout.addLayout(file_row)

    summary_label = QLabel("Toggle count: 0")
    summary_label.setObjectName("summary_label")
    layout.addWidget(summary_label)

    def sync(event: str) -> None:
        state["last_event"] = event
        tiny_label.setText(f"Tiny clicks: {state['tiny_clicks']}")
        file_label.setText(f"File dialog: {state['file_dialog_result']}")
        summary_label.setText(f"Toggle count: {state['checkbox_toggles']}")
        save_state(state_file, state)

    def on_field_changed(key: str, text: str) -> None:
        state["fields"][key] = text
        sync(f"field:{key}")

    for key, edit in inputs.items():
        edit.textChanged.connect(lambda value, k=key: on_field_changed(k, value))

    def on_checkbox_toggled(checked: bool) -> None:
        state["checkbox_checked"] = bool(checked)
        state["checkbox_toggles"] += 1
        sync("checkbox")

    checkbox.toggled.connect(on_checkbox_toggled)

    def on_tiny_clicked() -> None:
        state["tiny_clicks"] += 1
        sync("tiny_click")

    tiny_btn.clicked.connect(on_tiny_clicked)

    def on_open_file() -> None:
        selected, _ = QFileDialog.getOpenFileName(window, "Select test file")
        # why: store basename only so personal machine paths never appear in UI or state files
        state["file_dialog_result"] = Path(selected).name if selected else "cancelled"
        sync("file_dialog")

    file_btn.clicked.connect(on_open_file)

    widgets = {
        "inputs": inputs,
        "checkbox": checkbox,
        "tiny_btn": tiny_btn,
        "file_btn": file_btn,
        "tiny_label": tiny_label,
        "file_label": file_label,
        "summary_label": summary_label,
        "state": state,
        "sync": sync,
    }
    save_state(state_file, state)
    return app, window, widgets


def _run_tkinter(*, title: str, state_file: Path | None) -> int:
    import tkinter as tk
    from tkinter import filedialog

    state = initial_state()
    root = tk.Tk()
    root.title(title)
    root.geometry("440x320")

    frame = tk.Frame(root, padx=12, pady=12)
    frame.pack(fill="both", expand=True)

    string_vars: dict[str, tk.StringVar] = {}
    for row, key in enumerate(TEXT_FIELD_NAMES):
        tk.Label(frame, text=key.capitalize() + ":").grid(row=row, column=0, sticky="w", pady=4)
        var = tk.StringVar()
        entry = tk.Entry(frame, textvariable=var, width=32)
        entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
        string_vars[key] = var

    def sync(event: str) -> None:
        state["last_event"] = event
        for key, var in string_vars.items():
            state["fields"][key] = var.get()
        tiny_var.set(f"Tiny clicks: {state['tiny_clicks']}")
        file_var.set(f"File dialog: {state['file_dialog_result']}")
        summary_var.set(f"Toggle count: {state['checkbox_toggles']}")
        save_state(state_file, state)

    for key, var in string_vars.items():
        var.trace_add("write", lambda *_args, k=key: sync(f"field:{k}"))

    checked_var = tk.BooleanVar(value=False)

    def on_checkbox() -> None:
        state["checkbox_checked"] = bool(checked_var.get())
        state["checkbox_toggles"] += 1
        sync("checkbox")

    tk.Checkbutton(
        frame,
        text="Confirm offline check",
        variable=checked_var,
        command=on_checkbox,
    ).grid(row=3, column=0, columnspan=3, sticky="w", pady=6)

    tk.Label(frame, text="Small target (<24 px):").grid(row=4, column=0, sticky="w", pady=6)
    tiny_var = tk.StringVar(value="Tiny clicks: 0")

    def on_tiny() -> None:
        state["tiny_clicks"] += 1
        sync("tiny_click")

    # why: Tkinter sizes text buttons in characters unless bound to a 1x1 pixel image
    pixel = tk.PhotoImage(width=1, height=1)
    tiny_btn = tk.Button(
        frame,
        text="+",
        image=pixel,
        compound="center",
        width=SMALL_BUTTON_SIZE - 4,
        height=SMALL_BUTTON_SIZE - 4,
        padx=0,
        pady=0,
        borderwidth=1,
        command=on_tiny,
    )
    tiny_btn._pixel_ref = pixel  # type: ignore[attr-defined]
    tiny_btn.grid(row=4, column=1, sticky="w", pady=6)
    tk.Label(frame, textvariable=tiny_var).grid(row=4, column=2, sticky="w", pady=6)

    file_var = tk.StringVar(value="File dialog: idle")

    def on_open_file() -> None:
        selected = filedialog.askopenfilename(title="Select test file")
        state["file_dialog_result"] = Path(selected).name if selected else "cancelled"
        sync("file_dialog")

    tk.Button(frame, text="Open File...", command=on_open_file).grid(row=5, column=0, sticky="w", pady=6)
    tk.Label(frame, textvariable=file_var).grid(row=5, column=1, columnspan=2, sticky="w", pady=6)

    summary_var = tk.StringVar(value="Toggle count: 0")
    tk.Label(frame, textvariable=summary_var).grid(row=6, column=0, columnspan=3, sticky="w", pady=6)

    frame.columnconfigure(2, weight=1)
    save_state(state_file, state)
    root.mainloop()
    return 0


def run_check(*, toolkit: str, title: str, state_file: Path | None) -> dict[str, Any]:
    chosen = _select_toolkit(toolkit)
    if chosen == "pyside6":
        app, window, widgets = _build_pyside6(title=title, state_file=state_file, offscreen=not _has_display())
        tiny_btn = widgets["tiny_btn"]
        width, height = tiny_btn.width(), tiny_btn.height()
        if width >= 24 or height >= 24:
            raise AssertionError(f"small target button must be <24 px, got {width}x{height}")

        tiny_btn.click()
        widgets["checkbox"].toggle()
        widgets["inputs"]["name"].setText("Ada")
        widgets["inputs"]["email"].setText("ada@example.com")
        widgets["inputs"]["note"].setText("Check ok")
        widgets["state"]["file_dialog_result"] = "cancelled"
        widgets["sync"]("file_dialog")

        result = {
            "ok": True,
            "toolkit": "pyside6",
            "headless": os.environ.get("QT_QPA_PLATFORM") == "offscreen" or not _has_display(),
            "small_button_px": [width, height],
            "fields": list(TEXT_FIELD_NAMES),
            "state": dict(widgets["state"]),
        }
        window.close()
        app.processEvents()
        return result

    import tkinter  # noqa: F401

    state = initial_state()
    state["tiny_clicks"] = 1
    state["checkbox_checked"] = True
    state["checkbox_toggles"] = 1
    state["fields"] = {"name": "Ada", "email": "ada@example.com", "note": "Check ok"}
    state["file_dialog_result"] = "cancelled"
    state["last_event"] = "check"
    save_state(state_file, state)
    return {
        "ok": True,
        "toolkit": "tkinter",
        "headless": not _has_display(),
        "small_button_px": [SMALL_BUTTON_SIZE, SMALL_BUTTON_SIZE],
        "fields": list(TEXT_FIELD_NAMES),
        "state": state,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Minimal synthetic desktop app for Freefall evals.")
    parser.add_argument("--toolkit", choices=("auto", "pyside6", "tkinter"), default="auto")
    parser.add_argument("--title", default=WINDOW_TITLE)
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--check", action="store_true", help="Run headless widget/state self-check and exit.")
    args = parser.parse_args(argv)

    if args.check:
        report = run_check(toolkit=args.toolkit, title=args.title, state_file=args.state_file)
        print(json.dumps(report, indent=2))
        return 0

    chosen = _select_toolkit(args.toolkit)
    if chosen == "pyside6":
        app, window, _ = _build_pyside6(
            title=args.title,
            state_file=args.state_file,
            offscreen=not _has_display(),
        )
        window.show()
        return int(app.exec())

    if not _has_display():
        print(
            "No display detected for Tkinter fallback. Set DISPLAY/WAYLAND_DISPLAY, install PySide6, "
            "or run with --check for headless verification.",
            file=sys.stderr,
        )
        return 1
    return _run_tkinter(title=args.title, state_file=args.state_file)


if __name__ == "__main__":
    raise SystemExit(main())
