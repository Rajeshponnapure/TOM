"""Read a window's controls through Windows UI Automation — fast, and safe against apps that re-render.

Measured on the owner's machine (2026-10-29, WhatsApp Desktop 2.26xx, WinUI + WebView2):
  * WhatsApp exposes ~80 identical copies of its page (19,159 elements). A plain FindAll over the
    window took 5.5 s and returned 4,856 matches for 64 real controls.
  * Walking the tree once with a cache request, and skipping a document whose (name, box) was
    already seen, reads the same 64 controls in a fraction of that.
  * While the page re-renders, UI Automation raises COMError -2147220991 ("An event was unable to
    invoke any of the subscribers"). The old code didn't treat that as a UI Automation failure, so
    WhatsApp sends died with "automation failed" and fell back to WhatsApp Web (also failing).
    Every read here retries, then raises UIAError — callers have one exception to handle.
  * Selecting a chat row through SelectionItem/LegacyIAccessible is now a silent no-op in WhatsApp;
    only a real click opens a chat. So callers click `Element.center` and then check the screen.
"""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

Box = Tuple[int, int, int, int]                       # left, top, width, height (physical pixels)

# Controls a person can act on. "item"/"row" are WhatsApp's chat rows; "document" is a web page or editor.
INTERACTIVE = frozenset({
    "button", "edit", "list item", "item", "row", "data item", "tab item", "menu item", "hyperlink", "link",
    "check box", "radio button", "combo box", "toggle button", "split button", "tree item", "menu bar item",
    "slider", "spinner", "document", "cell", "header item",
})


class UIAError(RuntimeError):
    """UI Automation (or the window) is not usable right now; nothing was done."""


def dpi_aware() -> None:
    """Physical pixels everywhere, so UI Automation boxes, screenshots and the mouse agree."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass(frozen=True)
class Element:
    kind: str                 # localized control type: "button", "edit", "row", "text" …
    name: str
    box: Box
    value: str = ""           # an edit's current text (ValuePattern), when exposed
    enabled: bool = True
    password: bool = False
    automation_id: str = ""
    source: str = "uia"       # "uia" or "ocr"

    @property
    def center(self) -> Tuple[int, int]:
        x, y, w, h = self.box
        return x + w // 2, y + h // 2

    @property
    def interactive(self) -> bool:
        return self.kind in INTERACTIVE


# ── windows ────────────────────────────────────────────────────────────────
def _user32():
    return ctypes.windll.user32


def window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _user32().GetWindowTextW(hwnd, buf, 512)
    return buf.value


def window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32().GetClassNameW(hwnd, buf, 256)
    return buf.value


def window_rect(hwnd: int) -> Optional[Box]:
    rect = wintypes.RECT()
    if not _user32().GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, max(rect.right - rect.left, 1), max(rect.bottom - rect.top, 1)


def window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def window_exe(hwnd: int) -> str:
    """The program behind a window, lower-case without ".exe" ("telegram", "whatsapp.root"), or ""."""
    try:
        import psutil
        return os.path.splitext(psutil.Process(window_pid(hwnd)).name())[0].lower()
    except Exception:
        return ""


_SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow",
                 "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland", "XamlExplorerHostIslandWindow"}


def top_windows(include_own: bool = False) -> List[Tuple[int, str]]:
    """Visible, titled, non-minimized top-level windows in Z-order (front first)."""
    if os.name != "nt":
        return []
    user32 = _user32()
    out: List[Tuple[int, str]] = []
    own = os.getpid()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        title = window_title(hwnd).strip()
        if not title or window_class(hwnd) in _SKIP_CLASSES:
            return True
        if not include_own and window_pid(hwnd) == own:
            return True
        rect = window_rect(hwnd)
        if rect and rect[2] > 80 and rect[3] > 60:
            out.append((int(hwnd), title))
        return True
    user32.EnumWindows(_cb, 0)
    return out


def foreground() -> int:
    return int(_user32().GetForegroundWindow()) if os.name == "nt" else 0


def find_window(match: Callable[[int, str], bool]) -> Optional[int]:
    for hwnd, title in top_windows(include_own=True):
        if match(hwnd, title):
            return hwnd
    return None


def find_window_titled(text: str) -> Optional[int]:
    """The front-most window whose title contains `text` (case-insensitive)."""
    want = text.strip().lower()
    return find_window(lambda h, t: want in t.lower()) if want else None


def focus(hwnd: int) -> bool:
    """Bring `hwnd` to the front (restoring it if minimized). True when it is the foreground window."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        from tools.game_autopilot import focus_window
        return bool(focus_window(hwnd))
    except Exception:
        user32 = _user32()
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
        return foreground() == hwnd


# ── UI Automation ──────────────────────────────────────────────────────────
_UIA = {"client": None, "U": None}


def automation():
    """(IUIAutomation, UIAutomationClient module). Raises UIAError when unavailable or disabled."""
    if os.environ.get("TOM_DISABLE_UI_AUTOMATION") == "1":
        raise UIAError("UI Automation is disabled (TOM_DISABLE_UI_AUTOMATION=1).")
    if os.name != "nt":
        raise UIAError("UI Automation needs Windows.")
    if _UIA["client"] is None:
        try:
            import comtypes.client
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as U
            _UIA["client"] = comtypes.client.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)
            _UIA["U"] = U
        except Exception as exc:
            raise UIAError(f"Windows UI Automation is unavailable: {exc}") from None
    return _UIA["client"], _UIA["U"]


def _cache_request(uia, U):
    cr = uia.CreateCacheRequest()
    for prop in (U.UIA_NamePropertyId, U.UIA_LocalizedControlTypePropertyId, U.UIA_BoundingRectanglePropertyId,
                 U.UIA_IsOffscreenPropertyId, U.UIA_IsEnabledPropertyId, U.UIA_IsPasswordPropertyId,
                 U.UIA_AutomationIdPropertyId, U.UIA_ValueValuePropertyId):
        cr.AddProperty(prop)
    return cr


def _cached(el, attr: str, default=None):
    try:
        return getattr(el, attr)
    except Exception:
        return default


def _rect_box(r) -> Optional[Box]:
    try:
        w, h = int(r.right - r.left), int(r.bottom - r.top)
    except Exception:
        return None
    return (int(r.left), int(r.top), w, h) if w > 2 and h > 2 else None


def _intersects(a: Box, b: Box) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _walk(hwnd: int, max_nodes: int, max_depth: int, with_text: bool) -> List[Element]:
    uia, U = automation()
    import comtypes
    root = uia.ElementFromHandle(hwnd)
    cr = _cache_request(uia, U)
    walker = uia.ControlViewWalker
    bounds = window_rect(hwnd) or (0, 0, 1 << 15, 1 << 15)
    seen_docs: set = set()
    out: List[Element] = []
    visited = 0
    stack: List[Tuple[object, int]] = []
    try:
        first = walker.GetFirstChildElementBuildCache(root, cr)
    except comtypes.COMError:
        first = None
    if first is not None:
        stack.append((first, 1))
    while stack and visited < max_nodes:
        node, depth = stack.pop()
        # siblings are pushed first so the child subtree is explored before them (document order)
        try:
            sib = walker.GetNextSiblingElementBuildCache(node, cr)
        except comtypes.COMError:
            sib = None
        if sib is not None:
            stack.append((sib, depth))
        visited += 1
        kind = (_cached(node, "CachedLocalizedControlType", "") or "").strip().lower()
        name = " ".join((_cached(node, "CachedName", "") or "").split())
        box = _rect_box(_cached(node, "CachedBoundingRectangle"))
        offscreen = bool(_cached(node, "CachedIsOffscreen", False))
        if kind == "document" and box is not None:
            key = (name, box)
            if key in seen_docs:
                continue                                   # a duplicate copy of a page: skip its subtree
            seen_docs.add(key)
        if box is not None and not offscreen and _intersects(box, bounds):
            keep = kind in INTERACTIVE and (name or kind in ("edit", "document"))
            keep = keep or (with_text and kind in ("text", "heading", "status") and name)
            if keep:
                out.append(Element(kind=kind, name=name[:200], box=box,
                                   value=str(_cached(node, "CachedValueValue", "") or "")[:500],
                                   enabled=bool(_cached(node, "CachedIsEnabled", True)),
                                   password=bool(_cached(node, "CachedIsPassword", False)),
                                   automation_id=str(_cached(node, "CachedAutomationId", "") or "")))
        if depth < max_depth:
            try:
                child = walker.GetFirstChildElementBuildCache(node, cr)
            except comtypes.COMError:
                child = None
            if child is not None:
                stack.append((child, depth + 1))
    return out


def _dedupe(elements: Sequence[Element]) -> List[Element]:
    """One entry per visible control: drop exact repeats and a row/item pair that is the same thing."""
    out: List[Element] = []
    seen = set()
    for el in elements:
        cx, cy = el.center
        key = (el.name.lower(), round(cx / 12), round(cy / 12))
        if key in seen:
            continue
        seen.add(key)
        out.append(el)
    return out


def snapshot(hwnd: int, *, max_nodes: int = 5000, max_depth: int = 60, with_text: bool = True,
             retries: int = 3) -> List[Element]:
    """The window's visible controls (and, with `with_text`, its visible text), top to bottom.
    Retries through re-renders; raises UIAError when the window can't be read."""
    if not hwnd:
        raise UIAError("There is no window to read.")
    last = ""
    for attempt in range(max(1, retries)):
        try:
            found = _walk(hwnd, max_nodes, max_depth, with_text)
            return sorted(_dedupe(found), key=lambda e: (e.box[1] // 8, e.box[0]))
        except UIAError:
            raise
        except Exception as exc:                          # COMError while the page re-renders, mostly
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(0.4 * (attempt + 1))
    raise UIAError(f"The window's controls couldn't be read ({last}).")


def set_value(hwnd: int, match: Callable[[Element], bool], text: str) -> bool:
    """Set an edit's text through ValuePattern (no keystrokes). False when no such edit takes it."""
    uia, U = automation()
    import comtypes
    root = uia.ElementFromHandle(hwnd)
    cond = uia.CreatePropertyCondition(U.UIA_ControlTypePropertyId, U.UIA_EditControlTypeId)
    for _ in range(3):
        try:
            arr = root.FindAll(U.TreeScope_Descendants, cond)
            for i in range(arr.Length):
                el = arr.GetElement(i)
                box = _rect_box(el.CurrentBoundingRectangle)
                if box is None:
                    continue
                cand = Element(kind="edit", name=" ".join((el.CurrentName or "").split()), box=box)
                if match(cand):
                    pattern = el.GetCurrentPattern(U.UIA_ValuePatternId)
                    if pattern is None:
                        return False
                    pattern.QueryInterface(U.IUIAutomationValuePattern).SetValue(text)
                    return True
            return False
        except comtypes.COMError:
            time.sleep(0.4)
    return False
