"""
LLM factory — one place that builds every chat model TOM uses.

Providers (TOM_LLM_PROVIDER):
  * "ollama" — fully local via langchain-ollama, plus the aliases "local" /
               "local-llm". The DEFAULT: prompts never leave the machine.
  * "groq"   — hosted, OpenAI-compatible models via langchain-groq. Used ONLY
               when TOM_LLM_PROVIDER=groq is set explicitly (the GUI provider
               toggle sets it). A GROQ_API_KEY on its own does not opt in.

Cloud inference is opt-in (PRD RRM-007, ADR-005, owner decision 2026-10-21);
this reverses the earlier "Groq whenever a key exists" default.
The RAG embedding encoder is always local — Groq has no embeddings endpoint
(see resolve_model("embed")).

Every caller gets a LangChain chat model with the same `.ainvoke()` surface,
so the rest of TOM never needs to know which provider is active.
"""

from __future__ import annotations

import os
import re
from typing import Any

from tools.project_paths import env_file

DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
# Reasoning models spend part of the token budget on hidden reasoning; a tiny
# max_tokens (TOM's chat slot uses 256) can leave the visible answer empty.
_GROQ_MIN_TOKENS = 1024
# Groq accounts differ in which multimodal models they can reach, so there is
# no hard-coded default: empty means "this account has no hosted vision model".
_LOCAL_PROVIDER_ALIASES = ("ollama", "local", "local-llm", "local_llm")


def provider() -> str:
    """Active provider: "ollama" (local, default) or "groq" (hosted, explicit opt-in only)."""
    value = (os.environ.get("TOM_LLM_PROVIDER") or "").strip().lower()
    if value == "groq":
        return "groq"
    # Local aliases, unset or unrecognised: stay on the machine.
    return "ollama"


def groq_vision_model() -> str:
    """Hosted vision model id for image analysis; "" when none is configured."""
    return (os.environ.get("GROQ_VISION_MODEL") or "").strip()


def _env_file_value(key: str) -> str:
    """Value for `key` as written in the project's .env ("" when absent)."""
    path = env_file()
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            if name.strip() == key:
                return value.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def provider_env_conflict() -> str:
    """Message for a shell variable that overrides TOM_LLM_PROVIDER in .env.

    An exported variable normally wins over .env (tests and headless scripts
    depend on that), but a stale `TOM_LLM_PROVIDER=ollama` left in an old
    terminal silently sends TOM back to the local model. Returns "" when there
    is nothing to report.
    """
    process_value = (os.environ.get("TOM_LLM_PROVIDER") or "").strip()
    if not process_value:
        return ""
    file_value = _env_file_value("TOM_LLM_PROVIDER")
    if file_value and file_value.lower() == process_value.lower():
        return ""
    return (f"Heads-up: TOM_LLM_PROVIDER={process_value} is set in this shell and overrides "
            f".env ({file_value or 'not set'}). TOM is running on {describe()}. "
            "Unset it (Remove-Item Env:TOM_LLM_PROVIDER) if .env should decide.")


def set_provider(name: str) -> str:
    """Switch the active provider at runtime (desktop provider dropdown).

    Accepts the same values as TOM_LLM_PROVIDER: "groq", "ollama" and the
    local aliases. Sets the process env, resets the Groq/Ollama model caches
    (a cached list from the other provider must never reach the new one) and
    returns the canonical provider id. Raises ValueError for anything else so
    callers can show the message instead of silently staying put.
    """
    value = (name or "").strip().lower()
    if value in _LOCAL_PROVIDER_ALIASES:
        canonical = "ollama"
    elif value == "groq":
        canonical = "groq"
    else:
        raise ValueError(f"Unknown LLM provider '{(name or '').strip()}'. "
                         "Use 'groq' or 'ollama'.")
    os.environ["TOM_LLM_PROVIDER"] = canonical
    _GROQ_MODEL_CACHE.update({"when": 0.0, "names": []})
    _OLLAMA_MODEL_CACHE.update({"when": 0.0, "names": [], "checked": 0.0})
    return canonical


def persist_provider(name: str, env_path=None) -> None:
    """Write TOM_LLM_PROVIDER into the project .env so a restart keeps it.

    Same replace-or-append contract as TomAgent._persist_model_env. The file
    is the user's live config, so any error is reported, never raised.
    """
    try:
        if env_path is None:
            env_path = env_file()            # TOM_ENV_FILE in tests
        lines: list = env_path.read_text(encoding="utf-8").splitlines() \
            if env_path.is_file() else []
        pattern = re.compile(r"^\s*(?:export\s+)?TOM_LLM_PROVIDER\s*=")
        replaced = False
        for i, line in enumerate(lines):
            if pattern.match(line):
                lines[i] = f"TOM_LLM_PROVIDER={name}"
                replaced = True
                break
        if not replaced:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"TOM_LLM_PROVIDER={name}")
        env_path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    except Exception as exc:
        print(f"[LLM_FACTORY] Could not persist provider to .env: {exc}")


def groq_model(slot: str = "primary") -> str:
    """Model id for a slot when running on Groq. Slot: primary | fast | code."""
    base = os.environ.get("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL
    if slot == "fast":
        return os.environ.get("GROQ_FAST_MODEL", "").strip() or base
    if slot == "code":
        return os.environ.get("GROQ_CODE_MODEL", "").strip() or base
    return base


# ── Groq model listing (desktop dropdown) ────────────────────────────────────
# The desktop dropdown must offer exactly what the ACTIVE provider can serve.
# Groq has no local-model concept, so an Ollama tag such as "gemma4:latest" must
# never reach it: the dropdown used to persist that name as GROQ_MODEL and every
# chat call then failed with Groq's "model not found".
_GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
_GROQ_USER_AGENT = "TOM/1.0"
_GROQ_MODEL_CACHE_SECONDS = 300
_GROQ_MODEL_CACHE: dict = {"when": 0.0, "names": []}
# Groq serves more than chat models (speech-to-text, TTS, guard and embedding
# endpoints); none of those belong in a chat dropdown.
_GROQ_NON_CHAT_MARKERS = ("whisper", "tts", "orpheus", "guard", "embed", "rerank")


def is_groq_chat_model(name: str) -> bool:
    """True when `name` could be a Groq chat model id.

    Groq ids are namespaced ("openai/gpt-oss-120b") or bare
    ("llama-3.3-70b-versatile"). Ollama tags always carry a ":tag" suffix, so a
    colon proves the name belongs to the local provider — or that the configured
    Groq id was overwritten by one — and is rejected.
    """
    name = (name or "").strip()
    if not name or ":" in name:
        return False
    lowered = name.lower()
    return not any(marker in lowered for marker in _GROQ_NON_CHAT_MARKERS)


def groq_configured_models() -> list:
    """Groq model ids pinned in .env, in slot order (primary, fast, code)."""
    names: list = []
    for slot in ("primary", "fast", "code"):
        name = groq_model(slot)
        if name and name not in names:
            names.append(name)
    return names


def groq_available_models(api_key: str = "", timeout: float = 5.0) -> list:
    """Model ids the Groq key can reach, straight from the API (5 min cache).

    Returns [] when the key is missing or Groq is unreachable, so callers fall
    back to the ids configured in .env. Never calls Ollama.
    """
    import time as _time
    key = (api_key or os.environ.get("GROQ_API_KEY", "")).strip()
    if not key:
        return []
    now = _time.time()
    cached = _GROQ_MODEL_CACHE["names"]
    if cached and now - _GROQ_MODEL_CACHE["when"] < _GROQ_MODEL_CACHE_SECONDS:
        return list(cached)
    try:
        import json as _json
        import urllib.request as _ur
        # Groq sits behind Cloudflare, which answers 403 to the literal default
        # urllib user-agent; any other UA (this one included) is accepted.
        request = _ur.Request(_GROQ_MODELS_URL, method="GET",
                              headers={"Authorization": f"Bearer {key}",
                                       "User-Agent": _GROQ_USER_AGENT})
        with _ur.urlopen(request, timeout=timeout) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
        names = [m.get("id", "") for m in payload.get("data", []) if m.get("id")]
        if names:
            _GROQ_MODEL_CACHE.update({"when": now, "names": names})
            return names
        return list(cached)
    except Exception:
        return list(cached)


def groq_dropdown_models(timeout: float = 5.0) -> list:
    """Chat models the desktop dropdown may offer while Groq is the provider.

    Live account models first, then the ids pinned in .env so the current
    setting stays selectable. Ollama-shaped entries are dropped even when they
    came from .env: that is how a GROQ_MODEL corrupted by the old dropdown gets
    healed instead of offered again. Never returns a "model:tag" name.
    """
    names: list = []
    for name in groq_available_models(timeout=timeout):
        if is_groq_chat_model(name) and name not in names:
            names.append(name)
    for name in groq_configured_models():
        if is_groq_chat_model(name) and name not in names:
            names.append(name)
    return names


def groq_model_switch_rejection(model_name: str) -> str:
    """Why the desktop dropdown must refuse `model_name` while Groq is active.

    "" means the switch is safe; anything else is the message for the user. A
    colon is Ollama's "<model>:<tag>" shape, so refusing it here guarantees no
    local tag can ever be persisted as GROQ_MODEL again.
    """
    name = (model_name or "").strip()
    if name and is_groq_chat_model(name):
        return ""
    return (f"'{name}' is not a Groq chat model, so the model was left unchanged. "
            "Groq is the active provider — pick a Groq model from the dropdown, "
            f"or set TOM_LLM_PROVIDER=ollama in .env to run '{name or 'it'}' locally.")


# ── Ollama model resolution ──────────────────────────────────────────────────
# Slot defaults. Every slot is overridable in .env via OLLAMA_MODEL,
# OLLAMA_FAST_MODEL, OLLAMA_CODE_MODEL, OLLAMA_EMBED_MODEL.
_SLOT_DEFAULTS = {
    "primary": "gemma4:latest",
    "fast":    "qwen2.5-coder:7b-instruct",
    "code":    "qwen2.5-coder:7b-instruct",
    "embed":   "nomic-embed-text:latest",
}
# The primary slot is OLLAMA_MODEL (not OLLAMA_PRIMARY_MODEL).
_SLOT_ENV = {
    "primary": "OLLAMA_MODEL",
    "fast":    "OLLAMA_FAST_MODEL",
    "code":    "OLLAMA_CODE_MODEL",
    "embed":   "OLLAMA_EMBED_MODEL",
}


def _is_embed_model(name: str) -> bool:
    """Embedding-only models (nomic-embed-text, mxbai-embed-large, ...) cannot chat."""
    return "embed" in name.lower()


def _configured_model(slot: str) -> str:
    return (os.environ.get(_SLOT_ENV[slot], "") or "").strip() or _SLOT_DEFAULTS[slot]

_OLLAMA_MODEL_CACHE = {"when": 0.0, "names": [], "checked": 0.0}


def ollama_installed_models() -> list:
    """Names of models currently installed on the Ollama server (60 s cache).

    Returns [] when the server is unreachable and nothing has been cached —
    callers then fall back to the configured name. A failed probe is also
    throttled (10 s) so a burst of calls in one process start-up (one per
    model slot: primary/fast/code/embed, each read twice during agent
    construction) doesn't each pay the full connection timeout while Ollama
    is offline -- without this, four slots meant up to eight full network
    round-trips (~4s each on Windows, where "localhost" resolution is slow)
    on every single launch.
    """
    import time as _time
    now = _time.time()
    cached = _OLLAMA_MODEL_CACHE["names"]
    if cached and now - _OLLAMA_MODEL_CACHE["when"] < 60:
        return list(cached)
    if not cached and now - _OLLAMA_MODEL_CACHE["checked"] < 10:
        return []
    _OLLAMA_MODEL_CACHE["checked"] = now
    try:
        import json as _json
        import urllib.request as _ur
        base_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
        with _ur.urlopen(f"{base_url}/api/tags", timeout=5) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
        names = [m.get("name", "") for m in payload.get("models", []) if m.get("name")]
        if names:
            _OLLAMA_MODEL_CACHE.update({"when": now, "names": names})
        return names
    except Exception:
        return list(cached)


def ollama_dropdown_models() -> list:
    """Chat models installed on the local Ollama server, for the dropdown.

    Embedding-only models are excluded (they cannot chat) so the desktop
    dropdown can never switch a chat slot onto nomic-embed-text. When the
    server is unreachable it falls back to the configured primary slot, whose
    real "ollama pull" error surfaces on the first chat instead.
    """
    installed = ollama_installed_models()
    names = [m for m in installed if not _is_embed_model(m)]
    if not names:
        return [_configured_model("primary")]
    return names


def resolve_model(slot: str = "primary") -> str:
    """Configured model for a slot, resolved against what Ollama actually has.

    Order: .env override -> slot default -> (if that is not installed) another
    tag of the same model -> the first installed model of the right kind
    (embedding model for the embed slot, chat model otherwise). Prevents the
    404 "model not found" failure when a configured model was never pulled.
    """
    slot = slot if slot in _SLOT_DEFAULTS else "primary"
    if provider() != "ollama":
        # Embeddings always come from Ollama (RAG); chat slots come from Groq.
        return _configured_model("embed") if slot == "embed" else groq_model(slot)
    candidate = _configured_model(slot)
    installed = ollama_installed_models()
    if not installed or candidate in installed:
        # Server unreachable (keep configured name - caller reports the real
        # error later) or the configured model exists.
        return candidate
    want_embed = slot == "embed"
    stem = candidate.split(":")[0]
    same_stem = [m for m in installed if m.split(":")[0] == stem]
    right_kind = [m for m in installed if _is_embed_model(m) == want_embed]
    if not (same_stem or right_kind):
        # Nothing suitable is installed; keep the configured name so the real
        # "ollama pull" error surfaces instead of a confusing wrong-kind model.
        return candidate
    resolved = (same_stem or right_kind)[0]
    print(f"[LLM_FACTORY] {slot} model '{candidate}' is not installed on Ollama; "
          f"using '{resolved}' instead. Permanent fix: ollama pull {candidate}")
    return resolved


def _local_max_tokens() -> int:
    try:
        from tom_core.resources.model_router import local_max_tokens
        return local_max_tokens()
    except Exception:
        return -1


def make_chat_model(model: str, max_tokens: int = 4096, temperature: float = 0.1,
                    profile: str = "chat") -> Any:
    """Build a chat model for the active provider.

    `model` is the Ollama model name; it is ignored on Groq (the Groq model is
    chosen by GROQ_MODEL / GROQ_FAST_MODEL / GROQ_CODE_MODEL through the caller).
    """
    if provider() == "groq":
        return make_groq_model(model, max_tokens=max_tokens, temperature=temperature)

    from langchain_ollama import ChatOllama

    base_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")

    # Auto-repair: if the requested model is not installed, Ollama answers
    # every call with 404 "model not found". Swap in a model that IS
    # installed so TOM keeps working (the desktop app shows the real
    # "ollama pull <name>" fix at startup).
    try:
        installed = ollama_installed_models()
        if installed and model not in installed:
            # Same-model/other-tag fallback first (e.g. 'qwen2.5-coder:latest'
            # when only that tag exists), then any installed chat model.
            stem = model.split(":")[0]
            tag_match = next((m for m in installed if m.split(":")[0] == stem), None)
            chat_match = next((m for m in installed if not _is_embed_model(m)), None)
            resolved = tag_match or chat_match or model
            if resolved != model:
                print(f"[LLM_FACTORY] Model '{model}' not installed on Ollama - "
                      f"using '{resolved}' instead. Permanent fix: ollama pull {model}")
                model = resolved
    except Exception:
        pass  # never let the safety net break model construction

    kwargs: dict = {
        "model": model,
        "base_url": base_url,
        "temperature": temperature,
        # local: no answer-length cap unless TOM_LOCAL_MAX_TOKENS sets one (owner, 2026-10-29); the
        # caller's max_tokens only applies to the paid cloud provider
        "num_predict": _local_max_tokens(),
    }
    # Qwen 3.x models emit their reasoning separately. With TOM's compact
    # chat budget, the reasoning can consume every generated token and leave
    # the visible response empty. Disable it for normal assistant responses.
    # R6 (RRM-002/003): fit the model into the VRAM measured free now, or pick a fallback.
    if os.environ.get("TOM_LLM_ADMISSION", "1") != "0":
        try:
            from tom_core.resources.llm_admission import cached_admit
            adm = cached_admit(model, profile)
            if adm.model != model:
                print(f"[LLM_FACTORY] {adm.reason}")
                kwargs["model"] = model = adm.model
            elif adm.decision not in ("gpu", "unmeasured"):
                print(f"[LLM_FACTORY] {model}: {adm.reason}")
            kwargs["num_ctx"] = adm.num_ctx
            if adm.num_gpu is not None:
                kwargs["num_gpu"] = adm.num_gpu
        except Exception:
            pass  # admission is advisory; never block model construction
    # RRM-006: idle models are unloaded by Ollama after keep_alive (Ollama's default is 5 minutes).
    if os.environ.get("TOM_OLLAMA_KEEP_ALIVE", "").strip():
        kwargs["keep_alive"] = os.environ["TOM_OLLAMA_KEEP_ALIVE"].strip()
    if "qwen3" in model.lower():
        kwargs["reasoning"] = False
    return ChatOllama(**kwargs)


def oom_fallback_model(model_obj: Any) -> "tuple[Any, str]":
    """AT-009: the single retry after an out-of-memory failure. Returns (new model, reason), or
    (None, reason) when there is nothing smaller to try (e.g. a cloud model)."""
    name = getattr(model_obj, "model", "")
    if not name or provider() == "groq":
        return None, "out of memory, and no local fallback applies"
    from tom_core.resources.llm_admission import fallback_after_oom
    adm = fallback_after_oom(name, getattr(model_obj, "num_ctx", None))
    try:
        new = model_obj.model_copy(update={"model": adm.model, "num_ctx": adm.num_ctx,
                                           **({"num_gpu": adm.num_gpu} if adm.num_gpu is not None else {})})
    except Exception:
        return None, f"out of memory; could not build the fallback ({adm.reason})"
    return new, adm.reason


def make_groq_model(model: str, max_tokens: int = 4096, temperature: float = 0.1) -> Any:
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("TOM_LLM_PROVIDER=groq but GROQ_API_KEY is not set. "
                           "Add it to .env or switch TOM_LLM_PROVIDER back to ollama.")
    try:
        from langchain_groq import ChatGroq
    except ImportError as exc:  # pragma: no cover - dependency hint
        raise RuntimeError("langchain-groq is not installed. Fix: pip install langchain-groq") from exc

    kwargs: dict = {
        "model": model,
        "api_key": api_key,
        "temperature": temperature,
        "max_tokens": max(int(max_tokens), _GROQ_MIN_TOKENS),
        "max_retries": 2,
        "timeout": float(os.environ.get("OLLAMA_TIMEOUT_SECONDS", "120")),
    }
    # Qwen3 emits <think> blocks unless reasoning output is hidden.
    if "qwen" in model.lower():
        kwargs["reasoning_format"] = "hidden"
    return ChatGroq(**kwargs)


def describe() -> str:
    """Human-readable one-liner for status screens."""
    if provider() == "groq":
        return f"Groq ({groq_model('primary')})"
    return f"Ollama ({resolve_model('primary')})"
