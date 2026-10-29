"""Screen agent (look → Laya or the vision model decides → act), the Laya decision layer, OCR merged with
UI Automation, and Laya in games — all with fakes: no real window, model or Laya checkpoint is used."""
import threading

import pytest

from tom_core import decide
from tom_core.computer_use import agent as ca
from tom_core.computer_use import observe, skills
from tom_core.computer_use.observe import Observation
from tom_core.computer_use.uia import Element


def el(kind, name, box=(0, 0, 50, 20), **kw):
    return Element(kind=kind, name=name, box=box, **kw)


# ── a fake Laya router ─────────────────────────────────────────────────────
class FakeRouter:
    def __init__(self, choice=None, conf=0.9, p_yes=0.1):
        self.choice, self.conf, self.p_yes, self.calls = choice, conf, p_yes, []

    def predict(self, state, questions):
        self.calls.append((state, questions))
        out = {}
        for name, q in questions.items():
            if q["type"] == "choice":
                keys = list(q["criteria"])
                pick = self.choice(state, keys) if callable(self.choice) else (self.choice if self.choice in keys else keys[0])
                out[name] = {"choice": pick, "confidence": self.conf, "probabilities": {pick: self.conf}}
            else:
                p = self.p_yes(state) if callable(self.p_yes) else self.p_yes
                out[name] = {"noul": p}
        return {"answers": out}


@pytest.fixture
def laya(monkeypatch):
    def install(router):
        monkeypatch.setenv("TOM_LAYA", "1")
        monkeypatch.setattr(decide, "_router", router)
        monkeypatch.setattr(decide, "_router_error", "")
        return router
    yield install
    decide._router = None


def test_decide_is_off_in_tests_and_returns_none():
    assert decide.choose("state", "q?", ["a", "b"]) is None and decide.yes_no("state", "q?") is None


def test_decide_respects_confidence(laya):
    laya(FakeRouter(choice="b", conf=0.4))
    assert decide.choose("s", "q?", ["a", "b"]) is None                       # unsure → no decision
    assert decide.choose("s", "q?", ["a", "b"], min_conf=0.3).choice == "b"
    assert decide.choose("s", "q?", ["only"]).choice == "only"               # nothing to decide


def test_decisions_are_logged_for_training(laya):
    from tools.project_paths import project_path
    laya(FakeRouter(choice="Play", conf=0.8))
    decide.choose("Minecraft menu", "Which?", ["Play", "Settings"], context="test:log")
    log = project_path("tom_brain", "decisions.jsonl").read_text(encoding="utf-8")
    assert '"context": "test:log"' in log and '"choice": "Play"' in log


# ── observation: OCR adds what UI Automation can't name ────────────────────
def test_ocr_text_is_merged_without_duplicating_controls():
    controls = [el("button", "Send", (100, 100, 60, 30)), el("document", "Page", (0, 0, 800, 600))]
    ocr_lines = [el("text", "Send", (105, 105, 40, 20), source="ocr"),               # drawn on the button
                 el("text", "Your order total is 500", (50, 300, 300, 20), source="ocr")]
    obs = observe.look(1, snapshot=lambda h: controls, grab=lambda box: None, ocr=lambda img, origin: ocr_lines)
    names = [e.name for e in obs.elements]
    assert "Your order total is 500" in names and names.count("Send") == 1 and obs.source == "uia+ocr"


def test_an_opaque_app_is_read_with_ocr():
    obs = observe.look(1, snapshot=lambda h: [], grab=lambda box: None,
                       ocr=lambda img, origin: [el("text", "PLAY", (10, 10, 50, 20), source="ocr")])
    assert obs.source == "ocr" and obs.elements[0].name == "PLAY"


# ── the screen agent loop ──────────────────────────────────────────────────
class FakeHands:
    def __init__(self):
        self.done = []

    def click(self, x, y, button="left", double=False):
        self.done.append(("click", x, y))
        return True

    def type(self, text):
        self.done.append(("type", text))
        return True

    def key(self, keys):
        self.done.append(("key", keys))
        return True

    def scroll(self, clicks, x, y):
        return True

    def open_app(self, name):
        return True


def screens(*lists):
    state = {"i": 0}

    def look(hwnd):
        i = min(state["i"], len(lists) - 1)
        state["i"] += 1
        return Observation(hwnd=1, title="Telegram", window=(0, 0, 800, 600), elements=list(lists[i]))
    return look


def scripted(*decisions):
    it = iter(decisions)
    return lambda *a, **k: next(it)


@pytest.fixture
def no_windows(monkeypatch):
    from tom_core.computer_use import uia
    monkeypatch.setattr(uia, "top_windows", lambda include_own=False: [(1, "Telegram")])
    monkeypatch.setattr(uia, "find_window_titled", lambda t: 1)
    monkeypatch.setattr(uia, "focus", lambda h: True)
    monkeypatch.setattr(uia, "foreground", lambda: 1)
    monkeypatch.setattr(uia, "window_title", lambda h: "Telegram")
    monkeypatch.setattr(uia, "window_pid", lambda h: 999)
    monkeypatch.setattr(ca.time, "sleep", lambda s: None)


CHATS = [el("edit", "Search", (10, 10, 200, 30)), el("row", "Ravi", (10, 60, 200, 40))]
OPEN = CHATS + [el("edit", "Write a message", (300, 550, 400, 30))]


def test_send_asks_before_enter_and_stops_when_refused(no_windows):
    hands, asked = FakeHands(), []
    agent = ca.ScreenAgent(hands=hands, look=screens(CHATS, OPEN, OPEN), learn=False,
                           approve=lambda summary, payload: asked.append(payload) or False,
                           decide=scripted({"thinking": "", "action": "click", "element": 2},
                                           {"thinking": "", "action": "type", "element": 3, "text": "on my way"},
                                           {"thinking": "", "action": "key", "keys": "enter"}))
    r = agent.run("send 'on my way' to Ravi", app="Telegram")
    assert r.status == "cancelled" and asked and asked[0]["text"] == "on my way"
    assert ("type", "on my way") in hands.done and ("key", "enter") not in hands.done


def test_send_runs_after_approval_and_done_ends_it(no_windows):
    hands = FakeHands()
    agent = ca.ScreenAgent(hands=hands, look=screens(CHATS, OPEN, OPEN, OPEN), learn=False,
                           approve=lambda s, p: True,
                           decide=scripted({"thinking": "", "action": "click", "element": 2},
                                           {"thinking": "", "action": "type", "element": 3, "text": "hi"},
                                           {"thinking": "", "action": "key", "keys": "enter"},
                                           {"thinking": "", "action": "done", "text": "sent"}))
    r = agent.run("send hi to Ravi", app="Telegram")
    assert r.status == "success" and ("key", "enter") in hands.done


def test_never_types_into_a_password_field(no_windows):
    pw = [el("edit", "Password", (10, 10, 200, 30), password=True)]
    agent = ca.ScreenAgent(hands=FakeHands(), look=screens(pw), learn=False,
                           decide=scripted({"thinking": "", "action": "type", "element": 1, "text": "x"}))
    assert agent.run("log in", app="Telegram").status == "needs_input"


def test_laya_clicks_when_sure_and_the_vision_model_is_skipped(no_windows):
    hands, asked = FakeHands(), []
    fast = scripted({"thinking": "Laya picked it (90% sure)", "action": "click", "element": 2}, None)
    agent = ca.ScreenAgent(hands=hands, look=screens(CHATS, OPEN), learn=False, fast=fast,
                           decide=lambda *a, **k: asked.append(1) or {"thinking": "", "action": "done", "text": "ok"})
    r = agent.run("open Ravi's chat", app="Telegram")
    assert r.status == "success" and hands.done[0][0] == "click" and len(asked) == 1


def test_a_laya_click_that_changes_nothing_hands_over_to_the_vision_model(no_windows):
    calls = []

    def fast(goal, obs, history):
        calls.append("fast")
        return {"thinking": "Laya picked it (80% sure)", "action": "click", "element": 1}
    agent = ca.ScreenAgent(hands=FakeHands(), look=screens(CHATS), learn=False, fast=fast,
                           decide=lambda *a, **k: calls.append("vision") or {"thinking": "", "action": "done", "text": "ok"})
    agent.run("x", app="Telegram")
    assert calls == ["fast", "vision"]


def test_stuck_screen_stops_the_run(no_windows):
    agent = ca.ScreenAgent(hands=FakeHands(), look=screens(CHATS), learn=False, max_steps=10,
                           decide=lambda *a, **k: {"thinking": "", "action": "click", "element": 1})
    assert "stuck" in agent.run("x", app="Telegram").message


def test_stop_event_ends_the_run(no_windows):
    stop = threading.Event()
    stop.set()
    agent = ca.ScreenAgent(hands=FakeHands(), look=screens(CHATS), learn=False, stop=stop,
                           decide=lambda *a, **k: {"thinking": "", "action": "click", "element": 1})
    assert agent.run("x", app="Telegram").status == "cancelled"


# ── risk: the word rules, plus Laya's second opinion (it can only add questions) ──
def obs_with(*els, title="Notes"):
    return Observation(hwnd=1, title=title, window=(0, 0, 800, 600), elements=list(els))


def test_risky_words_and_enter_in_a_message_box():
    send = el("button", "Send")
    assert ca.risk_of({"action": "click"}, send, obs_with(send), None)
    typed = ca.Step(1, "type", target="Write a message", text="hi")
    assert "send" in ca.risk_of({"action": "key", "keys": "enter"}, None, obs_with(), typed)
    search = ca.Step(1, "type", target="Search", text="ravi")
    assert ca.risk_of({"action": "key", "keys": "enter"}, None, obs_with(), search) == ""
    assert ca.risk_of({"action": "key", "keys": "alt+f4"}, None, obs_with(), None)


def test_laya_flags_a_final_action_the_words_missed(laya):
    laya(FakeRouter(p_yes=lambda state: 0.9 if "Proceed" in state else 0.1))
    proceed, tab = el("button", "Proceed"), el("tab item", "Inbox")
    assert "flagged" in ca.risk_of({"action": "click"}, proceed, obs_with(proceed), None)
    assert ca.risk_of({"action": "click"}, tab, obs_with(tab), None) == ""


def test_laya_fast_offers_only_controls_not_just_tried(laya):
    router = laya(FakeRouter(choice=lambda state, keys: keys[0], conf=0.9))
    obs = obs_with(el("button", "New chat"), el("row", "Ravi"), el("row", "Hima"), el("edit", "Pw", password=True))
    history = [ca.Step(1, "click", target="New chat")]
    d = ca.laya_fast("open Ravi", obs, history)
    offered = list(router.calls[-1][1]["pick"]["criteria"])
    assert d["element"] == 2 and all("New chat" not in o and "Pw" not in o for o in offered)


def test_skills_remember_what_worked():
    skills.remember("Telegram Desktop - Telegram", "send hi to ravi", ["click \"Ravi\"", "press enter"], ok=True)
    assert "click \"Ravi\"" in skills.hints("Telegram", "send hello to ravi")


# ── routing ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("command,app", [
    ("open telegram and message ravi saying I am late", "telegram"),
    ("message ravi on signal: on my way", "signal"),
    ("in spotify, play lo-fi beats", "spotify"),
    ("on my screen, turn on dark mode", ""),
    ("open settings and turn on bluetooth", "settings"),
])
def test_screen_tasks_are_routed(command, app):
    from tools.command_router import CommandRouter
    d = CommandRouter().route(command)
    assert d.handler == "execute_screen_task" and d.metadata["app"] == app


@pytest.mark.parametrize("command,handler", [
    ("send hi to mounish on whatsapp", "execute_whatsapp_task"),     # dedicated, verified flow stays first
    ("open notepad", "execute_open_command"),
    ("open the door and come in", "execute_open_command"),           # not an app: not a screen task
    ("stop", "execute_stop_game"),
])
def test_other_requests_keep_their_routes(command, handler):
    from tools.command_router import CommandRouter
    assert CommandRouter().route(command).handler == handler


# ── Laya in games ──────────────────────────────────────────────────────────
def test_minecraft_unknown_build_is_mapped_onto_what_can_be_built(laya):
    from tools import game_tasks as gt
    laya(FakeRouter(choice=lambda state, keys: "tower" if "tower" in keys else "stone brick", conf=0.7))
    plan = gt.minecraft_plan("build a lookout")
    assert plan is not None and "tower" in plan.summary and "stonebrick" in " ".join(plan.commands)


def test_minecraft_unknown_build_without_laya_is_still_none():
    from tools import game_tasks as gt
    assert gt.minecraft_plan("build a lookout") is None


def test_play_loop_lets_laya_pick_between_menu_options(laya):
    from tom_core.games import play_loop
    laya(FakeRouter(choice="continue", conf=0.8))
    session = play_loop.PlaySession.__new__(play_loop.PlaySession)
    session.game, session.goal, session._picks = "Green Hell", play_loop.parse_goal("survive 5 minutes"), {}
    assert session._click_words(play_loop.MENU_WORDS, "NEW GAME   CONTINUE   OPTIONS") == "continue"
    decide._router = None
    session._picks = {}
    import os
    os.environ["TOM_LAYA"] = "0"
    assert session._click_words(play_loop.MENU_WORDS, "NEW GAME   CONTINUE   OPTIONS") == "continue"   # list order
    assert session._click_words(play_loop.MENU_WORDS, "PLAY") == "play"
