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

from tom_core.computer_use import observe, skills, uia
from tom_core.computer_use.observe import Observation
from tom_core.computer_use.uia import Element

ACTIONS = ("click", "double_click", "right_click", "type", "key", "scroll_down", "scroll_up",
           "click_xy", "open_app", "wait", "done", "fail", "ask_user")

SCHEMA = {
    "type": "object",
    "properties": {
        "thinking": {"type": "string"},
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
    "Rules: take text (names, numbers, message words) ONLY from the goal — never invent them. To send a chat "
    "message: open the right chat, type the message into the message box, then key enter. Never type into "
    "password fields. If an action did not change the screen, do something different. Keep \"thinking\" short."
)

_RISKY_WORDS = re.compile(
    r"\b(send|post|publish|submit|pay|buy|purchase|place order|checkout|check out|delete|remove|uninstall|"
    r"erase|format|transfer|confirm|share|upload|reply all|forward|tweet|call|video call|voice call|sign out|"
    r"log out|unsubscribe|accept|agree|install|discard|empty trash|empty recycle)\b", re.I)
_MESSAGE_FIELD = re.compile(r"\b(message|compose|reply|comment|chat|post|tweet|write|caption|say something)\b", re.I)
_SEARCH_FIELD = re.compile(r"\b(search|find|filter|address|url|go to|look up|location)\b", re.I)
_MESSAGING_APPS = re.compile(r"whatsapp|telegram|signal|slack|discord|teams|messenger|instagram|gmail|outlook|"
                             r"linkedin|skype|zoom|wechat|line\b", re.I)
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
                "steps": [s.short() + (f" → {s.result}" if s.result else "") for s in self.steps]}


def risk_of(decision: Dict[str, Any], el: Optional[Element], obs: Observation, last_typed: Optional[Step]) -> str:
    """Why this action needs the owner's yes (a one-line description), or "" when it's an ordinary step."""
    action = decision.get("action", "")
    if action in ("click", "double_click") and el is not None and _RISKY_WORDS.search(el.name or ""):
        return f"click \"{el.name[:80]}\""
    if action == "key":
        keys = _norm_keys(decision.get("keys", ""))
        if keys in _RISKY_KEYS:
            return f"press {keys}"
        if keys == "enter" and last_typed is not None:
            field_name = last_typed.target or ""
            if _SEARCH_FIELD.search(field_name) and not _MESSAGE_FIELD.search(field_name):
                return ""
            if _MESSAGE_FIELD.search(field_name) or _MESSAGING_APPS.search(obs.title):
                return f"press Enter to send \"{last_typed.text[:120]}\""
    return laya_risk(decision, el, obs, last_typed)


def laya_risk(decision: Dict[str, Any], el: Optional[Element], obs: Observation, last_typed: Optional[Step]) -> str:
    """Laya's second opinion (tom_core.decide) for clicks and Enter the word rules let through. It can only
    ADD an approval, never remove one; off or unsure → no extra question."""
    action = decision.get("action", "")
    keys = _norm_keys(decision.get("keys", ""))
    if not ((action in ("click", "double_click") and el is not None and el.name) or (action == "key" and keys == "enter")):
        return ""
    from tom_core import decide
    what = f"click the {el.kind} \"{el.name[:100]}\"" if action != "key" and el is not None else "press Enter"
    state = (f"App window: \"{obs.title}\". Next action: {what}."
             + (f" Text just typed: \"{last_typed.text[:150]}\" into \"{last_typed.target[:60]}\"." if last_typed else ""))
    p = decide.yes_no(state, "Will this action send, post, pay, buy, delete, submit or share something, "
                             "so that it cannot be undone?", context="screen:risk")
    return f"{what} (my decision model flagged it as final)" if p is not None and p >= 0.75 else ""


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
        png = obs.marked_png(896)              # measured: 896 px 7.1 s vs 1280 px 9.9 s, same choices
        return vision.ask(prompt, [png] if png else [], model=seeing, schema=SCHEMA, system=SYSTEM,
                          max_tokens=300, timeout=120)
    text_model = os.environ.get("OLLAMA_MODEL", "").strip() or "qwen3:8b"
    return vision.ask(prompt, [], model=text_model, schema=SCHEMA, system=SYSTEM, max_tokens=300, timeout=120)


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
    return {"thinking": f"Laya picked it ({d.confidence:.0%} sure)", "action": "click",
            "element": numbers[d.choice], "fast": True}


class ScreenAgent:
    def __init__(self, *, decide: Optional[Callable[..., Dict[str, Any]]] = None, hands: Any = None,
                 look: Optional[Callable[[int], Observation]] = None, approve: Optional[Callable[[str, Dict], bool]] = None,
                 model: str = "", max_steps: int = 15, settle: float = 0.9, stop: Optional[threading.Event] = None,
                 trace_dir: str = "", learn: bool = True,
                 fast: Optional[Callable[[str, Observation, List[Step]], Optional[Dict[str, Any]]]] = None):
        self._decide = decide or (lambda *a, **k: default_decide(*a, **k, model=model))
        # Laya first (System 1), the vision model when Laya isn't sure (System 2). decide= in tests means
        # "use exactly this decider", so the fast path is then off unless a fast= is given too.
        self._fast = fast if fast is not None else (None if decide is not None else laya_fast)
        self._hands = hands
        self._look = look or observe.look
        self._approve = approve or _gate
        self.max_steps = max(1, min(int(max_steps), 40))
        self.settle = settle
        self.stop = stop or threading.Event()
        self.trace_dir = trace_dir
        self.learn = learn
        self._before: set = set()

    # ── which window ───────────────────────────────────────────────────────
    def _hands_(self):
        if self._hands is None:
            self._hands = Hands()
        return self._hands

    def _target(self, app: str) -> int:
        """The app's window (opening the app if needed), else the front-most window that isn't TOM's."""
        if app:
            hwnd = uia.find_window_titled(app)
            if not hwnd:
                self._hands_().open_app(app)
                end = time.monotonic() + 25
                while not hwnd and time.monotonic() < end and not self.stop.is_set():
                    time.sleep(0.7)
                    hwnd = uia.find_window_titled(app)
            if hwnd:
                uia.focus(hwnd)
                time.sleep(0.6)
            return hwnd or 0
        wins = uia.top_windows()
        return wins[0][0] if wins else 0

    def _follow(self, hwnd: int) -> int:
        """Keep working in the app: follow a dialog or window it opened (same process, or a window that
        appeared during this run); never TOM's own window, and never an unrelated app the owner is using."""
        fg = uia.foreground()
        if fg and fg != hwnd and uia.window_pid(fg) != os.getpid() and uia.window_title(fg).strip():
            same_app = hwnd and uia.window_pid(fg) == uia.window_pid(hwnd)
            if same_app or fg not in self._before:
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
            if self._fast is not None and not last_fast_failed:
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
            if action == "type" and el is not None and el.password:
                history.append(step)
                result = RunResult("needs_input", "That's a password field — I don't type passwords. Please enter it yourself, then ask me to continue.")
                break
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
            if action == "type":
                last_typed = step
            elif action == "key" and step.keys == "enter":
                last_typed = None
            time.sleep(self.settle if action != "wait" else 2.0)
        if result is None:
            result = RunResult("error", f"I used all {self.max_steps} steps without finishing.")
        result.steps, result.app, result.trace_dir = history, app_title, self.trace_dir
        self._learn(app or app_title, goal, result)
        return result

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
            # the model saw the window scaled down to at most 1280 px wide (Observation.marked_png)
            shown_w = min(1280, obs.image.width) if obs.image is not None else obs.window[2]
            scale = obs.window[2] / max(1, shown_w)
            x = obs.window[0] + int(int(decision.get("x") or 0) * scale)
            y = obs.window[1] + int(int(decision.get("y") or 0) * scale)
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
