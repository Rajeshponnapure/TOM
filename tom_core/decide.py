"""TOM's fast decision layer — Laya (owner request 2026-10-29: "use Laya wherever decisions are taken").

Laya (pip install laya; convaiinnovations/laya, Apache-2.0) is a non-autoregressive "System 1" decision
model: given a state written as text and a set of options, it returns one choice (or a yes/no
probability) in a single forward pass — no generated text, nothing to parse. On the owner's laptop it
runs on the CPU (torch CPU build) at ~0.2 s per decision, leaving the GPU to the vision models.

How TOM uses it: perception turns the screen into text (UI Automation names, OCR'd menu labels, game
state), the caller lists the options, Laya picks. Laya can't see pixels, and zero-shot it is a modest
judge (measured 6/14 on TOM's task routing; its authors report 0.36 base vs 0.77 fine-tuned) — so every
caller treats a low-confidence answer as "no decision" and falls back to its own rules or the vision
model. Every decision is appended to tom_brain/decisions.jsonl: that log is the training data for
fine-tuning Laya on the owner's own games and apps (Laya's RLCD fine-tuning recipe).

    d = choose("Minecraft menu shows: Play, Settings, Marketplace", "Which button leads to my worlds?",
               {"Play": "start or open worlds", "Settings": "options", "Marketplace": "shop"})
    if d: click(d.choice)                      # None → Laya unavailable or unsure: use the old logic

    p = yes_no("Button: 'Send'  Typed: 'see you at 5'", "Does clicking this send something to a person?")

    TOM_LAYA=0             off (every call returns None)
    TOM_LAYA_MIN_CONF=0.5  confidence below this is treated as "unsure"
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Union

Options = Union[Mapping[str, str], Sequence[str]]

_router = None
_router_error = ""
_lock = threading.Lock()
_log_lock = threading.Lock()


@dataclass
class Decision:
    choice: str
    confidence: float
    probabilities: Dict[str, float] = field(default_factory=dict)
    by: str = "laya"

    def __bool__(self) -> bool:
        return bool(self.choice)


def enabled() -> bool:
    return os.environ.get("TOM_LAYA", "1").strip() != "0" and os.environ.get("TOM_DISABLE_LAYA") != "1"


def min_confidence() -> float:
    try:
        return float(os.environ.get("TOM_LAYA_MIN_CONF", "0.5"))
    except ValueError:
        return 0.5


def router():
    """The shared Laya router (loaded once; None when Laya isn't installed or failed to load)."""
    global _router, _router_error
    if not enabled():
        return None
    if _router is not None or _router_error:
        return _router
    with _lock:
        if _router is None and not _router_error:
            try:
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    from laya import Router
                    _router = Router()
            except Exception as exc:          # not installed, no checkpoint and offline, …
                _router_error = f"{type(exc).__name__}: {exc}"
    return _router


def status() -> str:
    if not enabled():
        return "off (TOM_LAYA=0)"
    if _router is not None:
        return "loaded"
    return f"unavailable ({_router_error})" if _router_error else "not loaded yet"


def warm_up() -> None:
    """Load Laya in the background so the first real decision doesn't wait for it."""
    if enabled():
        threading.Thread(target=lambda: _predict("warm up", {"q": {"type": "noul", "instructions": "Is this a test?"}}),
                         daemon=True, name="laya-warmup").start()


def _predict(state: str, questions: Dict[str, dict]) -> Optional[dict]:
    r = router()
    if r is None:
        return None
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return r.predict(state[:6000], questions)
    except Exception:
        return None


def _log(kind: str, state: str, question: str, options: List[str], answer: Dict, context: str) -> None:
    try:
        from tools.project_paths import project_path
        path = project_path("tom_brain", "decisions.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, "context": context,
                           "state": state[:1500], "question": question, "options": options, **answer},
                          ensure_ascii=False)
        with _log_lock, open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def choose(state: str, question: str, options: Options, *, context: str = "",
           min_conf: Optional[float] = None) -> Optional[Decision]:
    """Laya's pick among `options` (names, or name -> description), or None when Laya is off,
    unavailable, or less confident than `min_conf` (default TOM_LAYA_MIN_CONF)."""
    criteria = dict(options) if isinstance(options, Mapping) else {str(o): str(o) for o in options}
    criteria = {k: (v or k) for k, v in criteria.items() if k}
    if not criteria or not state.strip():
        return None
    if len(criteria) == 1:
        only = next(iter(criteria))
        return Decision(only, 1.0, {only: 1.0}, by="only option")
    out = _predict(state, {"pick": {"type": "choice", "instructions": question, "criteria": criteria}})
    if not out:
        return None
    ans = (out.get("answers") or {}).get("pick") or {}
    choice = str(ans.get("choice") or "")
    probs = {str(k): float(v) for k, v in (ans.get("probabilities") or {}).items()}
    conf = float(ans.get("confidence", probs.get(choice, 0.0)) or 0.0)
    threshold = min_confidence() if min_conf is None else min_conf
    _log("choice", state, question, list(criteria), {"choice": choice, "confidence": round(conf, 3),
                                                      "accepted": conf >= threshold}, context)
    if choice not in criteria or conf < threshold:
        return None
    return Decision(choice, conf, probs)


def yes_no(state: str, question: str, *, context: str = "") -> Optional[float]:
    """Laya's probability that the answer is yes, or None when Laya is off/unavailable."""
    if not state.strip():
        return None
    out = _predict(state, {"q": {"type": "noul", "instructions": question}})
    if not out:
        return None
    ans = (out.get("answers") or {}).get("q") or {}
    try:
        p = float(ans.get("noul"))
    except (TypeError, ValueError):
        return None
    _log("yes_no", state, question, ["yes", "no"], {"p_yes": round(p, 3)}, context)
    return p
