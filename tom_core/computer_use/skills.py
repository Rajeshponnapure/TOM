"""What worked before, per app — how the screen agent gets better with use.

This is TOM's training for apps: every finished run is remembered as the steps that reached the goal
(and every failed run as what to avoid). The next time the owner asks for something similar in the
same app, those steps are shown to the model as a worked example, so it stops re-discovering where
"New chat" or the message box is. Stored in tom_brain/screen_skills.json (redirected under
TOM_STATE_ROOT in tests, so tests never write to the owner's real memory).
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Dict, List, Sequence

from tools.project_paths import project_path

_LOCK = threading.Lock()
MAX_PER_APP = 40
_STOP = {"a", "an", "the", "to", "in", "on", "of", "for", "and", "my", "me", "it", "please", "with", "at", "is"}


def _path():
    return project_path("tom_brain", "screen_skills.json")


def app_key(title: str) -> str:
    """'Release Notes - TOM - Visual Studio Code' → 'visual studio code'; '(10) WhatsApp' → 'whatsapp'."""
    t = re.sub(r"^\(\d+\)\s*", "", (title or "").strip())
    parts = [p.strip() for p in re.split(r"\s+[-–—|]\s+", t) if p.strip()]
    return (parts[-1] if parts else t).lower()[:60]


def _words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOP and len(w) > 1}


def load() -> Dict[str, List[Dict[str, Any]]]:
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: Dict[str, Any]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    tmp.replace(path)


def remember(app: str, goal: str, steps: Sequence[str], ok: bool, note: str = "") -> None:
    """Record one run. Successful runs replace an older one for the same goal words."""
    key = app_key(app)
    if not key or not goal:
        return
    entry = {"goal": goal[:200], "steps": [s[:160] for s in steps][:25], "ok": bool(ok),
             "note": note[:200], "at": time.strftime("%Y-%m-%d %H:%M")}
    with _LOCK:
        data = load()
        runs = [r for r in data.get(key, []) if not (r.get("ok") == ok and _words(r.get("goal", "")) == _words(goal))]
        runs.append(entry)
        data[key] = runs[-MAX_PER_APP:]
        try:
            _save(data)
        except OSError:
            pass


def hints(app: str, goal: str, k: int = 2) -> str:
    """Up to `k` similar successful runs in this app (as steps), plus one similar failure to avoid."""
    runs = load().get(app_key(app), [])
    want = _words(goal)
    if not runs or not want:
        return ""

    def score(r):
        have = _words(r.get("goal", ""))
        return len(want & have) / max(1, len(want | have))
    good = sorted((r for r in runs if r.get("ok") and score(r) > 0.15), key=score, reverse=True)[:k]
    bad = sorted((r for r in runs if not r.get("ok") and score(r) > 0.3), key=score, reverse=True)[:1]
    lines = []
    for r in good:
        lines.append(f"- For \"{r['goal']}\" these steps worked: " + " → ".join(r.get("steps", [])))
    for r in bad:
        lines.append(f"- For \"{r['goal']}\" this went wrong: {r.get('note') or 'it did not finish'}")
    return "\n".join(lines)


def stats() -> Dict[str, Dict[str, int]]:
    """Per app: how many successful and failed runs TOM remembers."""
    out = {}
    for app, runs in load().items():
        out[app] = {"ok": sum(1 for r in runs if r.get("ok")), "failed": sum(1 for r in runs if not r.get("ok"))}
    return out
