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
    search = ca.Step(1, "type", target="Search", text="ravi", role="search")
    assert ca.risk_of({"action": "key", "keys": "enter"}, None, obs_with(), search) == ""
    unknown = ca.Step(1, "type", target="Search", text="ravi")            # field not identified: Enter asks
    assert ca.risk_of({"action": "key", "keys": "enter"}, None, obs_with(), unknown)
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


# ── live run 2026-10-29: wrong window, sign-in wall, wrong shortcut ──────────
def test_sign_in_screens_are_handed_to_the_owner():
    login = obs_with(el("button", "LOG IN BY PHONE NUMBER"), el("button", "LOG IN WITH PASSKEY"),
                     el("text", "Scan the QR code"), title="Telegram Web - Telegram")
    assert "sign in" in ca.sign_in_wall("send hi to Saved Messages", login, None)
    assert ca.sign_in_wall("log in to telegram with my passkey", login, None) == ""      # the goal asks for it
    sec = obs_with(el("button", "Cancel"), title="Windows Security")
    assert "security prompt" in ca.sign_in_wall("send hi", sec, None)
    app = obs_with(*[el("row", f"Chat {i}") for i in range(30)], el("button", "Change password"), title="Telegram")
    assert ca.sign_in_wall("send hi", app, None) == ""                                   # a signed-in app


def test_the_desktop_app_window_beats_a_web_app(monkeypatch):
    from tom_core.computer_use import uia
    monkeypatch.setattr(uia, "top_windows", lambda include_own=False: [(5, "Telegram Web - Telegram"), (7, "Telegram")])
    assert ca.ScreenAgent._app_window("telegram") == 7
    monkeypatch.setattr(uia, "top_windows", lambda include_own=False: [(5, "Telegram Web - Telegram")])
    assert ca.ScreenAgent._app_window("telegram") == 0               # only the web app: open the desktop one
    assert ca.ScreenAgent._app_window("telegram web") == 5


def test_start_menu_picks_the_app_not_its_web_shortcut():
    from tools.os_tools import best_shortcut
    found = [r"Brave Apps\Telegram Web.lnk", r"Telegram Desktop\Telegram.lnk", r"Telegram Desktop\Uninstall Telegram.lnk"]
    assert best_shortcut("telegram", found).endswith(r"Telegram Desktop\Telegram.lnk")
    assert best_shortcut("telegram web", found).endswith("Telegram Web.lnk")
    assert best_shortcut("word", [r"WordPad.lnk", r"Word.lnk"]) == "Word.lnk"


def test_laya_fast_needs_a_word_in_common_with_the_goal(laya):
    laya(FakeRouter(choice=lambda state, keys: next(k for k in keys if "Unread" in k), conf=0.9))
    obs = obs_with(el("tab item", "Unread"), el("row", "Cinema Gang"), el("edit", "Search"))
    assert ca.laya_fast("send hi to Saved Messages", obs, []) is None          # a confident guess, no evidence
    assert ca.laya_fast("show my unread chats", obs, [])["element"] == 1


# ── owner 2026-10-29: tell the search box from the message box ───────────────
def test_field_roles():
    from tom_core.computer_use import fields
    win = (0, 0, 1000, 1000)
    assert fields.role(el("edit", "Search or start a new chat", (100, 80, 300, 30)), win) == fields.SEARCH
    assert fields.role(el("edit", "Type a message to Ravi", (400, 950, 500, 30)), win) == fields.MESSAGE
    assert fields.role(el("edit", "Write a message...", (400, 950, 500, 30)), win) == fields.MESSAGE
    assert fields.role(el("edit", "", (100, 80, 300, 30)), win) == fields.SEARCH          # unnamed, at the top
    assert fields.role(el("edit", "", (300, 940, 600, 30)), win) == fields.MESSAGE        # unnamed, wide, at the bottom
    assert fields.role(el("edit", "First name", (300, 500, 300, 30)), win) == fields.TEXT


def test_the_right_words_go_in_the_right_box():
    goal = 'Send the message "on my way" to Ravi in Telegram'
    from tom_core.computer_use import fields
    assert ca.wrong_box(goal, "on my way", fields.SEARCH)
    assert ca.wrong_box(goal, "Ravi", fields.MESSAGE)
    assert ca.wrong_box(goal, "Ravi", fields.SEARCH) == "" and ca.wrong_box(goal, "on my way", fields.MESSAGE) == ""


def test_a_name_typed_into_a_message_box_is_refused_and_enter_in_search_is_not_risky(no_windows):
    hands = FakeHands()
    box = [el("edit", "Search", (10, 10, 200, 30)), el("edit", "Write a message", (300, 550, 400, 30))]
    agent = ca.ScreenAgent(hands=hands, look=screens(box), learn=False, approve=lambda s, p: False,
                           decide=scripted({"thinking": "", "action": "type", "element": 2, "text": "Ravi"},
                                           {"thinking": "", "action": "type", "element": 1, "text": "Ravi"},
                                           {"thinking": "", "action": "key", "keys": "enter"},
                                           {"thinking": "", "action": "done", "text": "found"}))
    r = agent.run('Send the message "hi" to Ravi in Telegram', app="Telegram")
    assert ("type", "Ravi") in hands.done and hands.done.count(("type", "Ravi")) == 1      # only into search
    assert "not typed" in r.steps[0].result and r.status == "success"                     # Enter in search: no approval


def test_finishes_as_soon_as_the_sent_message_shows(no_windows):
    hands = FakeHands()
    before = [el("row", "Ravi", (10, 60, 200, 40)), el("edit", "Write a message", (300, 550, 400, 30))]
    after = before + [el("text", "on my way", (400, 300, 200, 30))]
    agent = ca.ScreenAgent(hands=hands, look=screens(before, before, after), learn=False, approve=lambda s, p: True,
                           decide=scripted({"thinking": "", "action": "type", "element": 2, "text": "on my way"},
                                           {"thinking": "", "action": "key", "keys": "enter"}))
    r = agent.run('Send the message "on my way" to Ravi in Telegram', app="Telegram")
    assert r.status == "success" and r.verified and r.steps[-1].action == "done"


def test_click_xy_maps_from_the_896px_screenshot():
    from PIL import Image
    obs = Observation(hwnd=1, title="x", window=(100, 50, 1792, 1000), elements=[], image=Image.new("RGB", (1792, 1000)))
    hands = FakeHands()
    agent = ca.ScreenAgent(hands=hands, decide=lambda *a, **k: None, learn=False)
    agent._act(ca.Step(1, "click_xy"), {"x": 448, "y": 100}, None, obs)
    assert hands.done == [("click", 100 + 896, 50 + 200)]


def test_messaging_last_mile_is_rules_type_then_enter(no_windows, monkeypatch):
    from tom_core.computer_use import uia
    monkeypatch.setattr(uia, "window_title", lambda h: "Ravi – Telegram")
    hands, asked = FakeHands(), []
    chat = [el("text", "Ravi", (520, 60, 100, 30)), el("edit", "Write a message...", (520, 900, 600, 30))]

    def look(hwnd):
        return Observation(hwnd=1, title="Ravi – Telegram", window=(0, 0, 1200, 1000), elements=list(chat))
    agent = ca.ScreenAgent(hands=hands, look=look, learn=False, approve=lambda s, p: asked.append(p) or False,
                           fast=lambda *a: None, rules=True,
                           decide=lambda *a, **k: {"thinking": "", "action": "click", "element": 1})
    r = agent.run('Send the message "on my way" to Ravi in Telegram', app="Telegram")
    assert hands.done[-1] == ("type", "on my way") and asked and asked[0]["text"] == "on my way"
    assert r.status == "cancelled"                              # declined at the send: nothing was sent


def test_type_into_a_label_is_refused(no_windows):
    hands = FakeHands()
    agent = ca.ScreenAgent(hands=hands, look=screens([el("text", "Time", (10, 10, 50, 20)), el("edit", "Notes", (10, 60, 300, 30))]),
                           learn=False, decide=scripted({"thinking": "", "action": "type", "element": 1, "text": "x"},
                                                        {"thinking": "", "action": "done", "text": "ok"}))
    r = agent.run("write x", app="Telegram")
    assert hands.done == [] and "not a text field" in r.steps[0].result


# ── safety incident 2026-10-29: two unapproved sends to the owner's own Saved Messages ──
def test_incident_enter_after_typing_always_asks():
    from tom_core.computer_use import fields
    o = obs_with(title="Saved Messages – (6995)")                     # title doesn't say "Telegram"
    typed_into_label = ca.Step(1, "type", target="Time", text="TOM test", role=fields.TEXT)
    assert "may send" in ca.risk_of({"action": "key", "keys": "enter"}, None, o, typed_into_label)
    searched = ca.Step(1, "type", target="Search", text="Saved Messages", role=fields.SEARCH)
    assert ca.risk_of({"action": "key", "keys": "enter"}, None, o, searched) == ""


def test_incident_coordinate_click_on_an_unnamed_send_arrow_asks(no_windows):
    from tom_core.computer_use import fields
    arrow = el("button", "", (1150, 880, 40, 40))
    o = Observation(hwnd=1, title="Saved Messages – (6995)", window=(0, 0, 1200, 1000), elements=[arrow])
    typed = ca.Step(1, "type", target="Write a message...", text="TOM test", role=fields.MESSAGE)
    hit = ca.point_element(o, 1170, 900)
    assert hit == arrow and "may be Send" in ca.risk_of({"action": "click_xy"}, hit, o, typed)
    assert "may be Send" in ca.risk_of({"action": "click_xy"}, None, o, typed)        # nothing identifiable there


def test_incident_replayed_through_the_loop_stops_at_approval(no_windows):
    from PIL import Image
    hands, asked = FakeHands(), []
    arrow = el("button", "", (1150, 880, 40, 40))
    box = el("edit", "Write a message...", (520, 880, 600, 40))

    def look(hwnd):
        return Observation(hwnd=1, title="Saved Messages – (6995)", window=(0, 0, 1200, 1000),
                           elements=[box, arrow], image=Image.new("RGB", (1200, 1000)))
    agent = ca.ScreenAgent(hands=hands, look=look, learn=False, approve=lambda s, p: asked.append(s) or False,
                           decide=scripted({"thinking": "", "action": "type", "element": 1, "text": "TOM test"},
                                           {"thinking": "", "action": "click_xy", "x": int(1170 * 896 / 1200),
                                            "y": int(900 * 896 / 1200)}))
    r = agent.run("write TOM test", app="Telegram")
    assert asked and r.status == "cancelled"
    assert not any(a[0] == "click" for a in hands.done[1:])         # the arrow was never clicked


def test_ocr_text_inside_a_big_container_is_kept():
    big = el("item", "chat area", (500, 100, 700, 880))                     # Telegram's whole conversation item
    line = el("text", "Write a message...", (580, 890, 200, 24), source="ocr")
    obs = observe.look(1, snapshot=lambda h: [big, el("edit", "Search", (10, 10, 200, 30))] +
                       [el("button", f"b{i}", (10, 100 + 40 * i, 50, 30)) for i in range(4)],
                       grab=lambda box: None, ocr=lambda img, origin: [line])
    assert "Write a message..." in [e.name for e in obs.elements]


# ── real-Laya game check 2026-10-29: evidence first ──────────────────────────
def test_goal_words_pick_the_menu_option_before_laya(laya):
    from tom_core.games import play_loop
    laya(FakeRouter(choice="continue", conf=0.9))                    # Laya would say "continue"
    s = play_loop.PlaySession.__new__(play_loop.PlaySession)
    s.game, s.goal, s._picks = "RPG", play_loop.parse_goal("start a fresh game"), {}
    assert s._click_words(play_loop.MENU_WORDS, "CONTINUE  NEW GAME  OPTIONS") == "new game"


def test_minecraft_never_creates_a_world_that_must_exist(laya):
    from tools.minecraft_agent import Goal, MinecraftAgent
    from tom_core.games import ui_reader as ui
    laya(FakeRouter(choice="Create New", conf=0.9))
    agent = MinecraftAgent.__new__(MinecraftAgent)
    agent.trace = []
    buttons = [ui.Item(t, 90, (100, 100 + 60 * i, 300, 50), "button") for i, t in enumerate(("Create New", "test server 1"))]
    assert agent.laya_pick(buttons, Goal(world="test server 1", mode="creative", cheats=True, must_exist=True), "x").text \
        == "test server 1"
    only_create = buttons[:1] + [ui.Item("Import", 90, (100, 300, 300, 50), "button")]
    pick = agent.laya_pick(only_create, Goal(world="castle", mode="creative", cheats=True, must_exist=True), "x")
    assert pick is None or pick.text != "Create New"
