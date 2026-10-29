"""The screen agent: TOM reads the screen of any app and decides what to do next.

    result = ScreenAgent().run("send 'on my way' to Ravi", app="Telegram")

Each step: look (UI Automation controls, OCR when the app exposes nothing, and a screenshot with the
controls numbered) → the local vision model picks ONE action as JSON (click 7 / type into 3 / press
enter / scroll / open an app / done / ask the owner) → TOM does it with real mouse and keyboard input →
looks again. It stops when the model says the goal is visibly done, needs something only the owner
knows, gets stuck (the screen stops changing), or runs out of steps.

Safety, as the owner set it (2026-10-27/28: "ask before sending", "warn, then do it if I confirm"):
  * looking is free; ordinary clicks and typing are reversible and audited (tools.hardware_control);
  * anything that commits — Send/Post/Pay/Delete/Submit…, Enter in a message box, Ctrl+Enter, closing
    a window — is shown to the owner with the exact text and the open chat/field, and only runs on yes;
  * TOM never types into a password field and never invents the words of a message;
  * the emergency stop and "stop" end the loop between steps.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from tom_core.computer_use import fields, observe, skills, uia
from tom_core.computer_use.observe import Observation
from tom_core.computer_use.uia import Element

# One step's JSON needs ~100 tokens. Uncapped, the small model once looped until a 3-minute timeout (live run
# 2026-10-29), so a step gets a ceiling 10x what it needs; answers elsewhere stay uncapped.
STEP_TOKENS = 1024
MARK_WIDTH = 896          # the screenshot width the vision model sees (measured: 896 px 7.1 s vs 1280 px 9.9 s)
ACTIONS = ("click", "double_click", "right_click", "type", "key", "scroll_down", "scroll_up",
           "click_xy", "open_app", "wait", "done", "fail", "ask_user")

SCHEMA = {
    "type": "object",
    "properties": {
        "thinking": {"type": "string", "maxLength": 300},
        "action": {"type": "string", "enum": list(ACTIONS)},
        "element": {"type": "integer"},
        "text": {"type": "string"},
        "keys": {"type": "string"},
        "x": {"type": "integer"},
        "y": {"type": "integer"},
    },
    "required": ["thinking", "action"],
}

SYSTEM = (
    "You operate a Windows computer for its owner by looking at the screen, like a careful person. "
    "Each turn you get the goal, what you already did, and the controls on screen with numbers that match "
    "the boxes drawn on the screenshot. Answer with ONE next action as JSON.\n"
    "Actions:\n"
    "- click / double_click / right_click: \"element\" = the control's number.\n"
    "- type: \"element\" = the text field's number, \"text\" = the exact text to enter (TOM clicks the field first).\n"
    "- key: \"keys\" = a key or combo like enter, tab, esc, down, ctrl+f, ctrl+n.\n"
    "- scroll_down / scroll_up: \"element\" = the list or page to scroll (0 = the window).\n"
    "- click_xy: only when the target has no number; \"x\",\"y\" = pixel position on the screenshot.\n"
    "- open_app: \"text\" = the app's name. wait: the screen is still loading.\n"
    "- done: the goal is achieved AND visible on screen; \"text\" = one line saying what you see.\n"
    "- ask_user: you need information only the owner has; \"text\" = the question.\n"
    "- fail: the goal is impossible here; \"text\" = why.\n"
    "Rules: take text (names, numbers, message words) ONLY from the goal — never invent them. If what you need "
    "(a chat, contact, file, setting) is not visible, click the app's search box and type its name. To send a chat "
    "message: open the right chat (its name must be at the top), type the message into the message box, then key "
    "enter — never type into a different chat that happens to be open. Never type into "
    "password fields and never try to sign in: on a login, passkey, password, QR-code or verification screen "
    "answer ask_user. If an action did not change the screen, do something different. Keep \"thinking\" short."
)

_RISKY_WORDS = re.compile(
    r"\b(send|post|publish|submit|pay|buy|purchase|place order|checkout|check out|delete|remove|uninstall|"
    r"erase|format|transfer|confirm|share|upload|reply all|forward|tweet|call|video call|voice call|sign out|"
    r"log out|unsubscribe|accept|agree|install|discard|empty trash|empty recycle)\b", re.I)
_MESSAGE_FIELD = re.compile(r"\b(message|compose|reply|comment|chat|post|tweet|write|caption|say something)\b", re.I)
_SEARCH_FIELD = re.compile(r"\b(search|find|filter|address|url|go to|look up|location)\b", re.I)
_MESSAGING_APPS = re.compile(r"whatsapp|telegram|signal|slack|discord|teams|messenger|instagram|gmail|outlook|"
                             r"linkedin|skype|zoom|wechat|line\b", re.I)
# Sign-in, passkeys, passwords and Windows security prompts are the owner's to answer. Live run 2026-10-29:
# Telegram Web wasn't signed in and the agent clicked "log in with passkey" into a Windows Security dialog.
_SIGN_IN = re.compile(r"\b(log ?in|sign ?in|passkey|security key|password|passcode|two[- ]factor|2fa|"
                      r"verification code|one[- ]time code|otp|scan (?:the )?qr|qr code|captcha|windows hello)\b", re.I)
_SECURITY_WINDOWS = ("windows security", "user account control", "credential", "windows hello")
_RISKY_KEYS = {"ctrl+enter", "alt+f4", "ctrl+w", "delete", "shift+delete", "ctrl+shift+enter", "alt+s"}


@dataclass
class Step:
    n: int
    action: str
    target: str = ""
    text: str = ""
    keys: str = ""
    thinking: str = ""
    result: str = ""
    changed: Optional[bool] = None
    role: str = ""            # for "type": the field's role (fields.SEARCH / MESSAGE / TEXT)

    def short(self) -> str:
        what = {"type": f"type \"{self.text[:60]}\" into \"{self.target[:50]}\"",
                "key": f"press {self.keys}", "open_app": f"open {self.text}"}.get(
            self.action, f"{self.action.replace('_', ' ')} \"{self.target[:60]}\"" if self.target else self.action)
        return what


@dataclass
class RunResult:
    status: str
    message: str
    steps: List[Step] = field(default_factory=list)
    app: str = ""
    trace_dir: str = ""
    verified: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "message": self.message, "app": self.app, "trace_dir": self.trace_dir,
                "verified": self.verified, "response_type": "screen_task",
                "steps": [s.short() + (" [Laya]" if s.thinking.startswith("Laya") else "")
                          + (f" → {s.result}" if s.result else "") for s in self.steps]}


def sign_in_wall(goal: str, obs: Observation, el: Optional[Element]) -> str:
    """Why TOM must stop and hand over to the owner (a sign-in or security screen), or "".
    Not when the owner's goal is itself about signing in — then the approval gate still applies."""
    if _SIGN_IN.search(goal or ""):
        return ""
    title = (obs.title or "").lower()
    if any(w in title for w in _SECURITY_WINDOWS):
        return f"A Windows security prompt (\"{obs.title}\") is open — that's yours to answer, so I stopped."
    if el is not None and _SIGN_IN.search(el.name or ""):
        return (f"{obs.title or 'The app'} wants you to sign in (it shows \"{el.name[:60]}\"). I don't sign in "
                "for you — please sign in, then ask me again.")
    hits = [e.name for e in obs.elements if e.name and _SIGN_IN.search(e.name) and len(e.name) < 60]
    controls = [e for e in obs.elements if e.interactive]
    if len(hits) >= 2 and len(controls) <= 25:            # a login page, not a full app that mentions a password
        return (f"{obs.title or 'The app'} isn't signed in (it shows: {'; '.join(hits[:3])}). Please sign in, "
                "then ask me again.")
    return ""


def _exe(hwnd: int) -> str:
    try:
        return uia.window_exe(hwnd) if hwnd else ""
    except Exception:
        return ""


def point_element(obs: Observation, x: int, y: int) -> Optional[Element]:
    """The smallest control under screen point (x, y), or None."""
    hits = [e for e in obs.elements
            if e.box[0] <= x <= e.box[0] + e.box[2] and e.box[1] <= y <= e.box[1] + e.box[3]]
    return min(hits, key=lambda e: e.box[2] * e.box[3]) if hits else None


def risk_of(decision: Dict[str, Any], el: Optional[Element], obs: Observation, last_typed: Optional[Step]) -> str:
    """Why this action needs the owner's yes (a one-line description), or "" when it's an ordinary step.

    Safety incident 2026-10-29 (live dry runs): two test lines reached the owner's own Telegram "Saved
    Messages" without approval — (1) Enter after text had landed in the message box was not treated as a
    send because neither the title nor the field said so; (2) a coordinate click hit Telegram's UNNAMED send
    arrow and coordinate clicks were never checked. So now: Enter after typing asks unless the field is a
    known search box; unnamed buttons and unidentifiable coordinate clicks ask while text is pending."""
    action = decision.get("action", "")
    pending = last_typed is not None and last_typed.role != fields.SEARCH
    # a messaging app (by title OR program: Telegram titles its window with the chat name) may hold a draft
    # from before this run, so its send controls are treated as live even with nothing typed now
    messaging = bool(_MESSAGING_APPS.search(obs.title or "") or _MESSAGING_APPS.search(_exe(obs.hwnd)))
    searched_last = last_typed is not None and last_typed.role == fields.SEARCH
    if action in ("click", "double_click", "click_xy"):
        if el is not None and _RISKY_WORDS.search(el.name or ""):
            return f"click \"{el.name[:80]}\""
        if (pending or (messaging and not searched_last)) and (el is None or not el.name.strip()):
            what = "an unlabelled button" if el is not None else "a spot on the screen I can't identify"
            typed = f" while \"{last_typed.text[:80]}\" is typed" if last_typed is not None else ""
            return f"click {what}{typed} (it may be Send)"
    if action == "key":
        keys = _norm_keys(decision.get("keys", ""))
        if keys in _RISKY_KEYS:
            return f"press {keys}"
        if keys in ("enter", "shift+enter", "alt+enter") and (last_typed is not None or messaging):
            if searched_last:
                return ""                                    # Enter in a known search box finds; it sends nothing
            what = f"after typing \"{last_typed.text[:120]}\"" if last_typed is not None else "in a messaging app"
            return f"press Enter {what} (this may send it)"
    return laya_risk(decision, el, obs, last_typed)


def laya_risk(decision: Dict[str, Any], el: Optional[Element], obs: Observation, last_typed: Optional[Step]) -> str:
    """Laya's second opinion (tom_core.decide) for clicks and Enter the word rules let through. It can only
    ADD an approval, never remove one; off or unsure → no extra question."""
    action = decision.get("action", "")
    keys = _norm_keys(decision.get("keys", ""))
    # buttons only: rows, tabs and list items are navigation (live run: "All chats" was flagged as final)
    if not ((action in ("click", "double_click") and el is not None and el.name and el.kind in ("button", "split button"))
            or (action == "key" and keys == "enter")):
        return ""
    from tom_core import decide
    what = f"click the {el.kind} \"{el.name[:100]}\"" if action != "key" and el is not None else "press Enter"
    state = (f"App window: \"{obs.title}\". Next action: {what}."
             + (f" Text just typed: \"{last_typed.text[:150]}\" into \"{last_typed.target[:60]}\"." if last_typed else ""))
    p = decide.yes_no(state, "Will this action send, post, pay, buy, delete, submit or share something, "
                             "so that it cannot be undone?", context="screen:risk")
    return f"{what} (my decision model flagged it as final)" if p is not None and p >= 0.85 else ""


def laya_done(goal: str, obs: Observation) -> Optional[float]:
    """Laya's probability that the screen's text shows `goal` done (None when Laya is off)."""
    from tom_core import decide
    return decide.yes_no(f"Goal: {goal}\nWindow: \"{obs.title}\"\nOn screen:\n{obs.listing(60)}",
                         "Does the screen show that the goal has been completed?", context="screen:done")


def _norm_keys(keys: str) -> str:
    parts = [p.strip().lower() for p in re.split(r"[+\s]+", keys or "") if p.strip()]
    alias = {"return": "enter", "control": "ctrl", "escape": "esc", "del": "delete", "win": "winleft"}
    return "+".join(alias.get(p, p) for p in parts)


def _gate(summary: str, payload: Dict[str, Any]) -> bool:
    """The owner's yes for this exact commit (the policy engine asks through TOM's approval dialog)."""
    from tom_core.policy.engine import ActionClass
    from tom_core.tools.guard import enforce
    return enforce("screen.commit", ActionClass.DESTRUCTIVE_OR_EXTERNAL, payload=payload,
                   approval_action="screen_commit", summary=summary, risk_level="high").allowed


class Hands:
    """Real input through tools.hardware_control (policy-checked and audited). Tests use a fake."""

    def __init__(self):
        from tools.hardware_control import HardwareControl
        self.hw = HardwareControl()

    def click(self, x: int, y: int, button: str = "left", double: bool = False) -> bool:
        if double:
            r = self.hw.double_click(x, y)
        elif button == "right":
            r = self.hw.right_click(x, y)
        else:
            r = self.hw.click(x, y)
        return r.get("status") == "success"

    def type(self, text: str) -> bool:
        from tom_core.screen_control import ScreenControl
        return ScreenControl(hardware=self.hw).type_text(text).get("status") == "success"

    def key(self, keys: str) -> bool:
        parts = [p for p in keys.split("+") if p]
        r = self.hw.hotkey(*parts) if len(parts) > 1 else self.hw.press_key(parts[0])
        return r.get("status") == "success"

    def scroll(self, clicks: int, x: int, y: int) -> bool:
        return self.hw.scroll(clicks, x, y).get("status") == "success"

    def open_app(self, name: str) -> bool:
        import asyncio
        from tools.os_tools import OSTools
        try:
            return asyncio.run(OSTools().open_application(name)).get("status") == "success"
        except Exception:
            return False


def step_schema(obs: Observation) -> Dict[str, Any]:
    """The answer format for this screen: no click_xy when there are numbered controls to click (the small
    model's coordinates mostly missed — live run 2026-10-29)."""
    if len(obs.elements) < 5:
        return SCHEMA
    import copy
    schema = copy.deepcopy(SCHEMA)
    schema["properties"]["action"]["enum"] = [a for a in ACTIONS if a != "click_xy"]
    return schema


def default_decide(goal: str, obs: Observation, history: List[Step], hints: str, step: int,
                   max_steps: int, model: str = "") -> Dict[str, Any]:
    """Ask the local vision model (or, with none installed, the text model on the control list)."""
    from tom_core import vision
    done = "\n".join(f"{s.n}. {s.short()}" + (f" → {s.result}" if s.result else "") for s in history[-8:]) or "(none yet)"
    prompt = (f"GOAL: {goal}\nWINDOW: \"{obs.title}\"\nSTEP {step} of {max_steps}\n"
              + (f"WHAT WORKED BEFORE IN THIS APP:\n{hints}\n" if hints else "")
              + f"WHAT YOU DID SO FAR:\n{done}\n"
              + f"CONTROLS ON SCREEN (numbers match the boxes on the screenshot):\n{obs.listing()}\n"
              + "Reply with the JSON for the ONE next action.")
    from tom_core.resources import model_router
    kind = "messaging" if re.search(r"(send|message|text|reply|dm|chat|email|mail|tell)", goal, re.I) else "screen"
    seeing = model or model_router.vision_for(kind)
    if seeing:
        png = obs.marked_png(MARK_WIDTH)
        schema = step_schema(obs)
        return vision.ask(prompt, [png] if png else [], model=seeing, schema=schema, system=SYSTEM,
                          max_tokens=STEP_TOKENS, timeout=90)
    text_model = os.environ.get("OLLAMA_MODEL", "").strip() or "qwen3:8b"
    return vision.ask(prompt, [], model=text_model, schema=SCHEMA, system=SYSTEM, max_tokens=STEP_TOKENS, timeout=90)


_TARGET_RX = (
    re.compile(r"\bto\s+(?P<t>[^\"]+?)\s+(?:in|on|via|using)\s+[\w .+&'-]{2,30}\s*$", re.I),   # … to Ravi in Telegram
    re.compile(r"\b(?:open|find|go to|search for)\s+(?:the\s+)?(?:chat|conversation|contact|group|channel)\s+"
               r"(?:with|named|called|for)?\s*(?P<t>.+?)\s*$", re.I),
    re.compile(r"\b(?:message|text|tell|dm|reply to|write to)\s+(?P<t>[\w@.+'-]+(?:\s+[\w@.+'-]+){0,2}?)\s+"
               r"(?:saying|that|to say|:)", re.I),                                                     # message ravi saying …
    re.compile(r"\bto\s+(?P<t>[^\"]+?)\s*$", re.I),                                              # … to Ravi
)


def goal_target(goal: str) -> str:
    """The chat/contact a goal is about ("… to Saved Messages in Telegram" → "Saved Messages"), or ""."""
    text = re.sub(r"\"[^\"]*\"", " ", goal or "")              # the message itself is not the target
    for rx in _TARGET_RX:
        m = rx.search(text)
        if m:
            t = re.sub(r"[.!?]+$", "", m.group("t")).strip()
            t = re.sub(r"^(?:the|my)\s+", "", t, flags=re.I)
            if 1 <= len(t.split()) <= 5:
                return t
    return ""


def quoted_message(goal: str) -> str:
    """The message words of a goal ('Send the message "on my way" to Ravi' → 'on my way'), or ""."""
    import re as _re
    m = _re.search(r"\"([^\"]+)\"", goal or "")
    return m.group(1).strip() if m else ""


def wrong_box(goal: str, text: str, field_role: str) -> str:
    """Why typing `text` into a field with this role is a mistake, or "" (owner 2026-10-29: tell the search
    box from the message box). The message never goes into a search box; a contact's name never goes into
    a message box (that would send their name to whoever's chat is open)."""
    msg, target = quoted_message(goal), goal_target(goal)
    t = (text or "").strip().lower()
    if field_role == fields.SEARCH and msg and t == msg.lower() and t != target.lower():
        return "that's the search box — the message goes into the message box of the right chat"
    if field_role == fields.MESSAGE and target and t == target.lower() and t != msg.lower():
        return f"that's the message box — search for \"{target}\" in the search box first"
    return ""


def search_first(goal: str, obs: Observation, history: List[Step]) -> Optional[Dict[str, Any]]:
    """If the goal names a chat/contact that isn't on screen and the app has a search box, type the name there.
    A rule, not a guess: in the live run the small vision model wandered (Unread, All chats) instead."""
    target = goal_target(goal)
    if not target:
        return None
    want = target.lower()
    if any(s.action == "type" and s.text.lower() == want for s in history):
        return None                                                  # already searched for it
    visible = [e for e in obs.elements if e.kind != "edit" and want in e.name.lower()]
    if visible or chat_open(target, obs):
        return None
    for i, e in enumerate(obs.elements, 1):
        if e.kind == "edit" and not e.password and fields.role(e, obs.window) == fields.SEARCH:
            return {"thinking": f"'{target}' isn't on screen: searching for it", "action": "type", "element": i,
                    "text": target}
    return None


def chat_open(target: str, obs: Observation) -> bool:
    """Is the chat named `target` the one open? Its name is in the window title (Telegram) or in the header
    band above the conversation, or the message box names it ("Type a message to Ravi" in WhatsApp)."""
    want = (target or "").strip().lower()
    if not want:
        return False
    if want in (obs.title or "").lower():
        return True
    header_band = obs.window[1] + obs.window[3] * 0.15
    for e in obs.elements:
        name = (e.name or "").lower()
        if e.kind == "edit" and fields.role(e, obs.window) == fields.MESSAGE and want in name:
            return True
        if e.kind in ("text", "heading", "button") and e.box[1] < header_band and name.strip(" \u200e") == want:
            return True
    return False


_PLACEHOLDER = re.compile(r"^(?:write|type) a message|^message\b|^send a message|^aa$", re.I)


def message_box(obs: Observation, msg: str = "") -> int:
    """The number of the open chat's message box, or 0. UI Automation first; when the app doesn't expose it
    (Telegram, some states — live run 2026-10-29), the OCR-read placeholder ("Write a message...") or the
    draft holding `msg` along the bottom of the chat stands in for it (clicking it focuses the box)."""
    for i, e in enumerate(obs.elements, 1):
        if e.kind == "edit" and not e.password and fields.role(e, obs.window) == fields.MESSAGE:
            return i
    bottom = obs.window[1] + obs.window[3] * 0.8
    for i, e in enumerate(obs.elements, 1):
        if e.source == "ocr" and e.box[1] > bottom and (
                _PLACEHOLDER.search(e.name.strip()) or (msg and msg.lower()[:30] in e.name.lower())):
            return i
    return 0


def messaging_rule(goal: str, obs: Observation, history: List[Step]) -> Optional[Dict[str, Any]]:
    """The last mile of sending a chat message, as rules: in the right chat, type the goal's message into the
    message box, then press Enter (which the approval gate still stops for the owner's yes). Live run
    2026-10-29: the small vision model typed the message, then clicked around instead of pressing Enter."""
    msg, target = quoted_message(goal), goal_target(goal)
    if not msg or not target or not chat_open(target, obs):
        return None
    box = message_box(obs, msg)
    if not box:
        return None
    last_type = next((s for s in reversed(history) if s.action == "type" and not s.result.startswith("not typed")), None)
    pressed = any(s.action == "key" and s.keys == "enter" and (last_type is None or s.n > last_type.n) for s in history)
    in_box = obs.elements[box - 1]
    already = msg.lower() in f"{in_box.value} {in_box.name}".lower()        # e.g. a draft left in the box
    typed_now = last_type is not None and last_type.role == fields.MESSAGE and last_type.text == msg
    if (typed_now or already) and not pressed:
        return {"thinking": f"the message is in {target}'s message box: send it", "action": "key", "keys": "enter",
                "_typed": msg}
    if not already and not any(s.action == "type" and s.text == msg and s.role == fields.MESSAGE for s in history):
        return {"thinking": f"{target}'s chat is open: typing the message", "action": "type", "element": box, "text": msg}
    return None


FAST_MIN_CONF = 0.6      # measured 2026-10-29: Laya was right when >= ~0.6 sure, and unsure (0.1-0.3) when wrong


def laya_fast(goal: str, obs: Observation, history: List[Step]) -> Optional[Dict[str, Any]]:
    """System 1: Laya picks the control to click straight from what's on screen (UI Automation + OCR), in
    ~0.1-0.2 s instead of the vision model's ~7 s. Returns a click decision only when Laya is confident;
    None hands the step to the vision model. Never types, never presses keys — words come from the
    owner's request, and only the vision model composes those steps."""
    from tom_core import decide
    try:
        min_conf = float(os.environ.get("TOM_LAYA_FAST_CONF", FAST_MIN_CONF))
    except ValueError:
        min_conf = FAST_MIN_CONF
    tried = {s.target for s in history[-2:] if s.action == "click"}
    options: Dict[str, str] = {}
    numbers: Dict[str, int] = {}
    for i, e in enumerate(obs.elements, 1):
        if not (e.interactive or e.source == "ocr") or not e.name or e.name in tried or e.password or not e.enabled:
            continue
        label = f"[{i}] {e.kind} {e.name[:70]}"
        options[label] = f"{e.kind} \"{e.name[:90]}\""
        numbers[label] = i
        if len(options) >= 40:
            break
    if len(options) < 2:
        return None
    done = "; ".join(s.short() for s in history[-4:]) or "nothing yet"
    d = decide.choose(f"Goal: {goal}\nApp window: \"{obs.title}\"\nDone so far: {done}",
                      "Which control on the screen should be clicked next to reach the goal?",
                      options, context=f"screen:click:{skills.app_key(obs.title)}", min_conf=min_conf)
    if not d:
        return None
    # Evidence: the control must share a word with the goal ("Hima" for "open Hima's chat"). Live run
    # 2026-10-29: for "send … to Saved Messages" Laya picked "Unread" — a confident guess with nothing in
    # common with the request. Without shared words the vision model decides instead.
    picked = obs.element(numbers[d.choice])
    target = goal_target(goal)
    msg = quoted_message(goal)
    evidence = _content_words(target) if target else _content_words(goal.replace(msg, " ") if msg else goal)
    # a row like "Cinema Gang, 35 new messages" once passed for "… to Saved Messages" on the word "messages":
    # with a named target, all its words must be in the control's name
    have = _content_words(picked.name) if picked is not None else set()
    ok = bool(evidence) and (evidence <= have if target else bool(evidence & have))
    if picked is None or not ok:
        return None
    return {"thinking": f"Laya picked it ({d.confidence:.0%} sure)", "action": "click",
            "element": numbers[d.choice], "fast": True}


_STOP_WORDS = {"the", "a", "an", "to", "in", "on", "of", "for", "and", "or", "my", "me", "with", "at", "it", "is",
               "open", "click", "send", "message", "messages", "app", "please", "this", "that", "from", "by", "into",
               "then", "new", "chat", "chats"}


def _content_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in _STOP_WORDS}


class ScreenAgent:
    def __init__(self, *, decide: Optional[Callable[..., Dict[str, Any]]] = None, hands: Any = None,
                 look: Optional[Callable[[int], Observation]] = None, approve: Optional[Callable[[str, Dict], bool]] = None,
                 model: str = "", max_steps: int = 15, settle: float = 0.9, stop: Optional[threading.Event] = None,
                 trace_dir: str = "", learn: bool = True,
                 fast: Optional[Callable[[str, Observation, List[Step]], Optional[Dict[str, Any]]]] = None,
                 rules: Optional[bool] = None):
        self._decide = decide or (lambda *a, **k: default_decide(*a, **k, model=model))
        # Laya first (System 1), the vision model when Laya isn't sure (System 2). decide= in tests means
        # "use exactly this decider", so the fast path is then off unless a fast= is given too.
        self._fast = fast if fast is not None else (None if decide is not None else laya_fast)
        self._rules = rules if rules is not None else decide is None     # scripted tests opt in explicitly
        self._hands = hands
        self._look = look or observe.look
        self._approve = approve or _gate
        self.max_steps = max(1, min(int(max_steps), 40))
        self.settle = settle
        self.stop = stop or threading.Event()
        self.trace_dir = trace_dir
        self.learn = learn
        self._before: set = set()
        self._opened: List[str] = []         # apps TOM opened during this run (their windows may be followed)

    # ── which window ───────────────────────────────────────────────────────
    def _hands_(self):
        if self._hands is None:
            self._hands = Hands()
        return self._hands

    def _target(self, app: str) -> int:
        """The app's window (opening the app if needed), else the front-most window that isn't TOM's."""
        if app:
            hwnd = self._app_window(app)
            if not hwnd:
                self._hands_().open_app(app)
                end = time.monotonic() + 25
                while not hwnd and time.monotonic() < end and not self.stop.is_set():
                    time.sleep(0.7)
                    hwnd = self._app_window(app)
            if hwnd:
                uia.focus(hwnd)
                time.sleep(0.6)
            return hwnd or 0
        wins = uia.top_windows()
        return wins[0][0] if wins else 0

    @staticmethod
    def _app_window(app: str) -> int:
        """The app's own window: a title equal to / starting with the app's name first, and a browser's
        "<app> Web" window only when asked for (the live run grabbed "Telegram Web" over Telegram Desktop)."""
        want = app.strip().lower()
        squashed = want.replace(" ", "")
        # Match the program as well as the title: Telegram Desktop titles its window with the open chat's name
        # ("(36) Cinema Gang – (6997)"), so a title search never found it (live run 2026-10-29).
        wins = []
        for h, t in uia.top_windows():
            exe = uia.window_exe(h)
            by_exe = bool(exe) and (squashed in exe.replace(" ", "") or exe.split(".")[0] == squashed)
            if want in t.lower() or by_exe:
                wins.append((h, t, by_exe))
        if not wins:
            return 0

        def rank(item):
            t, by_exe = item[1].lower(), item[2]
            web = not by_exe and ("web" in t.split() or "- google chrome" in t or "- brave" in t
                                  or "- microsoft edge" in t) and "web" not in want
            return (web, not (by_exe or t == want or t.startswith(want) or t.endswith(f"- {want}")), len(t))
        best = min(wins, key=rank)
        return 0 if rank(best)[0] else best[0]      # only web windows: open the desktop app instead

    def _follow(self, hwnd: int) -> int:
        """Keep working in the app: follow a dialog or window it opened (same process, or a window that
        appeared during this run); never TOM's own window, and never an unrelated app the owner is using."""
        fg = uia.foreground()
        if fg and fg != hwnd and uia.window_pid(fg) != os.getpid() and uia.window_title(fg).strip():
            same_app = hwnd and uia.window_pid(fg) == uia.window_pid(hwnd)
            exe = uia.window_exe(fg)
            opened_now = fg not in self._before and any(a.replace(" ", "") in exe for a in self._opened if exe)
            # live run 2026-10-29: following "any new foreground window" walked into the owner's Chrome/Gmail
            if same_app or opened_now:
                return fg
        if hwnd and fg != hwnd:
            uia.focus(hwnd)
        return hwnd

    # ── the loop ───────────────────────────────────────────────────────────
    def run(self, goal: str, app: str = "") -> RunResult:
        from tom_core.policy.engine import get_policy
        goal = (goal or "").strip()
        if not goal:
            return RunResult("needs_input", "What should I do on the screen?")
        uia.dpi_aware()
        self._before = {h for h, _t in uia.top_windows(include_own=True)}
        hwnd = self._target(app)
        if not hwnd:
            return RunResult("error", f"I couldn't find or open {app or 'a window to work in'}.", app=app)
        history: List[Step] = []
        app_title = uia.window_title(hwnd) or app
        hint = skills.hints(app or app_title, goal)
        last_print = ""
        unchanged = 0
        last_typed: Optional[Step] = None
        result: Optional[RunResult] = None
        for n in range(1, self.max_steps + 1):
            if self.stop.is_set():
                result = RunResult("cancelled", "Stopped on request.")
                break
            if get_policy().halted:
                result = RunResult("cancelled", "Emergency stop is on, so I stopped.")
                break
            hwnd = self._follow(hwnd)
            obs = self._look(hwnd)
            if history:
                history[-1].changed = obs.fingerprint() != last_print
                if history[-1].action not in ("wait",):
                    unchanged = 0 if history[-1].changed else unchanged + 1
                if not history[-1].changed and not history[-1].result:
                    history[-1].result = "nothing visible changed"
            last_print = obs.fingerprint()
            self._save_trace(n, obs)
            if unchanged >= 4:
                result = RunResult("error", "I got stuck: my last few actions didn't change anything on the screen.")
                break
            decision = None
            last_fast_failed = bool(history) and history[-1].thinking.startswith("Laya") and history[-1].changed is False
            if self._rules:
                decision = messaging_rule(goal, obs, history) or search_first(goal, obs, history)
            if decision is None and self._fast is not None and not last_fast_failed:
                try:
                    decision = self._fast(goal, obs, history)
                except Exception:
                    decision = None
            try:
                if decision is None:
                    decision = self._decide(goal, obs, history, hint, n, self.max_steps)
            except Exception as exc:
                result = RunResult("error", f"The vision model couldn't decide a step ({exc}).")
                break
            if not isinstance(decision, dict):
                result = RunResult("error", "The vision model gave no usable action.")
                break
            action = str(decision.get("action", "")).strip().lower()
            text = str(decision.get("text", "") or "")
            el = obs.element(int(decision.get("element") or 0)) if str(decision.get("element", "")).lstrip("-").isdigit() else None
            step = Step(n=n, action=action, target=el.name if el else "", text=text,
                        keys=_norm_keys(str(decision.get("keys", "") or "")), thinking=str(decision.get("thinking", ""))[:200])
            if action == "done":
                history.append(step)
                p = laya_done(goal, obs)
                verified = p is not None and p >= 0.7
                note = "" if p is None else (" My decision model agrees the screen shows it's done." if verified
                                             else " My decision model isn't sure the screen shows it — please check.")
                result = RunResult("success", (text or "Done.") + note, verified=verified)
                break
            if action == "ask_user":
                history.append(step)
                result = RunResult("needs_input", text or "I need more information to continue.")
                break
            if action == "fail":
                history.append(step)
                result = RunResult("error", text or "I couldn't do that here.")
                break
            if action not in ACTIONS:
                step.result = f"unknown action '{action}'"
                history.append(step)
                continue
            wall = sign_in_wall(goal, obs, el)
            if wall:
                history.append(step)
                result = RunResult("needs_input", wall)
                break
            ocr_box = el is not None and el.source == "ocr" and message_box(obs, quoted_message(goal)) == \
                obs.elements.index(el) + 1
            if action == "type" and el is not None and el.kind not in ("edit", "document", "combo box") and not ocr_box:
                step.result = f"not typed: \"{el.name[:40]}\" is a {el.kind}, not a text field"
                history.append(step)
                continue
            if action == "type" and el is not None:
                step.role = fields.MESSAGE if ocr_box else fields.role(el, obs.window)
                why = wrong_box(goal, text, step.role)
                if why:
                    step.result = f"not typed: {why}"
                    history.append(step)
                    continue
            if action == "type" and el is not None and el.password:
                history.append(step)
                result = RunResult("needs_input", "That's a password field — I don't type passwords. Please enter it yourself, then ask me to continue.")
                break
            if decision.get("_typed") and last_typed is None:
                last_typed = Step(n=n, action="type", target="message box", text=decision["_typed"], role=fields.MESSAGE)
            if action == "click_xy":
                px, py = self._xy(decision, obs)
                el = point_element(obs, px, py)
                step.target = el.name if el is not None else f"({px}, {py})"
            risk = risk_of(decision, el, obs, last_typed)
            if risk:
                summary = (f"TOM wants to {risk} in \"{obs.title}\".\nGoal: {goal}"
                           + (f"\nTyped text: \"{last_typed.text[:200]}\" into \"{last_typed.target[:80]}\"" if last_typed else "")
                           + "\nThis can't be undone once it happens.")
                if not self._approve(summary, {"app": obs.title, "action": risk, "goal": goal,
                                               "text": last_typed.text if last_typed else ""}):
                    history.append(step)
                    result = RunResult("cancelled", f"You didn't approve \"{risk}\", so I stopped before doing it.")
                    break
            step.result = self._act(step, decision, el, obs)
            history.append(step)
            if risk and last_typed is not None and last_typed.role == fields.MESSAGE:
                sent_text = last_typed.text
                time.sleep(self.settle)
                after = self._look(hwnd)
                if self._shows_sent(after, sent_text):
                    # the approved message is now in the chat: finished — no more clicking around
                    # (live run 2026-10-29 kept clicking for three steps after the send)
                    history.append(Step(n=n + 1, action="done", text="the message shows in the chat"))
                    result = RunResult("success", f"Sent \"{sent_text[:80]}\" in {after.title} — I can see it in the chat.",
                                       verified=True)
                    break
            if action == "type":
                last_typed = step
            elif (action == "key" and step.keys == "enter") or risk:
                last_typed = None
            time.sleep(self.settle if action != "wait" else 2.0)
        if result is None:
            result = RunResult("error", f"I used all {self.max_steps} steps without finishing.")
        result.steps, result.app, result.trace_dir = history, app_title, self.trace_dir
        self._learn(app or app_title, goal, result)
        return result

    @staticmethod
    def _xy(decision: Dict[str, Any], obs: Observation) -> tuple:
        """Screen point for a click_xy: the model saw the window scaled to at most MARK_WIDTH px wide."""
        shown_w = min(MARK_WIDTH, obs.image.width) if obs.image is not None else obs.window[2]
        scale = obs.window[2] / max(1, shown_w)
        try:
            dx, dy = int(decision.get("x") or 0), int(decision.get("y") or 0)
        except (TypeError, ValueError):
            dx, dy = 0, 0
        return obs.window[0] + int(dx * scale), obs.window[1] + int(dy * scale)

    @staticmethod
    def _shows_sent(obs: Observation, text: str) -> bool:
        """Is `text` on screen outside every text field (a chat bubble or the chat list's preview)?"""
        want = " ".join((text or "").split()).lower()[:40]
        if not want:
            return False
        boxes = [e.box for e in obs.elements if e.kind == "edit"]

        def inside(e):
            cx, cy = e.center
            return any(x <= cx <= x + w and y <= cy <= y + h for x, y, w, h in boxes)
        return any(e.kind != "edit" and not inside(e) and want in " ".join(e.name.split()).lower()
                   for e in obs.elements)

    def _act(self, step: Step, decision: Dict[str, Any], el: Optional[Element], obs: Observation) -> str:
        hands = self._hands_()
        action = step.action
        if action in ("click", "double_click", "right_click"):
            if el is None:
                return "no such control number"
            x, y = el.center
            ok = hands.click(x, y, button="right" if action == "right_click" else "left", double=action == "double_click")
            return "" if ok else "the click was refused"
        if action == "click_xy":
            x, y = self._xy(decision, obs)
            if not (obs.window[0] <= x <= obs.window[0] + obs.window[2] and obs.window[1] <= y <= obs.window[1] + obs.window[3]):
                return "that position is outside the window"
            return "" if hands.click(x, y) else "the click was refused"
        if action == "type":
            if not step.text:
                return "nothing to type"
            if el is not None:
                hands.click(*el.center)
                time.sleep(0.3)
            return "" if hands.type(step.text) else "typing was refused"
        if action == "key":
            if not step.keys:
                return "no key given"
            return "" if hands.key(step.keys) else "the key press was refused"
        if action in ("scroll_down", "scroll_up"):
            x, y = el.center if el is not None else (obs.window[0] + obs.window[2] // 2, obs.window[1] + obs.window[3] // 2)
            return "" if hands.scroll(-5 if action == "scroll_down" else 5, x, y) else "scrolling was refused"
        if action == "open_app":
            self._opened.append(step.text.strip().lower())
            return "" if hands.open_app(step.text) else f"couldn't open {step.text}"
        return ""

    def _save_trace(self, n: int, obs: Observation) -> None:
        if not self.trace_dir or obs.image is None:
            return
        try:
            os.makedirs(self.trace_dir, exist_ok=True)
            with open(os.path.join(self.trace_dir, f"step_{n:02d}.png"), "wb") as fh:
                fh.write(obs.marked_png(1600))
            with open(os.path.join(self.trace_dir, f"step_{n:02d}.txt"), "w", encoding="utf-8") as fh:
                fh.write(f"{obs.title}\n{obs.listing()}\n")
        except Exception:
            pass

    def _learn(self, app: str, goal: str, result: RunResult) -> None:
        if not self.learn or result.status not in ("success", "error"):
            return
        steps = [s.short() for s in result.steps if s.action not in ("done", "wait", "fail")]
        try:
            skills.remember(app, goal, steps, ok=result.status == "success", note=result.message)
        except Exception:
            pass
        if self.trace_dir:
            try:
                with open(os.path.join(self.trace_dir, "run.json"), "w", encoding="utf-8") as fh:
                    json.dump(result.as_dict(), fh, indent=1, ensure_ascii=False)
            except Exception:
                pass


def run_task(goal: str, app: str = "", **kwargs) -> Dict[str, Any]:
    """Entry point for the agent: run one screen task and return a TOM result dict."""
    from tools.project_paths import workspace_path
    kwargs.setdefault("trace_dir", str(workspace_path("screen_agent", "last_run")))
    trace = kwargs["trace_dir"]
    if trace and os.path.isdir(trace):
        for name in os.listdir(trace):
            if name.startswith("step_") or name == "run.json":
                try:
                    os.remove(os.path.join(trace, name))
                except OSError:
                    pass
    res = ScreenAgent(**kwargs).run(goal, app).as_dict()
    if res["status"] == "success":
        res["message"] = (f"{res['message']} (I worked in {res['app'] or 'the app'} by reading the screen: "
                          f"{len(res['steps'])} step(s). Screenshots of every step: {res['trace_dir']})")
    return res
