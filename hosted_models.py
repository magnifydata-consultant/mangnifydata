"""
hosted_models.py. The consultant's and Ask's HOSTED model, chosen on the AI Configuration page
(until only the setup commands could: setup_chat_provider.py / setup_sql_agent_provider.py -- the page had a form
for search alone, and Ask had no fallback at all, so a workspace set up only from the page could not answer).

The same rules as the commands: the key cleaned, refused when it cannot be a key, tested with ONE free call
(the provider's model list -- nothing of the workspace is sent); the model must be one the key may use (left empty, the
refusal lists them); OpenAI and DeepSeek by name, any other OpenAI-style service by its address. And as a local model
administrators only; choosing one switches the job's other configurations in the workspace OFF; one governance
line. Keys are never shown -- only their last four characters.

  consultant -> chat_provider_config  (the consultant and every chat_llm.call_chat job; reasoning effort kept)
  answers    -> sql_agent_provider_config (Ask MagnifyData's query writer)

A key left empty keeps the job's current key when the provider stays the same, else (OpenAI) borrows the workspace's
OpenAI SEARCH key -- one key for everything is the common case; anything else must be entered.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

import ai_keys
import credential_security
import database

ROLES = {"consultant": "chat_provider_config", "answers": "sql_agent_provider_config"}
ROLE_WORDS = {"consultant": "The consultant (understanding, descriptions, facts)",
              "answers": "Ask MagnifyData (writing the queries)"}
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


def current(tenant_id: str) -> Dict[str, Optional[Dict[str, Any]]]:
    """For the page: each job's active hosted or local configuration (never the key -- its last four characters)."""
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    for role, table in ROLES.items():
        effort = ", reasoning_effort" if role == "consultant" else ""
        row = database.fetch_one(
            f"SELECT provider, model, endpoint, credential{effort}, updated_at FROM {table} "
            "WHERE tenant_id = :t AND active_flag = TRUE ORDER BY updated_at DESC, created_at DESC LIMIT 1",
            {"t": tenant_id})
        if not row:
            out[role] = None
            continue
        key = None
        try:
            key = credential_security.decrypt_credential(row["credential"]) if row["credential"] else None
        except Exception:  # noqa: BLE001 -- an unreadable key is shown as such, never fails the page
            key = None
        out[role] = {"provider": row["provider"], "model": row["model"], "endpoint": row["endpoint"],
                     "reasoning_effort": row.get("reasoning_effort"), "updated_at": row["updated_at"],
                     "key": ai_keys.tail(key) if ai_keys.for_sending(key) else "no key"}
    return out


def _is_admin(tenant_id: str, actor: str) -> bool:
    user = database.fetch_one("SELECT role, active_flag FROM app_user WHERE user_id = :a OR lower(email) = lower(:a)",
                              {"a": actor or ""})
    return bool(user and user["active_flag"] and user["role"] == "admin")


def _key_to_reuse(tenant_id: str, role: str, provider: str) -> Optional[str]:
    row = database.fetch_one(
        f"SELECT provider, credential FROM {ROLES[role]} WHERE tenant_id = :t AND active_flag = TRUE "
        "ORDER BY updated_at DESC, created_at DESC LIMIT 1", {"t": tenant_id})
    if row and row["provider"] == provider and row["credential"]:
        return credential_security.decrypt_credential(row["credential"])
    if provider == "openai":
        emb = database.fetch_one("SELECT credential FROM embedding_provider_config WHERE tenant_id = :t AND "
                                 "provider = 'openai' AND active_flag = TRUE ORDER BY created_at LIMIT 1", {"t": tenant_id})
        if emb and emb["credential"]:
            return credential_security.decrypt_credential(emb["credential"])
    return None


def choose(tenant_id: str, role: str, provider: str, model: str, api_key: str, actor: str,
           endpoint: str = "", reasoning_effort: str = "") -> Dict[str, Any]:
    """Store and switch on a hosted model for one job. ValueError / PermissionError in plain words; nothing changes
    unless the key passed its test and the key may use the model."""
    if role not in ROLES:
        raise ValueError("Choose the job: the consultant or Ask MagnifyData.")
    if not _is_admin(tenant_id, actor):
        raise PermissionError("Only an administrator can choose the models.")
    provider = (provider or "").strip().lower()
    endpoint = (endpoint or "").strip()
    model = (model or "").strip()
    if provider not in ai_keys.HOSTED:
        if not endpoint:
            raise ValueError("For another service, give its chat-completions address (it must speak the OpenAI style).")
        provider = provider if provider and provider != "other" else "other"
    effort = (reasoning_effort or "").strip().lower() or None
    if role != "consultant":
        effort = None                            # Ask's configuration has no reasoning setting
    elif effort and effort not in EFFORTS:
        raise ValueError(f"Reasoning effort must be one of: {', '.join(EFFORTS)}.")
    raw = api_key if ai_keys.for_sending(api_key) else _key_to_reuse(tenant_id, role, provider)
    if not ai_keys.for_sending(raw):
        raise ValueError("Enter the API key (there is no key of this provider in this workspace to reuse).")
    try:
        key, endpoint, model, said = ai_keys.prepare_hosted(raw, provider, endpoint or None, model or None)
    except ValueError as exc:   # the commands' wording -> the page's
        raise ValueError(str(exc).replace("with --model", "in the Model box").replace("--endpoint", "the address"))
    table = ROLES[role]
    database.execute(f"UPDATE {table} SET active_flag = FALSE, updated_at = now() WHERE tenant_id = :t", {"t": tenant_id})
    if role == "consultant":
        import setup_chat_provider
        setup_chat_provider.upsert_chat_provider_config(tenant_id, provider, model, endpoint, key, reasoning_effort=effort)
    else:
        import setup_sql_agent_provider
        setup_sql_agent_provider.upsert_sql_agent_provider_config(tenant_id, provider, model, endpoint, key)
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                     "'hosted_model_chosen', :u, :d)",
                     {"t": tenant_id, "u": actor,
                      "d": json.dumps({"role": role, "provider": provider, "model": model, "endpoint": endpoint,
                                       "reasoning_effort": effort, "key": ai_keys.tail(key)})})
    return {"ok": True, "message": f"{provider}/{model} now does '{ROLE_WORDS[role]}' for this workspace. {said}"}
