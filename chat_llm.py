"""
chat_llm.py. A shared, provider-agnostic chat
completion caller, introduced to support a genuinely different class of
provider than this codebase has had until now: an OpenAI-API-compatible
but NOT-OpenAI-hosted endpoint (OpenRouter, Fireworks, a self-hosted
vLLM/Ollama instance) serving an open-weight model like gpt-oss-20b.

Revisits "own minimal copy in every phase" precedent
on purpose, for a stated reason: was about keeping each phase's
BUSINESS logic independent (what prompt to build, what to do with the
response), not about re-deriving HTTP/provider plumbing five times.
Provider/endpoint switching is infrastructure, the same category as
database.py or credential_security.py -- exactly the kind of thing that
SHOULD be centralized, since a bug fixed in one copy but not the other
four is a real, likely failure mode once there's genuine multi-provider
complexity to get right. The five existing per-script _call_chat()
copies (layer3_retrieval.py, suggest_metrics.py, suggest_business_
rules.py, suggest_glossary_terms.py, update_ai_layer.py/test_llm_
description_full.py) are DELIBERATELY NOT refactored to use this yet --
a stated, separate follow-up, not silently left undone -- so nothing
already verified this session risks breaking in the same pass that
introduces new infrastructure.

two INDEPENDENT config paths share this module's
actual HTTP-calling code (`_do_chat_request()`) but resolve from
genuinely separate tables, deliberately not one shared config with a
"purpose" flag:
  - call_chat() / get_active_chat_config() -- "Implementation" work
    (term): descriptions, tags, suggestions. Platform-paid.
    Falls back to today's implicit OpenAI/gpt-4o-mini behavior if
    chat_provider_config isn't set up -- a strict superset of existing
    behavior, zero risk to adopt.
  - call_sql_agent_chat() / get_active_sql_agent_config() -- Phase 15's
    actual NL2SQL generation. Customer-paid (own explicit billing
    split). Deliberately has NO fallback to the Implementation config --
    silently defaulting a customer-funded operation to platform-paid
    infrastructure would quietly undo the entire point of keeping these
    separate; an unconfigured tenant gets a clear error instead.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional

import ai_keys
import credential_security
import database

logger = logging.getLogger("byod.chat_llm")

DEFAULT_ENDPOINT = "https://api.openai.com/v1/chat/completions"
DEFAULT_TIMEOUT = 60    # seconds -- unchanged, plain (non-reasoning) calls
REASONING_TIMEOUT = 300  # seconds: reasoning_effort calls can genuinely run long,
                        # especially over a large prompt with an uncapped response; a hit read
                        # timeout here is the normal shape of these calls, not a rare edge case.
# gpt-4o-mini leaves OpenAI's API on 2027-01-14 (OpenAI names gpt-6-luna as its replacement);
# the fallback -- a workspace with no chat model chosen -- uses gpt-6-luna at a low reasoning effort
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_REASONING_EFFORT = "low"

# pricing varies genuinely by provider/model -- using
# gpt-4o-mini's $0.15/$0.60 for a totally different model would silently
# misreport real spend, exactly the kind of mistake found and fixed
# for embedding vs. chat cost. Keyed by (provider, model); unknown pairs
# fall back to cost=None (see _do_chat_request()) rather than a guessed
# number. OpenRouter's gpt-oss-20b price is an approximation, not exact
# real-time pricing -- it varies slightly by which upstream host
# OpenRouter routes a given request to; checked directly (web search,
# this session) rather than assumed, but stated here as approximate,
# not authoritative.
KNOWN_PRICING = {
    ("openai", "gpt-4o-mini"): (0.15, 0.60),
    ("openai", "gpt-6-luna"): (0.10, 0.50),  # standard short-context rate, permanent (not promotional) as of
                                             # 2026-09-23, confirmed across OpenAI's own pricing page and several
                                             # independent trackers. Long-context (>272K input tokens) and
                                             # batch/flex tiers price differently and are NOT this rate -- a call
                                             # that crosses that boundary will under-report its real cost here.
    ("openrouter", "openai/gpt-oss-20b"): (0.03, 0.14),  # approximate -- varies by routed provider
}
_PRICING_WARNED: set = set()  # (provider, model) pairs already warned about this process
                              # a missing price is worth saying once per run, not once per LLM call.


def get_active_chat_config(tenant_id: str) -> Dict[str, Any]:
    """
    Implementation config (term) -- platform-paid. Resolves to a
    tenant's configured chat_provider_config if one is active;
    otherwise falls back to EXACTLY today's implicit behavior (OpenAI,
    gpt-4o-mini, reusing embedding_provider_config's key) -- this
    fallback is what makes adopting this module later a zero-risk,
    opt-in change rather than a migration every existing script must
    make at once.
    """
    row = database.fetch_one(
        "SELECT provider, model, endpoint, credential, reasoning_effort FROM chat_provider_config "
        "WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY updated_at DESC, created_at DESC LIMIT 1",
        {"tid": tenant_id},
    )
    if row:
        return {
            "provider": row["provider"], "model": row["model"], "endpoint": row["endpoint"],
            "api_key": credential_security.decrypt_credential(row["credential"]),
            "reasoning_effort": row.get("reasoning_effort"),
        }

    # Fallback: today's implicit behavior, unchanged. Reuses
    # embedding_provider_config's OpenAI credential -- the same reuse
    # every existing script already does, not a new assumption.
    emb_row = database.fetch_one(
        "SELECT credential FROM embedding_provider_config WHERE tenant_id = :tid AND provider = 'openai' "
        "AND active_flag = TRUE ORDER BY created_at LIMIT 1",
        {"tid": tenant_id},
    )
    if not emb_row:
        raise RuntimeError(
            f"No chat_provider_config AND no active OpenAI embedding_provider_config for tenant '{tenant_id}'. "
            "Run setup_embedding_provider.py or setup_chat_provider.py first."
        )
    return {
        "provider": "openai", "model": DEFAULT_MODEL, "endpoint": DEFAULT_ENDPOINT,
        "api_key": credential_security.decrypt_credential(emb_row["credential"]),
        "reasoning_effort": DEFAULT_REASONING_EFFORT,
    }


import contextlib
import contextvars

_SQL_AGENT_OVERRIDE: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("sql_agent_override",
                                                                                                 default=None)


@contextlib.contextmanager
def measuring_sql_agent(config: Dict[str, Any]):
    """while a model is MEASURED, Ask writes its queries with this model -- in this process only;
    the workspace's stored choice is never changed, so a measurement cannot change what anyone else gets."""
    token = _SQL_AGENT_OVERRIDE.set(dict(config))
    try:
        yield
    finally:
        _SQL_AGENT_OVERRIDE.reset(token)


def measuring() -> bool:
    return _SQL_AGENT_OVERRIDE.get() is not None


def get_active_sql_agent_config(tenant_id: str) -> Dict[str, Any]:
    """
    SQL Agent config (term) -- customer-paid.
    Resolves ONLY from sql_agent_provider_config -- deliberately NO
    fallback to get_active_chat_config()/the Implementation config, even
    though that would be technically easy. entire reason for
    splitting these into two configs was a billing separation, stated
    explicitly ("the SQL Agent's generation billed to the customer,
    using their own key") -- silently falling back to platform-paid
    infrastructure here would quietly bill the platform for something
    meant to be customer-funded, undoing the whole point rather than
    just being a convenience. An unconfigured tenant gets a clear,
    actionable error instead of a silent, wrong billing outcome.
    """
    if _SQL_AGENT_OVERRIDE.get() is not None:            # a measurement in progress
        return dict(_SQL_AGENT_OVERRIDE.get())
    row = database.fetch_one(
        "SELECT provider, model, endpoint, credential FROM sql_agent_provider_config "
        "WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY created_at DESC LIMIT 1",
        {"tid": tenant_id},
    )
    if not row:
        raise RuntimeError(
            f"No active sql_agent_provider_config for tenant '{tenant_id}'. This is a customer-paid "
            "credential, deliberately separate from the platform-paid Implementation config (DECISIONS.md #98/#123) "
            "-- run setup_sql_agent_provider.py first. There is no fallback to the Implementation config by design."
        )
    return {
        "provider": row["provider"], "model": row["model"], "endpoint": row["endpoint"],
        "api_key": credential_security.decrypt_credential(row["credential"]),
    }


def _reasoning_safe_retry_body(exc: "urllib.error.HTTPError", body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """reasoning-family models (o-series, GPT-5+, and now
    GPT-6) reject `max_tokens` and `temperature` outright over
    /chat/completions, requiring `max_completion_tokens` instead --
    confirmed directly against a real 400 from gpt-6-luna, not assumed.
    Rather than hardcode a model-name list (stale the moment a new model
    ships -- exactly what just happened with gpt-6-luna, released after
    this codebase's own knowledge), this reads the error OpenAI already
    sends back and reacts to it: `{"error": {"code": "unsupported_parameter",
    "param": "max_tokens"}}` names the exact parameter to drop or rename.
    Returns a retry body (max_tokens -> max_completion_tokens, temperature
    and top_p removed) if the error matches this known, narrow shape;
    None otherwise, so any other failure (auth, rate limit, a genuinely
    malformed request) propagates unchanged and is never retried."""
    if exc.code != 400:
        return None
    try:
        payload = json.loads(exc.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 -- not a JSON error body -- nothing to react to
        return None
    err = payload.get("error") or {}
    if err.get("code") != "unsupported_parameter" or err.get("param") not in ("max_tokens", "temperature", "top_p"):
        return None
    return _reasoning_safe_body(body)


def _reasoning_safe_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """The transform itself, factored out so it can be applied BEFORE the
    first attempt (once a model is known to need it)
    as well as after a rejection."""
    safe = dict(body)
    if "max_tokens" in safe:
        # not a rename any more -- the answer length plus thinking headroom
        safe["max_completion_tokens"] = reasoning_budget(safe.pop("max_tokens"), safe.get("reasoning_effort"))
    safe.pop("temperature", None)
    safe.pop("top_p", None)
    return safe


# thinking headroom for reasoning models. A caller's
# max_tokens means "how long my ANSWER may be"; a reasoning model spends
# max_completion_tokens on thinking AND answer, so the answer-sized number
# alone starves it (empty answers). Headroom is added per reasoning
# effort; env-overridable. Effort unknown (a model found to be reasoning by
# the rejection) -> medium. A caller that already asks for at least the
# headroom (the consultant, the reference generators) has sized for thinking
# itself and is left alone.
REASONING_HEADROOM = {
    "none": int(os.environ.get("BYOD_REASONING_HEADROOM_LOW", "2000")),
    "low": int(os.environ.get("BYOD_REASONING_HEADROOM_LOW", "2000")),
    "medium": int(os.environ.get("BYOD_REASONING_HEADROOM_MEDIUM", "4000")),
    "high": int(os.environ.get("BYOD_REASONING_HEADROOM_HIGH", "16000")),
    "xhigh": int(os.environ.get("BYOD_REASONING_HEADROOM_HIGH", "16000")) * 2,
    "max": int(os.environ.get("BYOD_REASONING_HEADROOM_HIGH", "16000")) * 2,
}


def reasoning_budget(answer_tokens: int, reasoning_effort: Optional[str], multiplier: int = 1) -> int:
    """max_completion_tokens for a reasoning model: the answer plus thinking room."""
    headroom = REASONING_HEADROOM.get((reasoning_effort or "medium").lower(), REASONING_HEADROOM["medium"]) * multiplier
    if answer_tokens >= headroom:
        return answer_tokens * multiplier
    return answer_tokens + headroom


_REASONING_SAFE_MODELS: set = set()  # (provider, model) pairs already known, this process,
                                     # to need the max_completion_tokens/no-temperature shape -- see below.


def _headers(api_key: Optional[str]) -> Dict[str, str]:
    """the key cleaned; NO Authorization header for a keyless local model service."""
    key = ai_keys.for_sending(api_key)
    h = {"Content-Type": "application/json"}
    if key and key.lower() != "none":
        h["Authorization"] = f"Bearer {key}"
    return h


def _post_chat(config: Dict[str, Any], body: Dict[str, Any], timeout: int = 60) -> Dict[str, Any]:
    req = urllib.request.Request(
        config["endpoint"],
        data=json.dumps(body).encode("utf-8"),
        # a key stored with "\r" (piped from Windows) sent "Bearer <key>\r" -- refused
        headers=_headers(config.get("api_key")),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_NO_SCHEMA_MODELS: set = set()  # (provider, model) pairs that rejected response_format


def _schema_rejected(exc: "urllib.error.HTTPError") -> bool:
    """a 400 that names the response format -- the provider (or model) does not take a schema."""
    if getattr(exc, "code", None) != 400:
        return False
    try:
        body = exc.read().decode("utf-8", "replace").lower()
    except Exception:  # noqa: BLE001
        return False
    return "response_format" in body or "json_schema" in body


def _do_chat_request(config: Dict[str, Any], system: str, user: str, max_tokens: int, temperature: float,
                     reasoning_effort: Optional[str] = None, timeout: Optional[int] = None,
                     response_format: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    The actual HTTP call -- shared by call_chat() and
    call_sql_agent_chat(), the one piece of this module that's
    genuinely identical regardless of which config resolved it. Works
    against any OpenAI-API-compatible /chat/completions endpoint, which
    covers OpenAI itself, OpenRouter, Fireworks, and a self-hosted
    vLLM/Ollama instance alike, since that request/response shape is the
    de facto standard these all implement.

    reasoning_effort ('none'|'low'|'medium'|'high'|
    'xhigh'|'max', model-defined) is sent as `reasoning_effort` in the body
    only when given -- omitted entirely otherwise, so a model/provider that
    doesn't recognize the field never sees it and older behavior for every
    existing caller is unchanged. Only the ad hoc (--api-key) path exposes
    this today; chat_provider_config carries no such setting yet.

    a reasoning-family model rejecting `max_tokens`
    `temperature` (see `_reasoning_safe_retry_body()`) is retried EXACTLY
    ONCE with the corrected shape -- never a loop, and only for this one,
    narrowly-identified error. Every other failure (auth, rate limit, a
    genuinely bad request) is raised on the first attempt, unchanged.

    that retry only has to happen the FIRST time a
    given (provider, model) needs it. `_REASONING_SAFE_MODELS` remembers,
    for the rest of this process, which models rejected the normal shape --
    every subsequent call to that same model starts directly in the
    corrected shape, so a long run (standardize_reference_glossary.py and
    friends routinely make dozens of calls to the same model) pays the
    wasted round trip and prints the warning ONCE per model, not once per
    call. A fresh process starts with an empty cache and re-discovers this
    the same way, which is correct -- the model's real requirements haven't
    changed, only this process's knowledge of them has been reset.

    a real read timeout, not an API error, hit for
    real -- `reasoning_effort='high'` over a large prompt (176 terms for
    one pack, an uncapped response after) can genuinely take longer
    than a short fixed timeout allows; this isn't a rare edge case, it's
    the normal shape of exactly the calls these tools make. `timeout`
    defaults to 60s when `reasoning_effort` is NOT given (unchanged for
    every other existing caller), but to `REASONING_TIMEOUT` (300s) when
    it IS -- a reasoning call is inherently more likely to run long, so
    the safe default scales with that signal automatically rather than
    requiring every caller to remember to raise it. An explicit `timeout`
    always wins over both defaults.

    Returns {"text", "tokens", "cost", "provider", "model"} -- cost is
    None (not 0.0, not a wrong guess) when the (provider, model) pair
    isn't in KNOWN_PRICING, matching this codebase's established
    None-vs-zero discipline (fetch_sample_context() did the
    same for None-vs-empty).
    """
    if timeout is None:
        timeout = REASONING_TIMEOUT if reasoning_effort else DEFAULT_TIMEOUT
    body = {
        "model": config["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    key = (config["provider"], config["model"])
    # STRICT STRUCTURED OUTPUTS -- the provider enforces the caller's JSON schema. Sent only when
    # a caller asks; a provider/model that rejects it is remembered and asked again WITHOUT it (the caller's own
    # parsing and validation still apply), so OpenAI-compatible providers without schemas keep working.
    if response_format and key not in _NO_SCHEMA_MODELS:
        body["response_format"] = response_format
    # an explicit reasoning effort is itself the signal -- start in the reasoning-safe
    # shape (with headroom) instead of paying one rejected round trip to discover it.
    if key in _REASONING_SAFE_MODELS or reasoning_effort:
        body = _reasoning_safe_body(body)
    try:
        try:
            data = _post_chat(config, body, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if "response_format" not in body or not _schema_rejected(exc):
                raise
            _NO_SCHEMA_MODELS.add(key)
            logger.warning("provider=%r model=%r does not take a response schema -- asking without it for the rest "
                           "of this run (the answer is still parsed and validated).", *key)
            body = {k: v for k, v in body.items() if k != "response_format"}
            data = _post_chat(config, body, timeout=timeout)
    except urllib.error.HTTPError as exc:
        retry_body = _reasoning_safe_retry_body(exc, body)
        if retry_body is None:
            raise
        if key not in _REASONING_SAFE_MODELS:
            _REASONING_SAFE_MODELS.add(key)
            logger.warning("provider=%r model=%r rejects max_tokens/temperature -- using max_completion_tokens "
                           "with no temperature/top_p for the rest of this run.", *key)
        body = retry_body
        data = _post_chat(config, body, timeout=timeout)
    length_retried = False
    if data["choices"][0].get("finish_reason") == "length" and "max_completion_tokens" in body:
        # cut off even with headroom -- try ONCE more with double the headroom
        # before reporting it. Never a loop.
        answer = max_tokens
        bigger = dict(body, max_completion_tokens=reasoning_budget(answer, body.get("reasoning_effort"), multiplier=2))
        logger.warning("provider=%r model=%r was cut off at %s tokens -- retrying once with %s.",
                       config["provider"], config["model"], body["max_completion_tokens"], bigger["max_completion_tokens"])
        data = _post_chat(config, bigger, timeout=timeout)
        body = bigger
        length_retried = True
    usage = data["usage"]
    pricing = KNOWN_PRICING.get((config["provider"], config["model"]))
    cost = None
    if config.get("provider") == "ollama":
        cost = 0.0                     # a model on this machine -- no charge per call
    elif pricing:
        price_in, price_out = pricing
        cost = (usage["prompt_tokens"] / 1_000_000) * price_in + (usage["completion_tokens"] / 1_000_000) * price_out
    else:
        # worth saying once per (provider, model) per process, not once per call -- a
        # multi-batch run (standardize_reference_glossary.py and friends) would otherwise print this identically
        # dozens of times for what is, functionally, one piece of information.
        key = (config["provider"], config["model"])
        if key not in _PRICING_WARNED:
            _PRICING_WARNED.add(key)
            logger.warning("No known pricing for provider=%r model=%r -- cost not tracked for this call "
                           "(further calls to this model this run will be silently untracked too).", *key)
    finish_reason = data["choices"][0].get("finish_reason")
    message = data["choices"][0]["message"]
    # under a schema the model may REFUSE instead of answering (content empty, `refusal` set)
    text = (message.get("content") or "").strip()
    refusal = message.get("refusal")
    if finish_reason == "length":
        # a reasoning model can spend its ENTIRE max_completion_tokens budget on
        # invisible reasoning tokens before writing anything visible -- confirmed happening for real
        # (4 of 5 packs in one run, thousands of tokens billed, zero characters of visible answer). A
        # caller that just sees an empty string has no way to tell "genuinely nothing to say" apart from
        # "ran out of budget mid-thought" -- this is the one place that knows the difference, so it says
        # so here, loudly, rather than letting an empty result look like a considered zero downstream.
        reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        logger.warning("provider=%r model=%r hit its token limit (finish_reason='length') before finishing -- "
                       "%s%s. For a reasoning model, raise BYOD_REASONING_HEADROOM_* or lower its reasoning effort "
                       "if this keeps happening.", config["provider"], config["model"],
                       "0 characters of visible output" if not text else f"{len(text)} char(s) of output, likely truncated mid-answer",
                       f", {reasoning_tokens} reasoning token(s) alone" if reasoning_tokens else "")
    return {
        "text": text,
        "tokens": usage.get("total_tokens", (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)), "cost": cost,
        "provider": config["provider"], "model": config["model"],
        "finish_reason": finish_reason,
        "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        "truncated": finish_reason == "length",
        "length_retried": length_retried,
        "max_completion_tokens": body.get("max_completion_tokens"),
        "schema_enforced": "response_format" in body,
        "refusal": refusal,
    }


def call_chat(tenant_id: str, system: str, user: str, max_tokens: int = 300, temperature: float = 0.2,
               log_context: Optional[Dict[str, Any]] = None,
               response_format: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Implementation-config chat call (platform-paid) -- see
    get_active_chat_config()'s docstring for the fallback behavior.

    `log_context`, when given, writes a real,
    queryable row to `ai_prompt_log` -- the actual prompt sent (not a
    paraphrase) plus a structured `context_manifest` describing which
    real governed-evidence pieces were included (sample values, glossary
    terms, business rules, confirmed metrics, tags, min/max). Optional
    and backward-compatible -- every existing caller that doesn't pass
    it behaves exactly as before, no logging at all. Shape:
    `{"purpose": str, "table_id": str|None, "column_name": str|None,
    "context_manifest": dict}`. A logging failure NEVER blocks the real
    result -- same fail-safe posture `layer3_retrieval.retrieve()`'s own
    audit logging already established."""
    config = get_active_chat_config(tenant_id)
    extra = {"response_format": response_format} if response_format else {}  # only when asked
    result = _do_chat_request(config, system, user, max_tokens, temperature,
                              reasoning_effort=config.get("reasoning_effort"), **extra)
    if log_context is not None:
        _log_prompt(tenant_id, system, user, result, log_context)
    return result


_NO_LOG_TENANT_NOTED: list = []  # the "not logged" notice, once per process


def call_chat_with_credentials(api_key: str, model: str, system: str, user: str, max_tokens: int = 300,
                               temperature: float = 0.2, provider: str = "openai",
                               endpoint: str = DEFAULT_ENDPOINT, log_context: Optional[Dict[str, Any]] = None,
                               log_tenant_id: Optional[str] = None, reasoning_effort: Optional[str] = None,
                               timeout: Optional[int] = None,
                               response_format: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """an LLM call with NO real tenant involved
    for platform-content tools (standardize_reference_glossary.py,
    suggest_reference_metrics.py, suggest_reference_analyses.py) that run
    before or outside any tenant's existence, where forcing an operator to
    first fabricate a tenant row and run setup_chat_provider.py just to pick
    a model would be pure friction for a one-off admin task.

    Deliberately NOT wired into any tenant-scoped path (call_chat(),
    call_sql_agent_chat()) or into implementation_runner.STEPS -- every
    tenant-facing call keeps resolving its config from chat_provider_config
    as before; this is an entirely separate entry point, used only where a
    caller explicitly chooses it.

    `ai_prompt_log.tenant_id` has a real NOT NULL foreign
    key to `tenant_metadata`, so a call with no tenant at all cannot log
    there directly. When `log_context` is given, the row is logged under
    `log_tenant_id` purely as the FK anchor (no default
    tenant any more -- when none is given the row is not written, and a
    one-line notice says so) -- it does not imply the call was billed to or scoped by
    that tenant. If that tenant doesn't exist in a given environment, the
    write fails and is swallowed by `_log_prompt()`'s own existing
    try/except (it already never lets a logging failure block the real
    result) -- the LLM call itself still succeeds either way. Every one of
    the three CLI tools also writes its own complete audit trail --
    before/after content, method, tokens, cost -- to
    `reference_standardization_log` regardless of whether this secondary
    log succeeds.
    """
    result = _do_chat_request({"provider": provider, "model": model, "endpoint": endpoint, "api_key": api_key},
                              system, user, max_tokens, temperature, reasoning_effort=reasoning_effort, timeout=timeout,
                              **({"response_format": response_format} if response_format else {}))
    if log_context is not None:
        if log_tenant_id:
            _log_prompt(log_tenant_id, system, user, result, log_context)
        elif not _NO_LOG_TENANT_NOTED:
            # no built-in tenant to anchor the log row to -- say so once and carry on
            # (the platform tools keep their own full audit in reference_standardization_log).
            _NO_LOG_TENANT_NOTED.append(True)
            print("Note: this call is not written to ai_prompt_log (no --log-tenant-id given); "
                  "pass --log-tenant-id <an existing tenant> to keep a copy there.", file=sys.stderr)
    return result


def _tenant_has_key(tenant_id: str) -> bool:
    """does this workspace have a chat key of its own (a stored, decryptable one)?"""
    try:
        return bool(ai_keys.for_sending(get_active_chat_config(tenant_id).get("api_key")))
    except Exception:  # noqa: BLE001 -- no config, or not readable: no key of its own
        return False


def resolve_caller(credential_tenant: Optional[str] = None, api_key: Optional[str] = None,
                   model: Optional[str] = None, provider: str = "openai",
                   endpoint: str = DEFAULT_ENDPOINT, log_tenant_id: Optional[str] = None,
                   reasoning_effort: Optional[str] = None, timeout: Optional[int] = None):
    """one place that decides which of the two
    calling conventions above a CLI tool should use, so each tool's own
    argument parsing doesn't have to re-implement the precedence rule.
    `--api-key` (with `--model`, required alongside it) wins when given --
    explicit beats implicit; falls back to `--credential-tenant`'s existing
    tenant-config path; raises ValueError with a clear reason if neither is
    usable. Returns a bound `call(system, user, max_tokens=300,
    temperature=0.2, log_context=None) -> result` so a caller never
    branches on which path it got.

    if `api_key` is not given, falls back to the
    `OPENAI_API_KEY` environment variable -- so a person can `$env:
    OPENAI_API_KEY = "sk-..."` (or `export` on a shell) once and never pass
    the key as a literal CLI argument, which PowerShell's PSReadLine and
    most shells' history files would otherwise persist to disk in
    plaintext. `--model` is still required alongside it either way -- the
    env var only ever supplies the key, never a default model, since
    guessing a model silently would be worse than asking.

    `timeout`, if given, overrides `_do_chat_request()`'s
    own reasoning-aware default (60s normally, 300s when `reasoning_effort`
    is set) -- passed through unchanged, `None` here means "let that
    default apply," not "wait forever."
    """
    # (default): an explicit key wins; then the WORKSPACE's stored key; only then
    # OPENAI_API_KEY from the environment (.env is loaded into every process -- a placeholder there used to win
    # silently over the key a person had stored for the workspace).
    if not api_key and credential_tenant and _tenant_has_key(credential_tenant):
        api_key = None
    elif not api_key:
        api_key = os.environ.get("OPENAI_API_KEY")
    if api_key:
        if not model:
            raise ValueError("--model is required alongside --api-key (or OPENAI_API_KEY)")

        def _call(system: str, user: str, max_tokens: int = 300, temperature: float = 0.2,
                  log_context: Optional[Dict[str, Any]] = None,
                  response_format: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            return call_chat_with_credentials(api_key, model, system, user, max_tokens, temperature,
                                              provider, endpoint, log_context=log_context,
                                              log_tenant_id=log_tenant_id, reasoning_effort=reasoning_effort,
                                              timeout=timeout,
                                              **({"response_format": response_format} if response_format else {}))
        return _call
    if credential_tenant:
        def _call(system: str, user: str, max_tokens: int = 300, temperature: float = 0.2,
                  log_context: Optional[Dict[str, Any]] = None,
                  response_format: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            return call_chat(credential_tenant, system, user, max_tokens, temperature, log_context,
                             **({"response_format": response_format} if response_format else {}))
        return _call
    raise ValueError("either --api-key (with --model), OPENAI_API_KEY (with --model), or --credential-tenant "
                     "is required unless --no-llm")


def _log_prompt(tenant_id: str, system: str, user: str, result: Dict[str, Any], log_context: Dict[str, Any]) -> None:
    """the actual write, isolated in its own function
    specifically so it can be wrapped in a blanket try/except -- a
    logging bug must never take down a real, already-completed LLM call
    whose result the caller is about to use."""
    try:
        database.execute(
            """
            INSERT INTO ai_prompt_log
                (log_id, tenant_id, purpose, table_id, column_name, provider, model,
                 system_prompt, user_prompt, context_manifest, response_text, tokens, cost_usd, created_at)
            VALUES
                (:log_id, :tid, :purpose, :table_id, :column_name, :provider, :model,
                 :system_prompt, :user_prompt, CAST(:context_manifest AS jsonb), :response_text, :tokens, :cost_usd, now())
            """,
            {
                "log_id": f"promptlog_{uuid.uuid4().hex[:12]}", "tid": tenant_id,
                "purpose": log_context.get("purpose", "unknown"),
                "table_id": log_context.get("table_id"), "column_name": log_context.get("column_name"),
                "provider": result.get("provider"), "model": result.get("model"),
                "system_prompt": system, "user_prompt": user,
                "context_manifest": json.dumps(log_context.get("context_manifest") or {}),
                "response_text": result.get("text"), "tokens": result.get("tokens"), "cost_usd": result.get("cost"),
            },
        )
    except Exception:  # noqa: BLE001 -- logging must never break the real call
        logger.exception("ai_prompt_log write failed for purpose=%r tenant=%r -- the LLM call itself already succeeded", log_context.get("purpose"), tenant_id)


def call_sql_agent_chat(tenant_id: str, system: str, user: str, max_tokens: int = 800, temperature: float = 0.1) -> Dict[str, Any]:
    """
    SQL Agent chat call (customer-paid). Same request
    machinery as call_chat(), genuinely different config resolution
    (get_active_sql_agent_config() -- no fallback, see its docstring).
    Defaults differ deliberately from call_chat()'s: max_tokens=800
    (SQL statements run longer than a one-sentence description or a
    short suggestion JSON array), temperature=0.1 (lower than call_chat's
    0.2 default -- SQL generation should be as deterministic as
    reasonably possible, not creative).
    """
    return _do_chat_request(get_active_sql_agent_config(tenant_id), system, user, max_tokens, temperature)
