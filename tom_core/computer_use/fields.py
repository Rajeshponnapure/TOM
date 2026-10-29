"""What a text field is FOR: a search box, a message box, or some other text field.

Owner request 2026-10-29: "it should be able to distinguish between search box and any other typing or message
entry sections". It matters because the same keys do opposite things: Enter in a search box finds a chat,
Enter in a message box SENDS. Live runs showed both boxes on screen at once (Telegram: "Search" at the top
of the chat list, "Write a message..." at the bottom of the open chat; WhatsApp: "Search or start a new chat"
and "Type a message to <name>").

Order of evidence: the field's name, then where it sits in the window, then (only for an unnamed field that
position can't settle) a Laya yes/no question. Every rule here is cheap and deterministic first.
"""
from __future__ import annotations

import re
from typing import Optional

from tom_core.computer_use.uia import Element

SEARCH, MESSAGE, TEXT = "search", "message", "text"

_SEARCH_NAME = re.compile(r"\b(search|find|filter|look ?up|go to|address|url|jump to|start a new chat)\b", re.I)
_MESSAGE_NAME = re.compile(r"\b(type a message|write a message|message|reply|compose|comment|chat|caption|"
                           r"say something|write something|send a|what's on your mind|aa)\b", re.I)


def role(el: Element, window: tuple, decide_unnamed: bool = True) -> str:
    """SEARCH, MESSAGE or TEXT for an edit (anything else is TEXT)."""
    if el.kind not in ("edit", "document", "combo box"):
        return TEXT
    name = (el.name or "").strip()
    if _SEARCH_NAME.search(name):
        return SEARCH                    # "Search or start a new chat" has "chat" too: search wins, it's checked first
    if _MESSAGE_NAME.search(name):
        return MESSAGE
    if el.kind == "document":
        return TEXT
    wx, wy, ww, wh = window
    rel_y = (el.center[1] - wy) / max(1, wh)
    if rel_y > 0.78 and el.box[2] > ww * 0.25:
        # a wide field along the bottom is a composer even when its "name" is the draft typed into it —
        # Telegram renames "Write a message..." to the draft text (live run 2026-10-29)
        return MESSAGE
    if not name:
        if rel_y < 0.22:
            return SEARCH                # unnamed edit near the top: search boxes live there (WhatsApp after typing)
        if decide_unnamed:
            guess = _laya_role(el, window)
            if guess:
                return guess
    return TEXT


def _laya_role(el: Element, window: tuple) -> Optional[str]:
    from tom_core import decide
    wx, wy, ww, wh = window
    where = f"{round(100 * (el.center[1] - wy) / max(1, wh))}% down and {round(100 * el.box[2] / max(1, ww))}% wide"
    d = decide.choose(f"An unnamed text field in the window, {where}.", "What is this text field for?",
                      {SEARCH: "searching or filtering", MESSAGE: "writing a message to someone", TEXT: "other text"},
                      context="screen:field_role", min_conf=0.6)
    return d.choice if d else None


def label(el: Element, window: tuple) -> str:
    """How the field is described to the vision model."""
    r = role(el, window)
    return {SEARCH: "search box", MESSAGE: "MESSAGE box — Enter here SENDS"}.get(r, "")
