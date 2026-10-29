"""WhatsApp Desktop 2.26xx (re-measured live 2026-10-29): rows are read from a UI Automation snapshot,
a row is opened by a real click, the message box ("Type a message to <name>") proves which chat is
open before typing, and "success" needs the sent text to show up in the chat."""
import asyncio
import json

import pytest

from tom_core.computer_use.uia import Element, UIAError
from tools import whatsapp_tools as wt
from tools.whatsapp_uia import (WhatsAppDesktopUIA, candidates_from_rows, clean_label, composer_target,
                                is_search_box, row_pairs, same_chat)


def el(kind, name, box, value=""):
    return Element(kind=kind, name=name, box=box, value=value)


# The chat list exactly as the owner's WhatsApp exposed it (boxes in physical pixels).
SNAPSHOT = [
    el("edit", "Search or start a new chat", (1482, 173, 265, 31)),
    el("row", "+91 93812 65797 (You) 22/10/2026 Photo Pinned chat", (1380, 415, 382, 115)),
    el("item", "+91 93812 65797 (You) 22/10/2026", (1509, 434, 216, 37)),
    el("item", "Pinned chat", (1659, 473, 66, 31)),
    el("row", "1 unread message Prep@2027 06:59 ~Sreedhar Yellam : Dear All", (1380, 529, 382, 115)),
    el("item", "1 unread message Prep@2027 06:59", (1509, 548, 216, 37)),
    el("row", "Elaka 17-07-2005 Yesterday Ha maa", (1380, 1013, 382, 115)),
    el("item", "Elaka 17-07-2005 Yesterday", (1509, 1033, 216, 37)),
]


def test_rows_from_a_real_snapshot():
    pairs = row_pairs(SNAPSHOT)
    labels = [clean_label(item) for _row, item, _box in pairs]
    assert labels == ["+91 93812 65797 (You)", "Prep@2027", "Elaka 17-07-2005"]
    assert [c.label for c in candidates_from_rows([(r, i) for r, i, _ in pairs], "prep")] == ["Prep@2027"]


def test_names_that_contain_dates_are_kept():
    assert clean_label("Sidhu 2 Aug 6 Yesterday") == "Sidhu 2 Aug 6"       # "Aug 6" is part of the name
    assert clean_label("Bus 42") == "Bus 42"


def test_the_message_box_names_the_open_chat():
    assert composer_target("Type a message to Mounish Sai") == "Mounish Sai"
    assert composer_target("Search or start a new chat") is None
    assert same_chat("+91 93812 65797", "+91 93812 65797 (You)")
    assert not same_chat("Mounish Sai", "Mounish")                   # never a partial name


def test_search_box_is_found_after_its_placeholder_name_disappears():
    named = el("edit", "Search or start a new chat", (1482, 173, 265, 31))
    typed_into = el("edit", "", (1482, 173, 187, 31))                 # name is empty once text is in it
    composer = el("edit", "Type a message to Ravi", (1932, 1526, 534, 34))
    assert is_search_box(named) and is_search_box(typed_into, 0, 1600)
    assert not is_search_box(composer, 0, 1600)
    assert not is_search_box(el("edit", "", (1932, 1526, 534, 34)), 0, 1600)   # unnamed, but at the bottom


class SnapshotUIA(WhatsAppDesktopUIA):
    """The real class over scripted snapshots: each call to elements() returns the next screen."""
    def __init__(self, screens):
        super().__init__(sleep=lambda s: None, clicker=self._record)
        self.screens, self.clicks, self.searches = list(screens), [], []
        self._hwnd = 1

    def _record(self, x, y):
        self.clicks.append((x, y))

    def elements(self):
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]

    def _set_search(self, text):
        self.searches.append(text)
        self._searched = text

    def _window_band(self):
        return 0, 1600


def test_a_row_is_opened_by_a_real_click_and_checked():
    opened = SNAPSHOT + [el("edit", "Type a message to Prep@2027", (1932, 1526, 534, 34))]
    uia = SnapshotUIA([SNAPSHOT, opened])
    uia.open_chat("Prep@2027", "prep")
    assert uia.clicks == [(1380 + 382 // 2, 529 + 115 // 2)]


def test_the_wrong_chat_opening_is_refused():
    wrong = SNAPSHOT + [el("edit", "Type a message to Elaka 17-07-2005", (1932, 1526, 534, 34))]
    uia = SnapshotUIA([SNAPSHOT, wrong])
    with pytest.raises(UIAError, match="not 'Prep@2027'"):
        uia.open_chat("Prep@2027", "prep")


def test_typed_text_is_read_from_inside_the_box_and_not_counted_as_sent():
    box = el("edit", "Type a message to Ravi", (1932, 1526, 534, 34))
    typed = el("text", "see you at 5", (1932, 1529, 223, 28))
    bubble = el("text", "see you at 5", (1960, 1300, 300, 30))
    before = SnapshotUIA([[box, typed]])
    assert before.composer_text() == "see you at 5" and before.count_visible("see you at 5") == 0
    after = SnapshotUIA([[box, bubble]])
    assert after.count_visible("see you at 5") == 1 and after.message_appeared("see you at 5", 0, timeout=0)


def test_holds_text_ignores_emoji():
    assert wt.holds_text("on my way ", "on my way \U0001F697")
    assert not wt.holds_text("", "hi") and not wt.holds_text("hello", "hi")


# ── the send flow with a fake UIA that has the new checks ────────────────────
class Keys:
    def __init__(self):
        self.events = []

    def hotkey(self, *k):
        self.events.append(("hotkey", k))

    def press(self, k):
        self.events.append(("press", k))

    def write(self, t, interval=0):
        self.events.append(("write", t))

    def click(self, x, y):
        self.events.append(("click", (x, y)))


class CheckingUIA:
    def __init__(self, typed="hi", appears=True, fail_with=None):
        self.typed, self.appears, self.fail_with, self.opened = typed, appears, fail_with, []

    def wait_ready(self):
        pass

    def candidates(self, query):
        if self.fail_with:
            raise self.fail_with
        return candidates_from_rows([("Ravi K 10:00 hello", "Ravi K 10:00")], query)

    def open_chat(self, label, query=None):
        self.opened.append(label)

    def composer_center(self):
        return (500, 700)

    def composer_text(self):
        return self.typed

    def count_visible(self, text):
        return 0

    def message_appeared(self, text, before, timeout=6.0):
        return self.appears


class Desktop(wt.WhatsAppTools):
    def __init__(self, uia):
        super().__init__(uia_factory=lambda: uia)
        self.launched = []

    @staticmethod
    def _is_windows():
        return True

    def _foreground_title(self):
        return "WhatsApp"

    def _foreground_rect(self):
        return (0, 0, 1000, 800)

    def _launch_desktop(self, uri):
        self.launched.append(uri)


async def _no_sleep(_):
    return None


@pytest.fixture
def keys(monkeypatch):
    k = Keys()
    monkeypatch.setattr(wt, "pyautogui", k)
    monkeypatch.setattr(wt, "_PYAUTOGUI_OK", True)
    monkeypatch.setattr(wt, "_PYPERCLIP_OK", False)
    monkeypatch.setattr(wt.asyncio, "sleep", _no_sleep)
    monkeypatch.setenv("WHATSAPP_CONTACTS", json.dumps({}))
    return k


def test_message_seen_in_the_chat_is_a_verified_success(keys):
    result = asyncio.run(Desktop(CheckingUIA()).send_message_native("Ravi", "hi"))
    assert result["status"] == "success" and result["verified"] is True
    assert ("click", (500, 700)) in keys.events                       # the message box itself
    assert keys.events[-1] == ("press", "enter")


def test_message_not_seen_stays_unconfirmed(keys):
    result = asyncio.run(Desktop(CheckingUIA(appears=False)).send_message_native("Ravi", "hi"))
    assert result["status"] == "unconfirmed" and result["verified"] is False


def test_text_missing_from_the_box_means_send_is_never_pressed(keys):
    result = asyncio.run(Desktop(CheckingUIA(typed="")).send_message_native("Ravi", "hi"))
    assert result["status"] == "error" and "did NOT press Send" in result["message"]
    assert ("press", "enter") not in keys.events


def test_a_com_error_while_reading_is_handled_not_a_crash(keys):
    class COMError(Exception):
        pass
    uia = CheckingUIA(fail_with=COMError("An event was unable to invoke any of the subscribers"))
    asked = asyncio.run(Desktop(uia).send_message_native("Ravi", "hi", confirm=True))
    assert asked["status"] == "error" and asked["sent"] is False and keys.events == []
    assert "can't check" in asked["message"]
