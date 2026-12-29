"""Shared brain record types decoupled from table_proof."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..elements import ElementTable


@dataclass
class Ran:
    """One action line of the run, as _dispatch saw it."""

    turn: int
    verb: str
    ok: bool  # posted with no error
    asked: bool  # the gate asked, or the user confirmed it
    element: dict | None = None  # the table row an element line acted on
    text: str = ""  # typed text
    keys: tuple[str, ...] = ()
    table: ElementTable | None = None  # the table the line was planned on
    copied: str = ""  # the text this line's copy chord put on the clipboard (ExecResult.copied_text)
    menu: str = ""  # the client's observed.menu for the line: "opened", "closed", "not_opened" or ""


ActionRecord = Ran

__all__ = ["ActionRecord", "Ran"]
