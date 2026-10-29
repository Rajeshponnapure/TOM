"""One look at the screen: which window is in front, what it is made of, and a picture of it.

Controls come from UI Automation (exact names and boxes). Apps that expose little — games, canvas
apps, some Electron builds — get Tesseract OCR lines instead, so there is always something to point
at. Every control gets a number; the screenshot sent to the vision model has those numbers drawn on
it ("set of marks"), so a small local model answers "click 7" instead of guessing pixel positions.
"""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from tom_core.computer_use import uia
from tom_core.computer_use.uia import Box, Element

MAX_ELEMENTS = 90           # what fits in a small model's prompt without crowding out the goal
MIN_UIA_CONTROLS = 4        # fewer named controls than this → the app is opaque; read it with OCR


@dataclass
class Observation:
    hwnd: int
    title: str
    window: Box
    elements: List[Element] = field(default_factory=list)
    image: object = None                    # PIL.Image of the window (None in tests without a screen)
    source: str = "uia"                     # "uia", "ocr" or "uia+ocr"

    def element(self, number: int) -> Optional[Element]:
        return self.elements[number - 1] if 1 <= number <= len(self.elements) else None

    def listing(self, limit: int = MAX_ELEMENTS) -> str:
        """The numbered controls as the model reads them: [3] button "Send"."""
        rows = []
        for i, e in enumerate(self.elements[:limit], 1):
            extra = ""
            if e.kind == "edit":
                extra = f" (contains: \"{e.value[:60]}\")" if e.value else " (empty)"
                from tom_core.computer_use import fields
                what = fields.label(e, self.window)
                if what:
                    extra += f" [{what}]"
                if e.password:
                    extra += " [password]"
            if not e.enabled:
                extra += " [disabled]"
            name = e.name[:90] if e.name else "(no name)"
            rows.append(f"[{i}] {e.kind} \"{name}\"{extra}")
        return "\n".join(rows) if rows else "(no readable controls)"

    def fingerprint(self) -> str:
        """Changes when what's on screen changes (used to notice that an action did nothing)."""
        h = hashlib.sha1(self.title.encode("utf-8", "ignore"))
        for e in self.elements:
            h.update(f"{e.kind}|{e.name}|{e.value}|{e.box}".encode("utf-8", "ignore"))
        return h.hexdigest()[:16]

    def marked_png(self, max_width: int = 1280) -> bytes:
        """The window with every control's number drawn on it, scaled to `max_width`, as PNG."""
        if self.image is None:
            return b""
        from PIL import ImageDraw, ImageFont
        img = self.image.convert("RGB").copy()
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("arial.ttf", max(14, img.width // 90))
        except Exception:
            font = ImageFont.load_default()
        ox, oy = self.window[0], self.window[1]
        for i, e in enumerate(self.elements[:MAX_ELEMENTS], 1):
            x, y, w, h = e.box[0] - ox, e.box[1] - oy, e.box[2], e.box[3]
            draw.rectangle([x, y, x + w, y + h], outline=(255, 0, 180), width=2)
            label = str(i)
            tw = draw.textlength(label, font=font) if hasattr(draw, "textlength") else 8 * len(label)
            draw.rectangle([x, y, x + tw + 6, y + font.size + 4], fill=(255, 0, 180))
            draw.text((x + 3, y + 1), label, fill=(255, 255, 255), font=font)
        if img.width > max_width:
            img = img.resize((max_width, int(img.height * max_width / img.width)))
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()


def _grab(box: Box):
    """A screenshot of `box` (physical pixels) as a PIL image, or None when there is no screen."""
    try:
        import mss
        from PIL import Image
        x, y, w, h = box
        with mss.mss() as sct:
            raw = sct.grab({"left": int(x), "top": int(y), "width": int(w), "height": int(h)})
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        return None


def _ocr_elements(image, origin: Tuple[int, int]) -> List[Element]:
    """OCR text lines in the window as clickable elements (kind "text", source "ocr")."""
    if image is None:
        return []
    try:
        from tom_core.screen_control import ScreenControl
        sc = ScreenControl(grab=lambda region: image)
        ok, _why = sc.available()
        if not ok:
            return []
        lines = sc.read()
    except Exception:
        return []
    out = []
    for ln in lines:
        text = ln.text.strip()
        if len(text) < 2:
            continue
        x, y, w, h = ln.box
        out.append(Element(kind="text", name=text[:120], box=(x + origin[0], y + origin[1], w, h), source="ocr"))
    return out


def _clip(box: Box, screen: Box) -> Box:
    x1, y1 = max(box[0], screen[0]), max(box[1], screen[1])
    x2 = min(box[0] + box[2], screen[0] + screen[2])
    y2 = min(box[1] + box[3], screen[1] + screen[3])
    return x1, y1, max(1, x2 - x1), max(1, y2 - y1)


def _virtual_screen() -> Box:
    try:
        import ctypes
        u = ctypes.windll.user32
        return u.GetSystemMetrics(76), u.GetSystemMetrics(77), u.GetSystemMetrics(78), u.GetSystemMetrics(79)
    except Exception:
        return 0, 0, 1 << 15, 1 << 15


def _new_text(lines: Sequence[Element], controls: Sequence[Element]) -> List[Element]:
    """OCR lines that add something: not inside a control that already carries the same words."""
    import difflib
    out = []
    for ln in lines:
        cx, cy = ln.center
        words = ln.name.lower()
        covered = False
        for c in controls:
            x, y, w, h = c.box
            if not (x <= cx <= x + w and y <= cy <= y + h):
                continue
            small = h <= max(3 * ln.box[3], 60)   # a button/tab/row, not a big container (Telegram's chat area is one
            if c.kind not in ("document", "pane", "group") and c.interactive and small:   # "item": its composer text was lost)
                covered = True                    # a button/tab/row already names what is drawn on it
                break
            name = c.name.lower()
            if name and (words in name or difflib.SequenceMatcher(None, words, name[:len(words) + 10]).ratio() > 0.6):
                covered = True
                break
        if not covered:
            out.append(ln)
    return out


def look(hwnd: int, *, with_image: bool = True, with_ocr: bool = True, snapshot: Optional[Callable[[int], Sequence[Element]]] = None,
         grab: Optional[Callable[[Box], object]] = None, ocr: Optional[Callable] = None) -> Observation:
    """Observe one window. Tests inject `snapshot`, `grab` and `ocr`; the real ones need Windows."""
    uia.dpi_aware()
    title = uia.window_title(hwnd) if hwnd else ""
    rect = uia.window_rect(hwnd) if hwnd else None
    window = _clip(rect, _virtual_screen()) if rect else (0, 0, 1, 1)
    try:
        controls = list((snapshot or uia.snapshot)(hwnd))
    except uia.UIAError:
        controls = []
    image = (grab or _grab)(window) if with_image else None
    named = [e for e in controls if e.interactive and (e.name or e.kind == "edit")]
    source = "uia"
    elements = controls
    # OCR reads EVERYTHING written in the window (owner, 2026-10-29: "everything on the screen should be
    # analysed") — in-game text, canvas apps, images of text that UI Automation can't name. Lines a
    # control already names are dropped; the rest are added as clickable text.
    extra = _new_text((ocr or _ocr_elements)(image, (window[0], window[1])) if with_ocr else [], controls)
    if len(named) < MIN_UIA_CONTROLS:
        elements = named + extra          # an opaque app: its few controls plus what OCR reads
        source = "uia+ocr" if named else ("ocr" if extra else "uia")
    elif extra:
        elements = controls + extra
        source = "uia+ocr"
    # the window frame (Minimize/Maximize/Close/System menu) is never a step toward a goal — in a live run the
    # vision model picked "Close" on Telegram (2026-10-29); closing an app is an explicit request, not a click
    frame_band = window[1] + 60
    elements = [e for e in elements if not (e.box[1] < frame_band and (
        (e.kind == "button" and e.name.lower() in ("minimize", "minimise", "maximize", "maximise", "restore", "close"))
        or (e.kind == "menu item" and e.name.lower() == "system")))]
    # interactive controls first (that's what gets acted on), then plain text for context
    elements = sorted(elements, key=lambda e: (0 if e.interactive or e.source == "ocr" else 1,
                                               e.box[1] // 8, e.box[0]))[:MAX_ELEMENTS]
    elements.sort(key=lambda e: (e.box[1] // 8, e.box[0]))
    return Observation(hwnd=hwnd, title=title, window=window, elements=elements, image=image, source=source)
