from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict

from tools.text_utils import without_addresses


@dataclass(slots=True)
class RouteDecision:
    category: str
    intent: str
    handler: str
    needs_approval: bool = False
    confidence: float = 0.5
    metadata: Dict[str, Any] = field(default_factory=dict)


class CommandRouter:
    """Heuristic command router for TOM.

    This keeps fast local actions off the LLM path when possible and captures
    enough metadata for browser/profile-specific tasks.

    Rules are evaluated top-to-bottom and the first match wins. The order is
    deliberate: specific automation/communication/content routes are checked
    before generic "open app / browser" routes, and the broad "sensitive
    action" gate is checked LAST so it cannot shadow a concrete handler.
    """

    _WEBSITE_BUILD = re.compile(
        r"\b(?:create|make|build|design|develop|generate|code|set ?up|need|want)\b(?:\s+[\w'&.-]+){0,6}?\s+"
        r"(?:website|web ?site|landing ?page|web ?page|home ?page|(?:a|an|my|our|new|business|small|simple|"
        r"professional|modern)\s+site)\b")
    _NOT_A_WEBSITE = re.compile(
        r"\b(?:word|docx?|pdf|power ?point|pptx?|slides?|presentation|excel|spreadsheet|report|essay|"
        r"screenshot|safe|safety|secure|scan|phishing)\b")

    # "click Send", "click on the File menu", "double-click Recycle Bin" — screen control by what's visible
    _SCREEN_CLICK = re.compile(r"^(?:please\s+)?(double[- ]?click|click|tap)\s+(?:on\s+)?(?:the\s+)?[\"']?(.+?)[\"']?"
                               r"(?:\s+(?:button|link|tab|menu|icon|option))?\s*[.!]?$")
    # Work an app by reading its screen (tom_core.computer_use): "open telegram and message ravi saying hi",
    # "in spotify, play lo-fi", "on my screen, turn on dark mode", "message ravi on signal: on my way".
    _SCREEN_APPS = ("telegram", "signal", "discord", "slack", "teams", "microsoft teams", "skype", "messenger",
                    "zoom", "outlook", "spotify", "notepad", "settings", "file explorer", "explorer", "steam",
                    "vs code", "vscode", "visual studio code", "chrome", "edge", "firefox", "brave", "word",
                    "excel", "powerpoint", "paint", "calculator", "photos", "calendar", "mail", "clock", "store",
                    "microsoft store", "obs", "vlc", "snapchat", "wechat", "line", "viber", "facebook", "x", "twitter")
    _SCREEN_EXPLICIT = re.compile(r"^(?:please\s+)?(?:on (?:my|the) screen|by (?:looking at|reading) (?:my|the) screen|"
                                  r"using (?:my|the) screen|look at (?:my|the) screen and)\s*[,:]?\s+(?P<task>.+)$", re.I)
    _SCREEN_OPEN_AND = re.compile(r"^(?:please\s+)?(?:open|launch|start|go to|switch to)\s+(?P<app>[\w .+&'-]{2,30}?)"
                                  r"\s*(?:,\s*(?:and\s+|then\s+)?|\s+and\s+(?:then\s+)?|\s+then\s+)(?P<task>.{3,})$", re.I)
    _SCREEN_IN_APP = re.compile(r"^(?:please\s+)?(?:in|on|using|with)\s+(?P<app>[\w .+&'-]{2,30}?)\s*[,:]\s*(?P<task>.{3,})$", re.I)
    _SCREEN_MESSAGE = re.compile(r"^(?:please\s+)?(?:send\s+(?:a\s+)?(?:message|text|dm)\s+to|message|text|dm|tell)\s+"
                                 r"(?P<who>.+?)\s+(?:on|in|via|through|using)\s+(?P<app>[\w .+&'-]{2,30}?)"
                                 r"\s*(?:[,:]\s*|\s+(?:saying|that|to say)\s+)(?P<text>.+)$", re.I)

    # "type Hello Ravi", "type: meeting at 4 pm" — into the focused app
    _SCREEN_TYPE = re.compile(r"^(?:please\s+)?type\s*:?\s+[\"']?(.+?)[\"']?\s*$", re.I | re.S)

    @staticmethod
    def _original_case(text: str, lowered: str) -> str:
        i = text.lower().find(lowered)
        return text[i:i + len(lowered)] if i >= 0 else lowered

    _GAME_VERB = re.compile(
        r"^(?:please\s+|can you\s+|could you\s+|let'?s\s+|i want to\s+)?(?:play|start|launch|run|open|load)\s+"
        r"(?:the\s+|a\s+)?(?:game\s+)?(.+?)(?:\s+game)?(?:\s+(?:for me|on steam|on epic|now|please))*\s*[?.!]*$")

    @classmethod
    def game_in_request(cls, lower: str):
        """The installed game a "play/start/launch <name>" request names, else None (cheap: cached index)."""
        m = cls._GAME_VERB.match(lower.strip())
        if not m:
            return None
        try:
            from tools.game_library import find_game
            return find_game(m.group(1))
        except Exception:
            return None

    @staticmethod
    def game_task_in_request(text: str):
        """{'game', 'task'} for "build a house in minecraft" — only when the game is really on this PC
        (or is one TOM made), so "build a website in react" never becomes a game task."""
        from tools import game_tasks
        parsed = game_tasks.parse(text)
        if parsed is None:
            return None
        game, task = parsed
        try:
            from tools.game_library import find_game
            found = find_game(game)
        except Exception:
            found = None
        if found is not None:
            return {"game": found.name, "task": task}
        if game_tasks.is_minecraft(game):
            return {"game": "Minecraft", "task": task}
        return None

    @staticmethod
    def made_game_in_request(lower: str):
        """A game TOM made, named in a play/open request ("play my snake game", "open Viper")."""
        m = re.match(r"^(?:please\s+)?(?:play|open|launch|start|run|autopilot)\s+(.+?)(?:\s+(?:for me|yourself|now|please|"
                     r"by yourself|on my behalf))*\s*[?.!]*$", lower.strip())
        if not m:
            return None
        marked = re.search(r"\b(my|you made|you built|tom'?s|the one you|that you)\b|\bgame\b", m.group(1))
        try:
            from tom_core.games.studio import find_made_game
            found = find_made_game(m.group(1))
        except Exception:
            return None
        if found is not None and not marked:          # a bare name only counts if it is the game's title
            title = set(re.split(r"[^a-z0-9]+", found["title"].lower()))
            if not {w for w in re.split(r"[^a-z0-9]+", m.group(1)) if w} <= title:
                return None
        return found

    @classmethod
    def is_website_build_request(cls, lower: str) -> bool:
        """"build a website for my bakery", "create a landing page for our app" — not "open website X",
        "is this website safe" or "make a report about website trends"."""
        return bool(cls._WEBSITE_BUILD.search(lower)) and not cls._NOT_A_WEBSITE.search(lower)

    def route(self, command: str) -> RouteDecision:
        text = (command or "").strip()
        if "User request:" in text:
            text = text.rsplit("User request:", 1)[1].strip()
        lower = without_addresses(text).lower().strip()

        if not lower:
            return RouteDecision("chat", "empty", "generate_chat_response", confidence=1.0)

        # A named file ("what does notes.docx say about deadlines") is read, not explained from memory
        from tom_core import user_files
        m = user_files.READ_RX.match(text.strip())
        if m and not re.match(r"^https?:", m.group("name"), re.I):
            return RouteDecision("files", "read_user_file", "execute_read_user_file", confidence=0.92,
                                 metadata={"name": m.group("name").strip(), "verb": m.group(1).lower(),
                                           "question": (m.group("rest") or "").strip()})

        # Explanation / understanding questions — must come BEFORE action handlers
        if self._is_explanation_request(lower):
            return RouteDecision("explanation", "explain_how_works", "explain_how_it_works", confidence=0.9)

        # Automation / agent intents
        if self._is_build_agent_request(lower):
            return RouteDecision("automation", "build_agent", "build_agent", confidence=0.95)

        if self._is_instagram_request(lower):
            return RouteDecision(
                "automation", "instagram_workflow", "execute_instagram_workflow",
                metadata={}, confidence=0.93,
            )

        if self._is_agent_daemon_command(lower):
            return RouteDecision("automation", "manage_agent", "manage_agent_daemon", confidence=0.95)

        # Communication
        # Sending is checked before the inbox test: "send an email to Ravi about
        # the review" contains "email" + "review" and was being read as
        # "review my inbox" (or, without "send email" verbatim, as a mere draft).
        if self._is_email_send_request(lower):
            return RouteDecision(
                "sensitive", "send_email", "execute_email_send",
                needs_approval=True, confidence=0.95,
            )

        if self._is_email_inbox_request(lower):
            return RouteDecision(
                "communication", "email_inbox_workflow", "execute_email_inbox_workflow",
                confidence=0.94,
            )

        if any(token in lower for token in ("write email", "draft email", "email to", "mail to")):
            return RouteDecision("communication", "draft_email", "execute_email_task", confidence=0.92)

        if "whatsapp" in lower or "whats app" in lower:
            if any(act in lower for act in ("send", "text", "message", "tell", "write to", "say")):
                return RouteDecision(
                    "communication", "whatsapp_message", "execute_whatsapp_task",
                    needs_approval=True, confidence=0.92,
                )
            if any(act in lower for act in ("open", "launch", "start")):
                return RouteDecision("communication", "open_whatsapp", "execute_open_whatsapp", confidence=0.93)

        # Instagram / LinkedIn direct messages in the owner's own Chrome profile ("message Sara on
        # instagram: hi", "dm @john on insta saying hey", "text the recruiter on linkedin that ...").
        # The send gate lives in the flow (one approval on the exact person+text), so not here.
        if ("instagram" in lower or "linkedin" in lower or re.search(r"\binsta\b", lower)) and \
           any(act in lower for act in ("message", "text", "dm", "tell", "say", "write to", "send")) and \
           not any(w in lower for w in ("scroll", "report", "summarize", "extract", "digest", "news feed")):
            app = "linkedin" if "linkedin" in lower else "instagram"
            return RouteDecision("communication", "social_message", "execute_social_message",
                                 metadata={"app": app}, confidence=0.9)
        if ("instagram" in lower or "linkedin" in lower or re.search(r"\binsta\b", lower)) and \
           any(act in lower for act in ("open", "launch", "start")) and \
           not any(w in lower for w in ("scroll", "report", "summarize", "extract", "digest", "news")):
            app = "linkedin" if "linkedin" in lower else "instagram"
            return RouteDecision("communication", "open_social", "execute_social_message",
                                 metadata={"app": app, "open_only": True}, confidence=0.88)

        if re.match(r"^(?:please\s+)?(?:stop|cancel)\s+(?:playing|the game|the autopilot|autopilot|gaming|"
                    r"what you(?:'re| are) doing|the screen task|controlling)\b", lower) or lower.strip(" .!") in ("stop", "stop it"):
            return RouteDecision("system", "stop_game", "execute_stop_game", confidence=0.95)
        # A whole Minecraft session ("open minecraft, create a creative server called X and build a house")
        try:
            from tools.minecraft_agent import parse_session
            session = parse_session(text)
        except Exception:
            session = None
        if session is not None and (session["world"] != "TOM world" or re.search(r"\b(open|launch|start)\b", lower)):
            return RouteDecision("system", "minecraft_session", "execute_minecraft_session", confidence=0.93,
                                 metadata=session)
        # A task inside a game ("build a house in minecraft", "in Green Hell find water")
        task = self.game_task_in_request(text)
        if task is not None:
            return RouteDecision("system", "game_task", "execute_game_task", confidence=0.92, metadata=task)
        # A game TOM made ("play my snake game for me", "open the game you made")
        made = self.made_game_in_request(lower)
        if made is not None:
            auto = bool(re.search(r"\b(for me|yourself|auto ?pilot|by yourself|on my behalf)\b", lower))
            return RouteDecision("system", "made_game", "execute_game_autopilot" if auto else "execute_game_launch",
                                 confidence=0.9, metadata={"game": made["title"], "made": made["path"]})
        # Games installed on this PC ("play Green Hell") and everyday Windows control ("lock my pc")
        game = self.game_in_request(lower)
        if game is not None:
            # "play X for me" / "autopilot X" → experimental autopilot; plain "play/launch X" → just start it.
            if re.search(r"\b(for me|on my behalf|yourself|auto ?pilot|automatically|by yourself|"
                         r"play (?:it|the game) for)\b", lower) or lower.startswith(("autopilot", "auto-pilot")):
                return RouteDecision("system", "game_autopilot", "execute_game_autopilot", confidence=0.9,
                                     metadata={"game": game.name})
            return RouteDecision("system", "launch_game", "execute_game_launch", confidence=0.93,
                                 metadata={"game": game.name})
        # "autopilot <game not in library>" / "play <x> for me" even if we couldn't match the index
        if re.search(r"\bauto ?pilot\b", lower) or re.search(r"\bplay\b.*\bfor me\b", lower):
            gm = re.search(r"(?:play|autopilot|auto-pilot)\s+(.+?)(?:\s+for me\b|\s+yourself\b|$)", lower)
            if gm:
                return RouteDecision("system", "game_autopilot", "execute_game_autopilot", confidence=0.8,
                                     metadata={"game": gm.group(1).strip()})
        m = self._SCREEN_CLICK.match(lower)
        if m and not re.match(r"^(?:at\s+)?\d+\s*[, ]\s*\d+$", m.group(2)):        # coordinates: Hardware engine
            return RouteDecision("system", "screen_click", "execute_screen_action", confidence=0.9,
                                 metadata={"action": "double_click" if m.group(1).startswith("double") else "click",
                                           "target": self._original_case(text, m.group(2))})
        m = self._SCREEN_TYPE.match(text.strip())
        if m:
            words = re.sub(r"^(?:the\s+)?text\s*:?\s+", "", m.group(1), flags=re.I)     # "type text hello" → hello
            return RouteDecision("system", "screen_type", "execute_screen_action", confidence=0.9,
                                 metadata={"action": "type", "target": words})
        screen = self.screen_task_in_request(text)
        if screen is not None:
            return RouteDecision("system", "screen_task", "execute_screen_task", confidence=0.88, metadata=screen)
        from tom_core import diagnostics
        what = diagnostics.wants(lower)
        if what:
            return RouteDecision("system", "diagnostics", "execute_diagnostics", confidence=0.92,
                                 metadata={"what": what})
        from tools import system_control
        control = system_control.parse(lower)
        if control is not None:
            return RouteDecision("system", "system_control", "execute_system_control", confidence=0.92,
                                 metadata={"action": control[0], "arg": control[1]})

        # Content creation
        if self.is_website_build_request(lower):
            return RouteDecision("content", "create_website", "execute_website_creation", confidence=0.9)

        # 3D assets (CC0 from Poly Haven) and Blender scenes built from them. Needs a fetch/build verb,
        # and never a "report/write about 3D …" request (those are documents, routed below).
        if not re.search(r"\b(report|write|essay|article|blog|document|paper|presentation|powerpoint|"
                         r"slides?|explain|about)\b", lower):
            if re.search(r"\b(download|find|fetch|get|grab|import)\b.*\b(3d|3-d)\b.*\b(model|asset|object)\b", lower) \
               or re.search(r"\b(blender|3d|3-d)\s+scene\b", lower) \
               or (re.search(r"\b(build|create|make|assemble|generate|set\s*up)\b", lower) and
                   re.search(r"\b(3d scene|3d model|3d asset|3d object|blender scene|hdri)\b", lower)) \
               or (re.search(r"\b(build|create|make|assemble)\b.*\bscene\b", lower) and
                   re.search(r"\b(blender|hdri|asset|3d)\b", lower)):
                return RouteDecision("content", "asset_3d", "execute_asset_task", confidence=0.88)

        if any(token in lower for token in ("presentation", "pptx", "slide", "slides", "powerpoint presentation")):
            if any(act in lower for act in ("create", "make", "build", "generate", "design")):
                return RouteDecision("content", "create_presentation", "execute_presentation_task", confidence=0.88)

        if any(token in lower for token in ("create excel", "make excel", "excel spreadsheet", "spreadsheet",
                                             "budget tracker", "invoice tracker", "data tracker")):
            return RouteDecision("content", "create_excel", "execute_excel_task", confidence=0.88)

        if any(token in lower for token in ("word document", "word doc", "create document", "write document",
                                             "write report", "create report")):
            return RouteDecision("content", "create_word_doc", "execute_word_task", confidence=0.90)

        if any(token in lower for token in ("write letter", "draft letter", "write a letter", "create letter",
                                             "resignation letter", "cover letter", "recommendation letter")):
            return RouteDecision("content", "write_document", "execute_document_writing", confidence=0.90)

        if any(token in lower for token in ("ethical hacking", "hacking", "pentest", "cybersecurity")):
            if not any(act in lower for act in ("build", "create", "make", "develop", "implement")):
                return RouteDecision("chat", "general_chat", "generate_chat_response", confidence=0.72)

        if self._is_code_project_request(lower):
            return RouteDecision("content", "create_project", "execute_code_project", confidence=0.88)

        # Data / web search / files
        if any(token in lower for token in ("analyze data", "data analysis", "analyze csv", "analyze excel",
                                             "chart", "plot", "graph", "visualization", "visualize", "statistics")):
            return RouteDecision("data", "data_analysis", "execute_data_analysis", confidence=0.88)

        if any(token in lower for token in ("search for", "search the web", "look up", "research",
                                             "find information", "google", "web search")):
            return RouteDecision("data", "web_search", "execute_web_search", confidence=0.88)

        if any(token in lower for token in ("write code", "create file", "read file", "show me")):
            return RouteDecision("files", "file_operation", "execute_file_or_read", confidence=0.88)

        # Screen
        if re.search(r"\b(?:read|analy[sz]e|scan|inspect|describe|look at|summari[sz]e|check)\b.{0,15}\bscreen\b"
                     r"|\bwhat(?:'s| is| do you see)\b.{0,20}\bon\b.{0,12}\bscreen\b|\bwhat do you see\b", lower):
            return RouteDecision("screen", "read_screen", "execute_screen_read", confidence=0.93)

        # Open application / browser
        if self._is_chrome_profile_open(lower):
            return RouteDecision(
                "browser", "open_chrome_profile", "execute_open_command",
                metadata={"profile_query": self._extract_profile_query(text)}, confidence=0.95,
            )

        if any(token in lower for token in ("power bi", "excel", "word", "powerpoint", "canva",
                                             "notepad", "calculator", "paint", "vlc", "spotify",
                                             "telegram", "discord", "slack", "zoom", "teams",
                                             "visual studio", "vscode", "vs code", "obs",
                                             "firefox", "brave", "opera")):
            return RouteDecision("desktop", "office_or_design", "execute_open_command", confidence=0.82)

        if self._is_browser_open(lower):
            return RouteDecision("browser", "open_website_or_app", "execute_open_command", confidence=0.9)

        # Generic sensitive actions (delete/remove/share/publish/...), checked LAST.
        if self._looks_sensitive(lower):
            return RouteDecision(
                "sensitive", self._sensitive_intent(lower), "approval_gate",
                needs_approval=True, confidence=0.9,
            )

        return RouteDecision("chat", "general_chat", "generate_chat_response", confidence=0.5)

    @classmethod
    def screen_task_in_request(cls, text: str):
        """{"app": ..., "goal": ...} when the request asks TOM to work an app on screen, else None.
        Apps with their own dedicated, verified flow (WhatsApp, Gmail email, Instagram/LinkedIn DMs, games)
        are routed before this and never reach it."""
        t = " ".join((text or "").split())
        m = cls._SCREEN_EXPLICIT.match(t)
        if m:
            return {"app": "", "goal": m.group("task").strip()}

        def known(app: str) -> str:
            a = app.strip().lower().strip(".")
            a = re.sub(r"^(?:the|my)\s+", "", a)
            a = re.sub(r"\s+(?:app|application|desktop app)$", "", a)
            return a if a in cls._SCREEN_APPS else ""
        m = cls._SCREEN_MESSAGE.match(t)
        if m and known(m.group("app")):
            app = known(m.group("app"))
            return {"app": app, "goal": f"Send the message \"{m.group('text').strip()}\" to {m.group('who').strip()} "
                                        f"in {app.title()}", "message": m.group("text").strip(),
                    "to": m.group("who").strip()}
        for rx in (cls._SCREEN_OPEN_AND, cls._SCREEN_IN_APP):
            m = rx.match(t)
            if m and known(m.group("app")):
                return {"app": known(m.group("app")), "goal": m.group("task").strip()}
        return None

    def _is_build_agent_request(self, lower: str) -> bool:
        return any(pattern in lower for pattern in ("build agent", "create agent", "make agent", "agent that", "build an agent"))

    def _is_instagram_request(self, lower: str) -> bool:
        instagram_keywords = ("instagram", "insta", "ig news", "ai news", "news report")
        return any(keyword in lower for keyword in instagram_keywords) and any(
            action in lower for action in ("scroll", "report", "email", "send", "summarize", "extract", "check")
        )

    _SEND_EMAIL = re.compile(
        r"\bsend\s+(?:(?:an?|the|this|that|my|another|new)\s+)*(?:e-?mail|mail)\b(?!\s+(?:summary|digest|report)\b)"
        r"|\bemail\s+now\b"
    )

    def _is_email_send_request(self, lower: str) -> bool:
        """'send [an/the] email|mail ...' / 'email now' - but not 'send an email summary of my inbox'."""
        if "inbox" in lower:
            return False
        return bool(self._SEND_EMAIL.search(lower))

    def _is_email_inbox_request(self, lower: str) -> bool:
        inbox_tokens = (
            "inbox", "triage", "review emails", "review email", "check emails", "check email",
            "summarize emails", "summarize email", "email summary", "mail summary",
            "unread emails", "unread mail",
        )
        action_tokens = ("summarize", "review", "check", "scan", "sort", "prioritize", "important", "latest")
        # Composing a new email ("email Ravi about the budget review", "write an
        # email to the team about the review") is not an inbox request.
        if "inbox" not in lower and re.match(
                r"^\s*(?:please\s+)?(?:(?:write|draft|compose|prepare)\s+(?:an?\s+|the\s+)?(?:e-?mail|mail)\b"
                r"|e-?mail\s+(?!(?:inbox|summary)\b)[a-z][\w.-]*\s+(?:about|regarding|re|that|to|saying|asking)\b)",
                lower):
            return False
        if any(token in lower for token in inbox_tokens):
            return True
        return ("email" in lower or "mail" in lower) and any(token in lower for token in action_tokens)

    def _looks_sensitive(self, lower: str) -> bool:
        sensitive_terms = ("delete ", "remove ", "send email", "post to", "publish", "share", "transfer")
        return any(term in lower for term in sensitive_terms)

    def _sensitive_intent(self, lower: str) -> str:
        if "delete" in lower or "remove" in lower:
            return "delete_or_remove"
        if "email" in lower:
            return "send_email"
        return "sensitive_action"

    _BUILD_VERB = re.compile(r"\b(build|create|make|scaffold|generate|write|develop|set\s*up|bootstrap|"
                             r"start)\b")
    _STACK = re.compile(
        r"\b(android app|ios app|desktop app|web app|mobile app|react app|flutter app|react|vue|angular|"
        r"svelte|next\.?js|vite|express|fastify|node api|rest api|graphql api|backend|frontend|full[- ]?stack|"
        r"flask|fastapi|django|python (?:cli|script|app)|cli tool|api routes|authentication|microservice)\b")

    def _is_code_project_request(self, lower: str) -> bool:
        """A request to build a software project (needs a build verb, so "what is react" stays chat)."""
        if any(p in lower for p in ("build app", "build application", "create app", "create project",
                                    "make app", "build a project", "code project")):
            return True
        if self._BUILD_VERB.search(lower) and self._STACK.search(lower):
            return True
        # generic "build/create … a project/app" (office/website/presentation kinds are routed earlier)
        return bool(self._BUILD_VERB.search(lower) and re.search(r"\b(a |an |the |my )?(project|app|application)\b", lower))

    def _is_browser_open(self, lower: str) -> bool:
        return any(term in lower for term in ("open ", "launch ", "go to ", "visit ", "browse "))

    def _is_chrome_profile_open(self, lower: str) -> bool:
        return "chrome" in lower and "profile" in lower and self._is_browser_open(lower)

    def _is_agent_daemon_command(self, lower: str) -> bool:
        agent_names = ("email agent", "instagram agent")
        actions = ("start", "stop", "status", "restart")
        return any(name in lower for name in agent_names) and any(act in lower for act in actions)

    def _is_explanation_request(self, lower: str) -> bool:
        """Detect 'explain how X works', 'what is X', 'how does X work' questions.

        Two tiers, because the original single flat pattern list was both
        too broad and too narrow at once:

        * Unambiguous lead-ins ("explain how ...", "describe how ...") always
          mean the user wants an explanation, even if the topic itself is an
          action ("explain how to send an email" must be explained, not
          executed -- the old code excluded it for containing "send").
        * Generic phrasings ("what is X", "how do X") are common in totally
          unrelated questions ("what is the weather in Paris", "how do I get
          to the airport"), so they only count as asking about TOM itself
          when the topic actually names one of TOM's own features.
        """
        stripped = lower.strip()
        strong_starts = (
            "explain how", "explain what", "explain the", "explain why",
            "describe how", "tell me how", "how does the", "how do you",
            "how does tom", "how to use",
        )
        if any(stripped.startswith(p) for p in strong_starts):
            return True

        weak_patterns = (
            "what is", "what are", "how does", "how do", "what does",
            "how it works", "how they work", "how can i",
        )
        if not any(pattern in lower for pattern in weak_patterns):
            return False
        tom_topic_words = (
            "tom", "yourself", "this app", "this feature", "memory", "hindsight",
            "rag", "skill", "capabilit", "voice", "agent", "orchestrator", "mcp",
            "autonomous", "scheduler", "approval", "safety guard", "chat memory",
            "knowledge base", "command router", "engine router",
        )
        if not any(w in lower for w in tom_topic_words):
            return False
        # Exclude action commands that happen to contain these words
        action_exclusions = (
            "send", "create", "make", "build", "write", "draft", "compose",
            "open", "launch", "start", "run", "execute", "delete", "remove",
            "post", "publish", "share", "transfer", "move", "copy",
        )
        if any(excl in lower for excl in action_exclusions):
            return False
        return True

    def _extract_profile_query(self, command: str) -> str:
        patterns = [
            r"profile\s+(?:named|called|for|of)?\s*([a-zA-Z0-9_\- ]+)",
            r"(?:with\s+)?([a-zA-Z0-9_\- ]+)\s+profile",
        ]
        for pattern in patterns:
            match = re.search(pattern, command, re.IGNORECASE)
            if match:
                return match.group(1).strip().strip(". ,")
        return ""
