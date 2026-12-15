"""
setup_sql_agent_provider.py. Run ONCE per provider
per tenant. Encrypts the API key via credential_security.py and stores
it in sql_agent_provider_config -- the CUSTOMER-paid credential for
Phase 15's actual NL2SQL generation, genuinely separate from
setup_chat_provider.py's platform-paid Implementation config (own
billing split). Mirrors setup_chat_provider.py's structure exactly;
only the target table differs.

Example: a tenant configuring their own OpenAI key for SQL generation --

    docker compose exec -e CUSTOMER_OPENAI_KEY=$env:CUSTOMER_OPENAI_KEY app python setup_sql_agent_provider.py \\
        --tenant-id <tenant> --provider openai --model gpt-4o \\
        --endpoint https://api.openai.com/v1/chat/completions --api-key-env CUSTOMER_OPENAI_KEY

Requires: schema.sql's sql_agent_provider_config table already applied
(docker compose exec app python apply_schema.py).

Once configured and active_flag=TRUE, chat_llm.call_sql_agent_chat()
will use this. There is deliberately NO fallback to the Implementation
config (chat_provider_config/embedding_provider_config) if this isn't
set up -- see chat_llm.get_active_sql_agent_config()'s own docstring
for why: silently defaulting a customer-funded operation to
platform-paid infrastructure would undo entire billing
separation, not just be a convenience.
"""
import argparse
import os
import uuid

import ai_keys
import credential_security
import database


def upsert_sql_agent_provider_config(tenant_id: str, provider: str, model: str, endpoint: str, api_key: str) -> None:
    encrypted = credential_security.encrypt_credential(api_key) if api_key and api_key != "none" else None
    existing = database.fetch_one(
        "SELECT config_id FROM sql_agent_provider_config WHERE tenant_id = :tid AND provider = :p AND model = :m",
        {"tid": tenant_id, "p": provider, "m": model},
    )
    if existing:
        database.execute(
            "UPDATE sql_agent_provider_config SET endpoint = :ep, credential = :cred, active_flag = TRUE, updated_at = now() "
            "WHERE config_id = :id",
            {"ep": endpoint, "cred": encrypted, "id": existing["config_id"]},
        )
        print(f"Updated existing config_id={existing['config_id']} ({provider}/{model}) for tenant '{tenant_id}'.")
    else:
        config_id = f"sqlagentcfg_{uuid.uuid4().hex[:12]}"
        database.execute(
            "INSERT INTO sql_agent_provider_config (config_id, tenant_id, provider, model, endpoint, credential, active_flag) "
            "VALUES (:id, :tid, :p, :m, :ep, :cred, TRUE)",
            {"id": config_id, "tid": tenant_id, "p": provider, "m": model, "ep": endpoint, "cred": encrypted},
        )
        print(f"Created config_id={config_id} ({provider}/{model}) for tenant '{tenant_id}'.")

    print(f"Endpoint: {endpoint}")
    print("This is a CUSTOMER-paid credential (DECISIONS.md #98/#123) -- billed to this tenant, not the platform.")
    if encrypted:
        print("Credential encrypted at rest (enc:: prefix) -- never stored or printed in plaintext.")
    else:
        print("No credential stored (--api-key none) -- appropriate only for an unauthenticated local endpoint.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="One-time: configure the customer-paid SQL Agent chat provider (DECISIONS.md #98/#123).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--provider", required=True, help="DECISIONS.md #552: 'openai' or 'deepseek' by name (their address is "
                        "built in), or any label with --endpoint, e.g. 'openrouter', 'self_hosted'.")
    parser.add_argument("--model", default=None, help="e.g. 'gpt-4o', 'gpt-4o-mini', 'openai/gpt-oss-20b'." + " Left out: the key check lists the models the key may use.")
    parser.add_argument("--endpoint", default=None, help="Full chat-completions URL; built in for 'openai' and 'deepseek' (#552).")
    parser.add_argument("--api-key", default=None, help="The API key itself, or 'none' for an unauthenticated local endpoint. "
                        "Safer: --api-key-stdin (a key on the command line stays in the shell's history).")
    parser.add_argument("--api-key-env", default=None, help="Read the API key from this environment variable instead of --api-key.")
    parser.add_argument("--api-key-stdin", action="store_true", help="DECISIONS.md #536: read the key from standard input "
                        "(e.g. Get-Content key.txt | docker compose exec -T app python ...)")
    parser.add_argument("--no-check", action="store_true", help="DECISIONS.md #536: store without the one free test call")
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
    upsert_sql_agent_provider_config(args.tenant_id, args.provider, args.model, args.endpoint, api_key)
    print(said)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
