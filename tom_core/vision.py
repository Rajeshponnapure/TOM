"""The local vision model, asked the way that actually returns an answer.

Why this exists (measured 2026-10-29 on the owner's RTX 5060): qwen3.5 is a *thinking* model. Asked
through /api/generate without `"think": false`, it spends the whole token budget thinking and the
visible `response` comes back EMPTY — so the game autopilot's 8-token decision was always "NONE" and
TOM never acted on what it saw. With thinking off the same frame was answered ("WhatsApp") in 0.4 s.

    model = vision_model()                       # an installed model that can see, or ""
    text  = ask("What app is this?", [png])      # plain text
    data  = ask(prompt, [png], schema={...})     # JSON object (Ollama structured output)
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

# Preference order when several vision models are installed. The 4b fits next to the desktop app in
# 8 GB of VRAM; the 9b measured slower than the 1 GB headroom allows (llm_admission), so it's second.
PREFERRED = ("qwen3.5:4b", "qwen3.5:9b", "qwen2.5vl:7b", "qwen2.5vl:3b", "llama3.2-vision:11b",
             "minicpm-v:8b", "llava:7b", "moondream:latest")

_cache: Dict[str, Any] = {"at": 0.0, "models": []}


def base_url() -> str:
    return os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")


def installed_vision_models(timeout: float = 4.0) -> List[str]:
    """Installed Ollama models whose capabilities include vision (cached for a minute)."""
    if time.monotonic() - _cache["at"] < 60 and _cache["models"]:
        return list(_cache["models"])
    try:
        with urllib.request.urlopen(f"{base_url()}/api/tags", timeout=timeout) as resp:
            tags = json.loads(resp.read()).get("models", [])
    except Exception:
        return []
    found = [m.get("name", "") for m in tags if "vision" in (m.get("capabilities") or [])]
    if not any("capabilities" in m for m in tags):            # older Ollama: no capabilities field
        found = [m.get("name", "") for m in tags
                 if any(k in m.get("name", "").lower() for k in ("vl", "vision", "llava", "minicpm-v",
                                                                  "moondream", "qwen3.5", "gemma3"))]
    _cache.update(at=time.monotonic(), models=found)
    return list(found)


def vision_model(preferred: str = "") -> str:
    """TOM_VISION_MODEL if set, else `preferred` if installed, else the best installed vision model."""
    wanted = os.environ.get("TOM_VISION_MODEL", "").strip() or preferred
    models = installed_vision_models()
    if wanted and (wanted in models or not models):
        return wanted
    for name in PREFERRED:
        if name in models:
            return name
    return models[0] if models else ""


def _thinks(model: str) -> bool:
    m = model.lower()
    return any(k in m for k in ("qwen3", "deepseek-r1", "gpt-oss", "magistral"))


def ask(prompt: str, images: Sequence[bytes] = (), *, model: str = "", schema: Optional[dict] = None,
        system: str = "", max_tokens: int = 400, temperature: float = 0.1, timeout: float = 90.0) -> Any:
    """Ask the vision model. Returns the text, or the parsed JSON object when `schema` is given.
    Raises RuntimeError when no vision model is installed or the answer is empty/unparsable."""
    model = model or vision_model()
    if not model:
        raise RuntimeError("No local vision model is installed (try: ollama pull qwen3.5:4b).")
    body: Dict[str, Any] = {"model": model, "prompt": prompt, "stream": False,
                            "options": {"temperature": temperature, "num_predict": max_tokens}}
    if images:
        body["images"] = [base64.b64encode(img).decode() for img in images]
    if system:
        body["system"] = system
    if _thinks(model):
        body["think"] = False
    if schema is not None:
        body["format"] = schema
    keep = os.environ.get("TOM_OLLAMA_KEEP_ALIVE", "").strip()
    if keep:
        body["keep_alive"] = keep
    req = urllib.request.Request(f"{base_url()}/api/generate", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        out = json.loads(resp.read())
    text = (out.get("response") or "").strip()
    if not text:
        raise RuntimeError(f"{model} returned an empty answer.")
    if schema is None:
        return text
    try:
        return json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise RuntimeError(f"{model} did not return JSON: {text[:200]}") from None
