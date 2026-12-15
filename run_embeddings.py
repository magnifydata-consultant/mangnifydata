"""
run_embeddings.py -- Governed Context Layer 2
extended). Embeds every governed_context_table/_column row, AND
every active metric_metadata row, that needs it (new,
or source_hash/provider/model/dimensions changed since last embedded)
and SKIPS everything already correctly embedded -- credit-conscious by
design, safe to re-run repeatedly without re-spending on unchanged rows.

Run ONCE after setup_embedding_provider.py has stored an encrypted key:

    docker compose exec app python run_embeddings.py

No API key needs to be passed here -- it's read from
embedding_provider_config (encrypted at rest) and decrypted in-process.

OpenAI only for now (the provider actually configured this session).
Gemini support follows the same shape but is not implemented here
-- would need its own request/response handling (see
embedding_mechanism_demo.py, for the verified Gemini REST shape).

Gated by tenant_metadata.llm_mode via
governance.llm_call_allowed(tenant_id, requires_samples=False) --
embeddings are built from searchable_text (names/descriptions), never
raw sample row values, so this is always a requires_samples=False call.

Batches multiple texts per OpenAI call (its /v1/embeddings endpoint
accepts a list input) -- far fewer round trips than one call per row,
same total token cost either way.

Uses only the Python standard library (urllib) -- no new dependency,
matching precedent. Writes the vector as a pgvector text
literal ('[0.01,-0.02,...]'::vector) via a plain SQL cast -- no pgvector
Python package needed either.
"""
import ai_keys
import argparse
import json
import sys
import urllib.error
import urllib.request

import embedding_budget

import credential_security
import database
import governance

BATCH_SIZE = 100  # texts per OpenAI call -- comfortably under any rate/size limit for this model
PRICE_PER_1M = {"text-embedding-3-small": 0.02, "text-embedding-3-large": 0.13}  # verified pricing


def get_active_provider_config(tenant_id: str) -> dict:
    row = database.fetch_one(
        "SELECT * FROM embedding_provider_config WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY created_at LIMIT 1",
        {"tid": tenant_id},
    )
    if not row:
        print(f"No active embedding_provider_config for tenant '{tenant_id}'. Run setup_embedding_provider.py first.")
        sys.exit(1)
    if row["provider"] not in ("openai", "ollama"):   # ollama -- a local model
        print(f"Only 'openai' is implemented in this script; found provider='{row['provider']}'. See module docstring.")
        sys.exit(1)
    return row


def fetch_pending(tenant_id: str, connection_id: str, provider: str, model: str, dimensions: int, table: str, key_cols: str):
    """
    table is 'governed_context_table', 'governed_context_column',
    'metric_metadata', or
    'intelligence_fact'. Rows needing (re-)embedding: never embedded, OR
    source_hash changed since last embedded, OR provider/model/dimensions
    changed -- the exact re-embed trigger locked, unchanged for
    every new case added since.
    """
    if table == "governed_context_column":
        join = "JOIN table_metadata t ON t.table_id = gc.table_id"
        where_conn = "t.connection_id = :cid"
        extra = ""
    elif table == "metric_metadata":
        # No gc.table_id here -- a metric's own connection scoping is via
        # base_table_id -> table_metadata, not a direct table_id column.
        # active_flag filtered here too (governed_context_table/_column
        # have no equivalent flag of their own to check) so a deactivated
        # metric never burns embedding credits.
        join = ""
        where_conn = "gc.base_table_id IN (SELECT table_id FROM table_metadata WHERE connection_id = :cid)"
        extra = "AND gc.active_flag = TRUE"
    elif table == "intelligence_fact":
        # the embedding pass explicitly left
        # undone -- the schema already had every embedding_* column
        # ready (someone anticipated this when built the
        # table), just never wired into this function. connection_id
        # lives on intelligence_fact_source (a fact can, in principle,
        # have multiple sources -- Job 3b's future multi-source
        # Analytical Facts -- so this uses IN, not a JOIN, to avoid
        # ever fetching the same fact_id twice and double-embedding it).
        # is_reviewed = TRUE excludes any future Analytical Fact still
        # awaiting human curation (Profile/Metric-Value facts are
        # is_reviewed=TRUE by default, deterministic, no review needed).
        join = ""
        where_conn = "gc.fact_id IN (SELECT fact_id FROM intelligence_fact_source WHERE connection_id = :cid)"
        # metric_value facts are never embedded -- the
        # METRIC row is already embedded and matched (metric_bypass), and
        # Layer 5 reads the value directly. Embedding it too would pay twice
        # for the same meaning and make a metric compete with its own value.
        extra = "AND gc.active_flag = TRUE AND gc.is_reviewed = TRUE AND gc.fact_type <> 'metric_value'"
    else:  # governed_context_table
        join = ""
        where_conn = "gc.table_id IN (SELECT table_id FROM table_metadata WHERE connection_id = :cid)"
        extra = ""
    # for facts, "needs re-embedding" is keyed on the
    # TEXT actually embedded (md5 of searchable_text), not on source_hash.
    # A fact's source_hash covers its VALUES (group numbers, distinct
    # values) -- every value refresh used to trigger a re-embed of
    # unchanged meaning. Keyed on the embedded text, a value refresh costs
    # nothing and a descriptor change re-embeds exactly once. The
    # alias keeps write_embeddings() storing the same hash it compared.
    hash_expr = "md5(gc.searchable_text)" if table == "intelligence_fact" else "gc.source_hash"
    return database.fetch_all(
        f"""
        SELECT gc.{key_cols}, gc.searchable_text, {hash_expr} AS source_hash
        FROM {table} gc
        {join}
        WHERE gc.tenant_id = :tid AND {where_conn} {extra}
          AND (
            gc.embedding_vector IS NULL
            OR gc.embedding_source_hash IS DISTINCT FROM {hash_expr}
            OR gc.embedding_provider IS DISTINCT FROM :prov
            OR gc.embedding_model IS DISTINCT FROM :model
            OR gc.embedding_dimensions IS DISTINCT FROM :dim
          )
        """,
        {"tid": tenant_id, "cid": connection_id, "prov": provider, "model": model, "dim": dimensions},
    )


class EmbeddingBadRequest(Exception):
    """Raised with OpenAI's OWN error message (never available before this
    fix -- see). Distinguished from other failures so
    callers can choose to isolate-and-skip rather than abort the whole run."""


def _call_openai_embeddings(texts: list, api_key: str, model: str, dimensions: int) -> dict:
    body = {"input": texts, "model": model, "dimensions": dimensions}
    req = urllib.request.Request(
        "https://api.openai.com/v1/embeddings",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {ai_keys.for_sending(api_key)}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # the previous version let this propagate as a
        # bare "HTTP Error 400: Bad Request" with no indication of WHICH
        # input or WHY -- OpenAI's response body contains the actual
        # reason (e.g. "'$.input' is invalid because ...") and was never
        # read. Surface it; a 400 here is almost always a specific,
        # actionable text-content problem, not a transient failure.
        raw = e.read().decode("utf-8", errors="replace")
        try:
            reason = json.loads(raw).get("error", {}).get("message", raw)
        except (json.JSONDecodeError, AttributeError):
            reason = raw
        if e.code == 400:
            raise EmbeddingBadRequest(reason) from None
        raise


def pad(vector: list, dimensions: int) -> list:
    """a local model's shorter vector, padded with zeros to the index size -- zeros change neither a
    vector's length nor the angle between two padded vectors, so every similarity is exactly what the model gave."""
    if len(vector) > dimensions:
        raise ValueError(f"the model gives {len(vector)} numbers per vector; the search index holds {dimensions}")
    return list(vector) + [0.0] * (dimensions - len(vector))


def ollama_embed(texts: list, model: str, dimensions: int) -> tuple:
    import os
    url = (os.environ.get("BYOD_OLLAMA_URL") or "http://ollama:11434").rstrip("/") + "/api/embed"
    req = urllib.request.Request(url, data=json.dumps({"model": model, "input": texts}).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [pad(v, dimensions) for v in data["embeddings"]], int(data.get("prompt_eval_count") or 0)


def embed_batch(texts: list, api_key: str, model: str, dimensions: int, provider: str = "openai") -> tuple:
    if provider == "ollama":
        return ollama_embed(texts, model, dimensions)
    data = _call_openai_embeddings(texts, api_key, model, dimensions)
    vectors = [item["embedding"] for item in sorted(data["data"], key=lambda d: d["index"])]
    return vectors, data["usage"]["total_tokens"]


def write_embeddings(table: str, id_col: str, rows: list, vectors: list, provider: str, model: str, dimensions: int) -> None:
    for row, vector in zip(rows, vectors):
        vec_literal = "[" + ",".join(str(v) for v in vector) + "]"
        database.execute(
            f"""
            UPDATE {table}
            SET embedding_vector = CAST(:vec AS vector), embedding_provider = :prov, embedding_model = :model,
                embedding_dimensions = :dim, embedding_updated_at = now(), embedding_source_hash = :src_hash
            WHERE {id_col} = :id
            """,
            {
                "vec": vec_literal, "prov": provider, "model": model, "dim": dimensions,
                "src_hash": row["source_hash"], "id": row[id_col],
            },
        )


def run_for_table(label: str, table: str, id_col: str, tenant_id: str, connection_id: str,
                   provider: str, model: str, dimensions: int, api_key: str, dry_run: bool) -> tuple:
    if table == "governed_context_table":
        key_cols = f"{id_col}, gc.table_id"
    elif table == "governed_context_column":
        key_cols = f"{id_col}, gc.table_id, gc.column_name"
    else:  # metric_metadata -- metric_id alone is enough, no gc.table_id to carry
        key_cols = id_col
    rows = fetch_pending(tenant_id, connection_id, provider, model, dimensions, table, key_cols)
    print(f"\n{label}: {len(rows)} row(s) need (re-)embedding.")
    if not rows:
        return 0, 0.0

    if dry_run:
        print("  --dry-run: not calling the API.")
        return len(rows), 0.0

    total_tokens = 0
    n_embedded = 0
    skipped: list = []
    # token-aware batching for EVERY object kind (not
    # just facts). OpenAI's 8,192-token limit is PER INPUT -- an oversized
    # text fails at any batch size -- so it is TRUNCATED here with a named
    # warning instead of being skipped isolation below (which
    # previously meant that object silently never became retrievable).
    # Batches are also packed against the 300k tokens-per-REQUEST cap.
    # per-row isolation stays as the second line of defence for any
    # other 400 (e.g. an unexpected content rejection).
    plan = embedding_budget.plan_batches(
        [(idx, r["searchable_text"]) for idx, r in enumerate(rows)],
        max_inputs=BATCH_SIZE,
        label=lambda idx: f"{id_col}={rows[idx].get(id_col)!r}",
    )
    print(f"  plan: {plan.summary()}")
    for idx in plan.skipped_empty:
        skipped.append({"id": rows[idx].get(id_col), "reason": "empty searchable_text"})
    done = 0
    for batch in plan.batches:
        chunk = [rows[idx] for idx, _ in batch]
        texts = [text for _, text in batch]
        try:
            vectors, tokens = embed_batch(texts, api_key, model, dimensions, provider=provider)
            write_embeddings(table, id_col, chunk, vectors, provider, model, dimensions)
            total_tokens += tokens
            n_embedded += len(chunk)
            done += len(chunk)
            print(f"  embedded {done}/{len(rows)} (batch tokens: {tokens})")
        except EmbeddingBadRequest as e:
            # one bad text used to abort the entire
            # run (this connection AND every connection queued after it
            # in a sweep) with no indication which row or why. Isolate:
            # retry the chunk one row at a time so every OTHER row still
            # embeds; a row that fails alone is logged with its real id
            # and OpenAI's own reason, and skipped -- NOT retried forever,
            # matching "execution failure keeps going, doesn't
            # block siblings" posture. Re-run later to retry a skipped row
            # (e.g. after fixing its underlying text) -- source_hash-based
            # pending detection picks it straight back up.
            print(f"  batch of {len(chunk)} rejected ({e}); retrying one row at a time to isolate the bad one(s)...")
            for row, text in zip(chunk, texts):
                try:
                    vectors, tokens = embed_batch([text], api_key, model, dimensions, provider=provider)
                    write_embeddings(table, id_col, [row], vectors, provider, model, dimensions)
                    total_tokens += tokens
                    n_embedded += 1
                except EmbeddingBadRequest as e2:
                    key = row.get(id_col)
                    text_preview = (text or "")[:120]
                    print(f"    SKIPPED {id_col}={key!r}: {e2}\n      text preview: {text_preview!r}")
                    skipped.append({"id": key, "reason": str(e2)})
            done += len(chunk)

    if plan.truncated:
        print(f"  {len(plan.truncated)} row(s) TRUNCATED to fit the per-input token limit "
              f"(largest ~{max(n for _, n in plan.truncated)} tokens) -- see warnings above.")
    if skipped:
        print(f"  {len(skipped)} row(s) skipped this run -- will remain pending and retried on the next run.")

    return n_embedded, total_tokens


def log_run_to_audit(tenant_id: str, connection_id: str, provider: str, model: str,
                      n_tables: int, n_cols: int, n_metrics: int, n_facts: int, total_tokens: int, cost: float) -> None:
    """Reuses the existing governance_audit_log table (#-- see schema.sql's
    'Provenance' section) rather than adding a new one -- this is exactly
    the kind of governance-relevant event it already exists to record.
    table_id/column_name stay NULL: this event is connection/tenant-wide,
    not scoped to one asset. n_metrics added
    n_facts."""
    database.execute(
        "INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:tid, 'embedding_run', 'system:run_embeddings', :details)",
        {
            "tid": tenant_id,
            "details": (
                f"connection_id={connection_id} provider={provider} model={model} "
                f"tables_embedded={n_tables} columns_embedded={n_cols} metrics_embedded={n_metrics} "
                f"facts_embedded={n_facts} total_tokens={total_tokens} cost_usd={cost:.6f}"
            ),
        },
    )


def embed_connection(tenant_id: str, connection_id: str, provider: str, model: str, dimensions: int,
                      api_key: str, dry_run: bool) -> tuple:
    """extracted from main() so it can run once
    (explicit --connection-id) or in a sweep loop (none given).
    n_facts/intelligence_fact added -- the real
    prerequisite left undone for Layer 3's fact_bypass to have
    anything to match against. Returns (n_tables, n_cols, n_metrics,
    n_facts, total_tokens)."""
    n_tables, tok_tables = run_for_table(
        "governed_context_table", "governed_context_table", "context_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    n_cols, tok_cols = run_for_table(
        "governed_context_column", "governed_context_column", "context_column_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    n_metrics, tok_metrics = run_for_table(
        "governed_context_metric (metric_metadata)", "metric_metadata", "metric_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    n_facts, tok_facts = run_for_table(
        "intelligence_fact", "intelligence_fact", "fact_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    return n_tables, n_cols, n_metrics, n_facts, tok_tables + tok_cols + tok_metrics + tok_facts


def main():
    parser = argparse.ArgumentParser(description="Embed all pending governed_context_table/_column rows for a connection.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to run for every active SOURCE connection under this tenant (DECISIONS.md #161).")
    parser.add_argument("--dry-run", action="store_true", help="Show how many rows would be embedded; call nothing.")
    args = parser.parse_args()

    if not governance.llm_call_allowed(args.tenant_id, requires_samples=False):
        print(f"Tenant '{args.tenant_id}' has llm_mode=DISABLED (or unset). See DECISIONS.md #85/#87.")
        sys.exit(1)

    config = get_active_provider_config(args.tenant_id)
    provider, model, dimensions = config["provider"], config["model"], config["dimensions"]
    api_key = credential_security.decrypt_credential(config["credential"])
    print(f"Provider config: {provider}/{model}, dimensions={dimensions} (tenant={args.tenant_id})")

    if args.connection_id:
        # goes through governance.require_active_
        # connection() -- the shared choke point that replaces the
        # inline check originally added here.
        try:
            governance.require_active_connection(args.connection_id, args.tenant_id)
        except governance.ConnectionUnavailableError as exc:
            print(f"connection_id '{exc.connection_id}' {exc.reason} -- reactivate it first (Connections page, or the CLI).")
            sys.exit(1)

        n_tables, n_cols, n_metrics, n_facts, total_tokens = embed_connection(
            args.tenant_id, args.connection_id, provider, model, dimensions, api_key, args.dry_run,
        )
        cost = (total_tokens / 1_000_000) * PRICE_PER_1M.get(model, 0)
        print("\n" + "=" * 60)
        print(f"Tables embedded: {n_tables}   Columns embedded: {n_cols}   Metrics embedded: {n_metrics}   Facts embedded: {n_facts}")
        if args.dry_run:
            print("DRY RUN -- nothing was called or written.")
        else:
            print(f"Total tokens: {total_tokens}   Total real cost: ${cost:.6f}")
            if total_tokens > 0:
                log_run_to_audit(args.tenant_id, args.connection_id, provider, model, n_tables, n_cols, n_metrics, n_facts, total_tokens, cost)
                print("Logged to governance_audit_log (action='embedding_run').")
        return

    # no --connection-id given -- sweep every active
    # SOURCE connection for this tenant.
    connections = governance.list_active_source_connections(args.tenant_id)
    if not connections:
        print(f"Tenant '{args.tenant_id}' has no active SOURCE connections.")
        return
    print(f"No --connection-id given -- running for all {len(connections)} active SOURCE connection(s): "
          f"{', '.join(c['connection_name'] for c in connections)}")

    grand_tables = grand_cols = grand_metrics = grand_facts = grand_tokens = 0
    for c in connections:
        print(f"\n{'#' * 60}\n# Connection: {c['connection_name']} ({c['connection_id']})\n{'#' * 60}")
        n_tables, n_cols, n_metrics, n_facts, total_tokens = embed_connection(
            args.tenant_id, c["connection_id"], provider, model, dimensions, api_key, args.dry_run,
        )
        grand_tables += n_tables; grand_cols += n_cols; grand_metrics += n_metrics; grand_facts += n_facts; grand_tokens += total_tokens
        cost = (total_tokens / 1_000_000) * PRICE_PER_1M.get(model, 0)
        if total_tokens > 0 and not args.dry_run:
            log_run_to_audit(args.tenant_id, c["connection_id"], provider, model, n_tables, n_cols, n_metrics, n_facts, total_tokens, cost)

    grand_cost = (grand_tokens / 1_000_000) * PRICE_PER_1M.get(model, 0)
    print("\n" + "=" * 60)
    print(f"Swept {len(connections)} connection(s). Tables: {grand_tables}   Columns: {grand_cols}   Metrics: {grand_metrics}   Facts: {grand_facts}")
    print("DRY RUN -- nothing was called or written." if args.dry_run else f"Total tokens: {grand_tokens}   Total real cost: ${grand_cost:.6f}")


if __name__ == "__main__":
    main()
