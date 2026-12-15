"""(Scan 1.0 build 4;-.4): one place for an AI provider's key.

Plain words: a key is cleaned before it is stored (spaces, line endings -- Windows adds "\\r" when a key is piped --
a byte-order mark and quotes come off), refused when it cannot be a key (the word "true", a placeholder, something
too short), tested with one free call before it is stored, cleaned again before it is sent (a key stored earlier
with "\\r" still works), and shown only by its last four characters.

    clean(raw) -> key            ValueError (plain words) when it cannot be a key
    tail(key)  -> "...WXYZ"
    check(endpoint, key)         {"ok", "message"} -- GET <base>/models: free, reads nothing of yours
    for_sending(key)             stripped only -- never refuses (a call must not break on an old stored key)
    read(api_key, api_key_env, api_key_stdin)   the raw key from the command line's three ways
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

# (A11): hosted providers chosen BY NAME -- their official chat-completions address (OpenAI-style
# APIs: a Bearer key, /chat/completions, /models). Models are NOT listed here -- they change; the key check reads the
# models the key may use from the provider itself. Any other OpenAI-style service still works by its address.
HOSTED = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "deepseek": "https://api.deepseek.com/chat/completions",
}

_JUNK = {"true", "false", "yes", "no", "null", "undefined", "key", "apikey", "api_key", "your_key", "yourkey",
         "changeme", "secret", "password", "test", "xxx"}
_STRIP = " \t\r\n\ufeff\u200b\u00a0'\""
MIN_LENGTH = 20


def for_sending(key: Optional[str]) -> str:
    return (key or "").strip(_STRIP)


def clean(raw: Optional[str]) -> str:
    key = for_sending(raw)
    if not key:
        raise ValueError("The key is empty.")
    if key.lower() in _JUNK or (key.startswith("<") and key.endswith(">")) or key.startswith("${"):
        raise ValueError(f"'{key if len(key) < 30 else key[:8] + '...'}' is not a key -- paste the key itself.")
    if re.search(r"\s", key):
        raise ValueError("The key contains a space or a line break inside it -- paste it again, on one line.")
    if re.search(r"(x{12,}|\.{6,}|0{16,}|\*{6,})", key, re.I):
        raise ValueError("This looks like a placeholder, not a key -- paste the real key.")
    if len(key) < MIN_LENGTH:
        raise ValueError(f"The key is too short ({len(key)} characters) to be a provider's key.")
    return key


def tail(key: Optional[str]) -> str:
    k = for_sending(key)
    return "..." + k[-4:] if len(k) >= 8 else "..."


def models_url(endpoint: str) -> str:
    """The provider's free model list next to its chat / embeddings address (OpenAI-style APIs: OpenAI,
    OpenRouter, Ollama, vLLM ...)."""
    e = (endpoint or "").rstrip("/")
    for suffix in ("/chat/completions", "/embeddings", "/completions", "/responses"):
        if e.endswith(suffix):
            e = e[: -len(suffix)]
            break
    return e + "/models"


def check(endpoint: str, key: str, timeout: int = 15) -> Dict[str, Any]:
    """One free call: list the models this key may use. Nothing of the workspace is sent."""
    url = models_url(endpoint)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {for_sending(key)}"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
        models = sorted({str(m.get("id")) for m in (body.get("data") or []) if isinstance(m, dict) and m.get("id")})
        return {"ok": True, "message": f"The provider accepted the key ({tail(key)}).", "models": models}
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return {"ok": False, "message": f"The provider refused this key ({exc.code}) -- {tail(key)}. Check that it "
                                            f"is the whole key, for this provider, and not revoked."}
        return {"ok": False, "message": f"The provider answered {exc.code} when the key was tested -- {tail(key)}."}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "message": f"The key could not be tested: {url} did not answer ({getattr(exc, 'reason', exc)}). "
                                        f"Check the address, or store it untested with --no-check."}


GEMINI_MODELS = "https://generativelanguage.googleapis.com/v1beta/models"


def check_gemini(key: str, timeout: int = 15) -> Dict[str, Any]:
    req = urllib.request.Request(GEMINI_MODELS, headers={"x-goog-api-key": for_sending(key)}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return {"ok": True, "message": f"The provider accepted the key ({tail(key)})."}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "message": f"The provider refused this key ({exc.code}) -- {tail(key)}."}
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "message": f"The key could not be tested ({getattr(exc, 'reason', exc)}); store it "
                                        f"untested with --no-check."}


def read(api_key: Optional[str], api_key_env: Optional[str] = None, api_key_stdin: bool = False
         ) -> Tuple[Optional[str], str]:
    """(the raw key, where it came from in plain words) -- standard input is the safe way from PowerShell."""
    if api_key_stdin:
        return sys.stdin.readline(), "standard input"
    if api_key_env:
        return os.environ.get(api_key_env), f"the environment variable {api_key_env}"
    return api_key, "the command line"


def prepare(raw: Optional[str], endpoint: str, no_check: bool = False, checker=None) -> Tuple[str, str]:
    """For the setup commands: (the clean key, a sentence about its test). ValueError (plain) when it must not be
    stored. 'none' passes through -- an unauthenticated local endpoint."""
    if for_sending(raw).lower() == "none":
        return "none", "No key: an unauthenticated local endpoint."
    key = clean(raw)
    if no_check:
        return key, f"Stored {tail(key)} -- not tested (--no-check)."
    res = checker(key) if checker else check(endpoint, key)
    if not res["ok"]:
        raise ValueError(res["message"])
    return key, res["message"]


def prepare_hosted(raw: Optional[str], provider: str, endpoint: Optional[str], model: Optional[str],
                   no_check: bool = False) -> Tuple[str, str, str, str]:
    """for the setup commands -- (clean key, endpoint, model, sentence). The endpoint comes from the
    named provider when not given; the key is checked and the provider's own model list read: no model -> refused
    with the list; a model the key may not use -> refused with the list. ValueError (plain) when nothing is stored."""
    endpoint = endpoint or HOSTED.get((provider or "").lower())
    if not endpoint:
        raise ValueError(f"'{provider}' needs --endpoint (its chat-completions address); named providers: "
                         f"{', '.join(sorted(HOSTED))}.")
    if for_sending(raw).lower() == "none":
        if not model:
            raise ValueError("Give the model with --model.")
        return "none", endpoint, model, "No key: an unauthenticated local endpoint."
    key = clean(raw)
    if no_check:
        if not model:
            raise ValueError("Give the model with --model (with --no-check the provider's list is not read).")
        return key, endpoint, model, f"Stored {tail(key)} -- not tested (--no-check)."
    res = check(endpoint, key)
    if not res["ok"]:
        raise ValueError(res["message"])
    models = res.get("models") or []
    if not model:
        raise ValueError("Choose the model with --model. This key may use: " + (", ".join(models) or "(the provider "
                         "listed none)") + ".")
    if models and model not in models:
        raise ValueError(f"This key may not use the model '{model}'. It may use: {', '.join(models)}.")
    return key, endpoint, model, res["message"]
