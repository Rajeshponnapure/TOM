"""WhatsApp Desktop through Windows UI Automation: search contacts, open an exact chat, check which chat
is open before typing, and read the sent message back.

Why (owner report 2026-10-21): "text mounish as hi ... if there are multiple people with the same
name ask me which one". The keyboard path typed the name and pressed Enter on the FIRST search
match. WhatsApp Desktop (a WebView2 app) exposes its UI to UI Automation, so TOM can read every
match and open exactly the one the user chose.

Re-measured 2026-10-29 on WhatsApp 2.26xx (WinUI window "WinUIDesktopWin32WindowClass"), after the
owner reported "it can't open WhatsApp and send messages":
  * selecting a result row through SelectionItem / LegacyIAccessible is now a silent NO-OP — the old
    code believed the chat was open and typed blind. Rows are now clicked for real, then checked;
  * an open chat's message box is named "Type a message to <chat name>" — the proof of which chat is
    open, read before a single key is typed;
  * reads raised COMError while the page re-rendered, which escaped as "automation failed"; the reader
    (tom_core.computer_use.uia) retries and raises UIAError only.

Read-only operations (search/candidates) never send anything. Windows only; every entry point
raises UIAError when UI Automation or WhatsApp is unavailable so callers can fall back safely.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from tom_core.computer_use.uia import UIAError as _CoreUIAError

UIAError = _CoreUIAError            # one exception type for every UI Automation failure

# Trailing time/date WhatsApp shows after a chat name ("12:55", "Yesterday", "21/06/2026", "Monday").
_TRAILING_STAMP = re.compile(
    r"\s+(?:\d{1,2}:\d{2}(?:\s?[AaPp][Mm])?|yesterday|today|monday|tuesday|wednesday|thursday|friday|saturday"
    r"|sunday|\d{1,2}/\d{1,2}/\d{2,4})\s*$", re.IGNORECASE)
# "1 unread message Prep@2027 06:59" — the unread badge is read out before the name.
_UNREAD = re.compile(r"^\s*\d+\s+unread\s+messages?\s+", re.IGNORECASE)
_COMPOSER = re.compile(r"^type a message(?: to (?P<who>.+))?$", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    label: str           # the chat/contact name as WhatsApp shows it
    row_text: str        # the full row text (name + time + preview), shown when names repeat


def clean_label(item_name: str) -> str:
    """'Mounish Sai 12:55' → 'Mounish Sai'; '1 unread message Hima Yesterday' → 'Hima'."""
    label = _UNREAD.sub("", re.sub(r"\s+", " ", item_name or "").strip())
    while True:
        stripped = _TRAILING_STAMP.sub("", label)
        if stripped == label:
            return label
        label = stripped


def candidates_from_rows(rows: Sequence[Tuple[str, str]], query: str) -> List[Candidate]:
    """Distinct chats/contacts whose name contains `query`, in the order WhatsApp lists them.

    `rows` are (row_text, first_item_text) pairs. Message hits inside other chats (a group whose
    name doesn't contain the query) are dropped: the user asked for a person, not a message.
    """
    wanted = (query or "").strip().lower()
    out: List[Candidate] = []
    seen = set()
    for row_text, item_text in rows:
        label = clean_label(item_text or row_text)
        if not label or wanted not in label.lower() or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append(Candidate(label=label, row_text=re.sub(r"\s+", " ", row_text or "").strip()))
    return out


def choose(candidates: Sequence[Candidate], query: str) -> Optional[Candidate]:
    """The one candidate to use without asking, or None when the user has to pick.

    Exactly one match → it. Several → only an exact (case-insensitive) name match counts, and only
    if it is the single exact one. "mounish" never silently means "Mounish Sai".
    """
    if len(candidates) == 1:
        return candidates[0]
    exact = [c for c in candidates if c.label.lower() == (query or "").strip().lower()]
    return exact[0] if len(exact) == 1 else None


def composer_target(name: str) -> Optional[str]:
    """'Type a message to Mounish Sai' → 'Mounish Sai'; '' when it names nobody; None if not a composer."""
    m = _COMPOSER.match(" ".join((name or "").split()))
    if not m:
        return None
    return (m.group("who") or "").strip()


def same_chat(opened: str, wanted: str) -> bool:
    """Is the open chat exactly the chat we meant? Case and spacing aside, and WhatsApp's "(You)" suffix
    on the self-chat row (its message box says just the number) — never a partial name."""
    def norm(text: str) -> str:
        return " ".join(clean_label(text).lower().replace("(you)", " ").split())
    a, b = norm(opened), norm(wanted)
    return bool(a) and a == b


def is_search_box(el, window_top: int = 0, window_height: int = 0) -> bool:
    """WhatsApp's search box: named "Search or start a new chat" while empty — but once text is in it the
    name is EMPTY (it was only the placeholder; measured 2026-10-29). So: an edit that isn't a message
    box and is either named "search…" or unnamed in the top quarter of the window."""
    if el.kind != "edit" or composer_target(el.name) is not None:
        return False
    if "search" in el.name.lower():
        return True
    top_band = window_top + (window_height // 4 if window_height else 400)
    return not el.name and el.box[1] < top_band


def row_pairs(elements) -> List[Tuple[str, str, tuple]]:
    """(row_text, name_item_text, row_box) for every chat row on screen, from a UIA snapshot.

    The name item is the shortest "item" inside the row's box whose text the row starts with (after
    the unread badge) — '+91 93812 65797 (You) 22/10/2026' inside the row
    '+91 93812 65797 (You) 22/10/2026 Photo Pinned chat'."""
    rows = [e for e in elements if e.kind in ("row", "list item")]
    items = [e for e in elements if e.kind == "item"]
    out = []
    for row in rows:
        rx, ry, rw, rh = row.box
        body = _UNREAD.sub("", row.name)
        inside = [it.name for it in items
                  if rx <= it.center[0] <= rx + rw and ry <= it.center[1] <= ry + rh and it.name != row.name]
        starts = [n for n in inside if body.startswith(_UNREAD.sub("", n)) and _UNREAD.sub("", n)]
        name_item = min(starts, key=len) if starts else row.name
        out.append((row.name, name_item, row.box))
    return out


class WhatsAppDesktopUIA:
    """UI Automation + real clicks for WhatsApp Desktop. Tests replace `_rows`, `_set_search`,
    `_select_row` (or inject a whole fake through WhatsAppTools(uia_factory=...))."""

    SEARCH_SETTLE_S = 1.6
    READY_TIMEOUT_S = 20.0

    def __init__(self, sleep: Callable[[float], None] = time.sleep, clicker: Optional[Callable] = None) -> None:
        self._sleep = sleep
        self._clicker = clicker
        self._hwnd = 0
        self._searched: Optional[str] = None

    # ── the window ─────────────────────────────────────────────────────────
    def _window(self) -> int:
        from tom_core.computer_use import uia
        uia.automation()                               # raises UIAError when disabled/unavailable
        uia.dpi_aware()

        def is_whatsapp(h: int, title: str) -> bool:
            t = title.strip().lower()
            return t == "whatsapp" or t.endswith(") whatsapp") or t.startswith("whatsapp")
        main = uia.find_window(lambda h, t: is_whatsapp(h, t) and uia.window_class(h) == "WinUIDesktopWin32WindowClass")
        hwnd = main or uia.find_window(is_whatsapp)
        if not hwnd:
            raise UIAError("WhatsApp Desktop is not open.")
        self._hwnd = hwnd
        return hwnd

    def elements(self):
        from tom_core.computer_use import uia
        return uia.snapshot(self._window())

    def wait_ready(self, timeout: Optional[float] = None) -> None:
        """Wait until WhatsApp's page has loaded (its search box exists). Right after launch the window
        exists but its page isn't built yet — the first live read found 0 controls."""
        end = time.monotonic() + (self.READY_TIMEOUT_S if timeout is None else timeout)
        while True:
            try:
                top, height = self._window_band()
                if any(is_search_box(e, top, height) for e in self.elements()):
                    return
            except UIAError:
                if time.monotonic() >= end:
                    raise
            if time.monotonic() >= end:
                raise UIAError("WhatsApp opened, but its chat list never finished loading.")
            self._sleep(0.8)

    def _click(self, x: int, y: int) -> None:
        if self._clicker is not None:
            self._clicker(x, y)
            return
        from tom_core.computer_use import uia
        uia.focus(self._hwnd or self._window())
        from tools.hardware_control import HardwareControl
        r = HardwareControl().click(int(x), int(y))
        if r.get("status") != "success":
            raise UIAError(r.get("message", "The click was refused."))

    # ── search & rows (test seams) ─────────────────────────────────────────
    def _window_band(self) -> Tuple[int, int]:
        from tom_core.computer_use import uia
        rect = uia.window_rect(self._hwnd or self._window()) or (0, 0, 0, 0)
        return rect[1], rect[3]

    def _set_search(self, text: str) -> None:
        from tom_core.computer_use import uia
        hwnd = self._window()
        top, height = self._window_band()
        ok = uia.set_value(hwnd, lambda e: is_search_box(e, top, height), text)
        if not ok:
            raise UIAError("WhatsApp's search box does not accept text through UI Automation.")
        self._searched = text

    def _rows(self) -> List[Tuple[str, str]]:
        return [(row_text, item) for row_text, item, _box in row_pairs(self.elements())]

    def _select_row(self, label: str) -> None:
        """Click the chat row named `label` — a real click; selecting through UIA no longer opens it."""
        for row_text, item, box in row_pairs(self.elements()):
            if clean_label(item).lower() == label.lower():
                x, y, w, h = box
                self._click(x + w // 2, y + h // 2)
                return
        raise UIAError(f"'{label}' is no longer in WhatsApp's search results.")

    # ── high level ─────────────────────────────────────────────────────────
    def candidates(self, query: str) -> List[Candidate]:
        """Search WhatsApp for `query` and list the matching chats/contacts. Sends nothing."""
        self._set_search(query)
        self._sleep(self.SEARCH_SETTLE_S)
        return candidates_from_rows(self._rows(), query)

    def open_chat(self, label: str, query: Optional[str] = None) -> None:
        """Open the chat whose name is exactly `label` (searching `query` or the label first), and check
        that the message box now names that chat."""
        if self._searched != (query or label):          # candidates() already searched for it
            self._set_search(query or label)
            self._sleep(self.SEARCH_SETTLE_S)
        self._select_row(label)
        self._sleep(1.0)
        opened = self.open_chat_name(wait=4.0)
        if opened is not None and opened and not same_chat(opened, label):
            raise UIAError(f"The chat that opened is '{opened}', not '{label}'. Nothing was typed.")
        if opened is None:
            raise UIAError(f"I clicked '{label}', but no chat opened.")

    def composer(self, elements=None):
        """The message box of the open chat (an Element), or None when no chat is open."""
        for e in (elements if elements is not None else self.elements()):
            if e.kind == "edit" and composer_target(e.name) is not None:
                return e
        return None

    def open_chat_name(self, wait: float = 0.0) -> Optional[str]:
        """The open chat's name, read from its message box ('' if the box names nobody), else None."""
        end = time.monotonic() + wait
        while True:
            box = self.composer()
            if box is not None:
                return composer_target(box.name) or ""
            if time.monotonic() >= end:
                return None
            self._sleep(0.5)

    def composer_center(self) -> Optional[Tuple[int, int]]:
        box = self.composer()
        return box.center if box is not None else None

    @staticmethod
    def _inside(el, box) -> bool:
        x, y, w, h = box
        cx, cy = el.center
        return x <= cx <= x + w and y <= cy <= y + h

    def composer_text(self) -> Optional[str]:
        """What is typed in the message box, or None when no chat is open. WhatsApp doesn't fill the
        cached Value; the typed text is a text element inside the box (measured 2026-10-29)."""
        els = self.elements()
        box = self.composer(els)
        if box is None:
            return None
        inner = [e.name for e in els if e.kind == "text" and e is not box and self._inside(e, box.box)]
        return " ".join(inner) if inner else (box.value or "")

    def count_visible(self, text: str) -> int:
        """How many places OUTSIDE the message box show `text` (chat bubbles, the chat list preview)."""
        want = " ".join(text.split()).lower()[:60]
        if not want:
            return 0
        els = self.elements()
        box = self.composer(els)
        return sum(1 for e in els
                   if e.kind != "edit" and not (box is not None and self._inside(e, box.box))
                   and want in " ".join(e.name.split()).lower())

    def message_appeared(self, text: str, before: int, timeout: float = 6.0) -> bool:
        """Did `text` show up in more places than `before` (counted just before pressing Enter)?"""
        end = time.monotonic() + timeout
        while True:
            try:
                if self.count_visible(text) > before:
                    return True
            except UIAError:
                pass
            if time.monotonic() >= end:
                return False
            self._sleep(0.6)
