"""
setup_chat_provider.py. Run ONCE per provider per
tenant. Encrypts the API key via credential_security.py (same mechanism
as embedding_provider_config/connection_metadata.password) and stores
it in chat_provider_config. Mirrors setup_embedding_provider.py's
structure exactly.

Example: configuring gpt-oss-20b via OpenRouter --

    docker compose exec -e OPENROUTER_API_KEY=$env:OPENROUTER_API_KEY app python setup_chat_provider.py \\
        --provider openrouter --model openai/gpt-oss-20b \\
        --endpoint https://openrouter.ai/api/v1/chat/completions --api-key-env OPENROUTER_API_KEY

Example: a self-hosted vLLM/Ollama instance serving gpt-oss-20b directly
(no API key needed for a local, unauthenticated endpoint) --

    docker compose exec app python setup_chat_provider.py \\
        --provider self_hosted --model gpt-oss-20b \\
        --endpoint http://your-host:8000/v1/chat/completions --api-key none

Requires: schema.sql's chat_provider_config table already applied
(docker compose exec app python apply_schema.py) -- run that first if
this errors with "relation does not exist".

Once configured and active_flag=TRUE, chat_llm.call_chat() will use
this instead of the default OpenAI/gpt-4o-mini fallback for this
tenant. Existing scripts (layer3_retrieval.py, suggest_metrics.py, etc.)
do NOT pick this up automatically yet -- they have their own
independent _call_chat() copies, not yet refactored to use chat_llm.py
(a deliberate, separate follow-up, not an oversight -- see chat_llm.py's
own module docstring).
"""
import argparse
import os

import ai_keys
import credential_security
import database


def upsert_chat_provider_config(tenant_id: str, provider: str, model: str, endpoint: str, api_key: str,
                                reasoning_effort: str = None) -> None:
    encrypted = credential_security.encrypt_credential(api_key) if api_key and api_key != "none" else None
    existing = database.fetch_one(
        "SELECT config_id FROM chat_provider_config WHERE tenant_id = :tid AND provider = :p AND model = :m",
        {"tid": tenant_id, "p": provider, "m": model},
    )
    if existing:
        database.execute(
            "UPDATE chat_provider_config SET endpoint = :ep, credential = :cred, reasoning_effort = :re, "
            "active_flag = TRUE, updated_at = now() WHERE config_id = :id",
            {"ep": endpoint, "cred": encrypted, "re": reasoning_effort, "id": existing["config_id"]},
        )
        print(f"Updated existing config_id={existing['config_id']} ({provider}/{model}) for tenant '{tenant_id}'.")
    else:
        import uuid
        config_id = f"chatcfg_{uuid.uuid4().hex[:12]}"
        database.execute(
            "INSERT INTO chat_provider_config (config_id, tenant_id, provider, model, endpoint, credential, active_flag, "
            "reasoning_effort) VALUES (:id, :tid, :p, :m, :ep, :cred, TRUE, :re)",
            {"id": config_id, "tid": tenant_id, "p": provider, "m": model, "ep": endpoint, "cred": encrypted,
             "re": reasoning_effort},
        )
        print(f"Created config_id={config_id} ({provider}/{model}) for tenant '{tenant_id}'.")

    print(f"Endpoint: {endpoint}")
    print(f"Reasoning effort: {reasoning_effort or '(not set -- treated as a non-reasoning model unless it rejects max_tokens)'}")
    if encrypted:
        print("Credential encrypted at rest (enc:: prefix) -- never stored or printed in plaintext.")
    else:
        print("No credential stored (--api-key none) -- appropriate only for an unauthenticated local endpoint.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="One-time: configure a chat provider (e.g. gpt-oss-20b via OpenRouter or self-hosted).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--provider", required=True, help="DECISIONS.md #552: 'openai' or 'deepseek' by name (their address is "
                        "built in), or any label with --endpoint, e.g. 'openrouter', 'self_hosted'.")
    parser.add_argument("--model", default=None, help="e.g. 'gpt-4o-mini', 'openai/gpt-oss-20b' (OpenRouter's slug format)." + " Left out: the key check lists the models the key may use.")
    parser.add_argument("--endpoint", default=None, help="Full chat-completions URL; built in for 'openai' and 'deepseek' (#552).")
    parser.add_argument("--api-key", default=None, help="The API key itself, or 'none' for an unauthenticated local endpoint. "
                        "Safer: --api-key-stdin (a key on the command line stays in the shell's history).")
    parser.add_argument("--api-key-env", default=None, help="Read the API key from this environment variable instead of --api-key.")
    parser.add_argument("--api-key-stdin", action="store_true", help="DECISIONS.md #536: read the key from standard input "
                        "(e.g. Get-Content key.txt | docker compose exec -T app python ...)")
    parser.add_argument("--no-check", action="store_true", help="DECISIONS.md #536: store without the one free test call")
    parser.add_argument("--reasoning-effort", default=None, choices=["none", "low", "medium", "high", "xhigh", "max"],
                        help="DECISIONS.md #241: set for a reasoning model (e.g. gpt-6-luna). 'low' suits the bulk "
                             "implementation work; every call then gets thinking headroom on top of its answer length.")
    args = parser.parse_args(argv)

    raw, where = ai_keys.read(args.api_key, args.api_key_env, args.api_key_stdin)
    if not ai_keys.for_sending(raw):
        print(f"Not stored: no key from {where}. Pass --api-key-stdin, --api-key-env, or --api-key none for an "
              "unauthenticated local endpoint.")
        return 1
    try:   # cleaned, refused when it cannot be a key, tested; the provider's own model list
        api_key, args.endpoint, args.model, said = ai_keys.prepare_hosted(raw, args.provider, args.endpoint, args.model,
                                                                          no_check=args.no_check)
    except ValueError as exc:
        print(f"Not stored: {exc}")
        return 1
    upsert_chat_provider_config(args.tenant_id, args.provider, args.model, args.endpoint, api_key,
                                reasoning_effort=args.reasoning_effort)
    print(said)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
