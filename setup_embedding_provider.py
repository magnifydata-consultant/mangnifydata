"""
setup_embedding_provider.py -- run ONCE per provider per tenant. Encrypts
the API key via credential_security.py (same mechanism as
connection_metadata.password) and stores it in
embedding_provider_config. After this, run_embeddings.py never
needs the key passed again -- it reads and decrypts this row.

    docker compose exec -e OPENAI_API_KEY=$env:OPENAI_API_KEY app python setup_embedding_provider.py

Requires: schema.sql's embedding_provider_config table + pgvector
extension already applied (docker compose exec app python apply_schema.py)
-- run that first if this errors with "relation does not exist" or
"extension vector is not available" (the latter means pgvector needs to
be installed on the Postgres server itself, a separate step from this
script or apply_schema.py).
"""
import argparse
import os
import uuid

import ai_keys
import credential_security
import database

DEFAULT_MODEL = {"openai": "text-embedding-3-small", "gemini": "gemini-embedding-001"}


def upsert_provider_config(tenant_id: str, provider: str, model: str, dimensions: int, api_key: str) -> None:
    encrypted = None if (api_key or "").lower() == "none" else credential_security.encrypt_credential(api_key)
    existing = database.fetch_one(
        "SELECT config_id FROM embedding_provider_config WHERE tenant_id = :tid AND provider = :p AND model = :m",
        {"tid": tenant_id, "p": provider, "m": model},
    )
    if existing:
        database.execute(
            "UPDATE embedding_provider_config SET credential = :cred, dimensions = :dim, active_flag = TRUE, updated_at = now() "
            "WHERE config_id = :id",
            {"cred": encrypted, "dim": dimensions, "id": existing["config_id"]},
        )
        print(f"Updated existing config_id={existing['config_id']} ({provider}/{model}) for tenant '{tenant_id}'.")
    else:
        config_id = f"embcfg_{uuid.uuid4().hex[:12]}"
        database.execute(
            "INSERT INTO embedding_provider_config (config_id, tenant_id, provider, model, dimensions, credential, active_flag) "
            "VALUES (:id, :tid, :p, :m, :dim, :cred, TRUE)",
            {"id": config_id, "tid": tenant_id, "p": provider, "m": model, "dim": dimensions, "cred": encrypted},
        )
        print(f"Created config_id={config_id} ({provider}/{model}) for tenant '{tenant_id}'.")

    print("Credential encrypted at rest (enc:: prefix) -- never stored or printed in plaintext.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="One-time: encrypt and store an embedding provider API key.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--provider", choices=["openai", "gemini"], default="openai")
    parser.add_argument("--model", default=None, help=f"Defaults per provider: {DEFAULT_MODEL}")
    parser.add_argument("--dimensions", type=int, default=1536)
    parser.add_argument("--api-key", default=None, help="Falls back to OPENAI_API_KEY/GEMINI_API_KEY env var. Safer: "
                        "--api-key-stdin.")
    parser.add_argument("--api-key-stdin", action="store_true", help="DECISIONS.md #536: read the key from standard input")
    parser.add_argument("--no-check", action="store_true", help="DECISIONS.md #536: store without the one free test call")
    parser.add_argument("--endpoint", default="https://api.openai.com/v1/embeddings",
                        help="openai: the embeddings address (its model list is used to test the key)")
    args = parser.parse_args(argv)

    model = args.model or DEFAULT_MODEL[args.provider]
    env_var = "OPENAI_API_KEY" if args.provider == "openai" else "GEMINI_API_KEY"
    raw, where = ai_keys.read(args.api_key or (None if args.api_key_stdin else os.environ.get(env_var)), None,
                              args.api_key_stdin)
    if not ai_keys.for_sending(raw):
        print(f"Not stored: no key. Pass --api-key-stdin or set {env_var}.")
        return 1
    try:   # (/ .2)
        api_key, said = ai_keys.prepare(raw, args.endpoint, no_check=args.no_check,
                                        checker=ai_keys.check_gemini if args.provider == "gemini" else None)
    except ValueError as exc:
        print(f"Not stored: {exc}")
        return 1
    if api_key == "none":
        print("Not stored: an embedding provider needs a key.")
        return 1
    upsert_provider_config(args.tenant_id, args.provider, model, args.dimensions, api_key)
    print(said)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
