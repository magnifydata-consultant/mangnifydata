"""
governed_context.py
====================

Phase 12 /. Layers 1 (Compilation) and
6 (Refresh) ONLY -- Layer 2 (embeddings) is deliberately NOT built here;
no vector columns exist yet, no embedding provider is called. This
module produces `searchable_text`/`compiled_summary` and a real
`trust_score`, keyword-searchable today, ready for an embedding column
to be added later without any of this module's logic changing.

Why this module exists at all: business/technical/quality/access context
for a table is scattered across ~6 separate tables today
(semantic_table_metadata, semantic_column_metadata, glossary_term_mapping,
table_relationship_metadata, dq_rule/dq_rule_execution/dq_result,
data_layer) with no single retrievable "here's everything worth knowing
about table X" object. compile_table_context() fuses them into exactly
that, once, so a future retrieval step (Layer 3) never has to re-join
all six tables per query.

ai_eligible is a HARD, correctly-scoped gate, not a generic flag:
- Table-level: semantic_table_metadata.ai_enabled (the existing blanket
  on/off switch).
- Column-level: governance.is_ai_usable(table_id, column_name, "nl2sql")
  specifically -- the SAME per-purpose, secure-by-default gate
  governance.py already built and documents as "the actual gate a future
  sql_agent.py/rag.py MUST check." Defaults FALSE for every column until
  a human explicitly approves it -- meaning immediately after this
  module first runs, MOST columns will show ai_eligible=FALSE. That is
  correct, expected behavior (secure by default), not a bug to work
  around here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database
import business_rules
import governance
import metadata
import semantic

logger = logging.getLogger("byod.governed_context")


# ---------------------------------------------------------------------------
# trust_score_config
# ---------------------------------------------------------------------------
def get_trust_score_config(tenant_id: str) -> Dict[str, Any]:
    """Reads the tenant's trust_score_config row, creating it with the
    schema's own defaults (0.4/0.3/0.2/0.1) if it doesn't exist yet --
    same bootstrap pattern as auth.get_auth_config()."""
    row = database.fetch_one("SELECT * FROM trust_score_config WHERE tenant_id = :tid", {"tid": tenant_id})
    if row is None:
        database.execute(
            "INSERT INTO trust_score_config (tenant_id) VALUES (:tid) ON CONFLICT (tenant_id) DO NOTHING",
            {"tid": tenant_id},
        )
        row = database.fetch_one("SELECT * FROM trust_score_config WHERE tenant_id = :tid", {"tid": tenant_id})
    return row


def update_trust_score_config(tenant_id: str, **fields) -> None:
    allowed = {"dq_weight", "layer_weight", "reviewed_weight", "freshness_weight"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    get_trust_score_config(tenant_id)  # ensure the row exists first
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["tid"] = tenant_id
    database.execute(f"UPDATE trust_score_config SET {set_clause} WHERE tenant_id = :tid", updates)


# ---------------------------------------------------------------------------
# Trust score computation
# ---------------------------------------------------------------------------
def _dq_pass_rate(table_id: str) -> Optional[float]:
    """
    Average of the LATEST successful execution's pass_percentage across
    every active dq_rule for this table -- None (not 0) if the table has
    no active rules with any successful execution yet, so the caller can
    tell "genuinely never assessed" apart from "assessed and failing."
    """
    rows = database.fetch_all(
        """
        SELECT res.pass_percentage
        FROM dq_rule dr
        JOIN LATERAL (
            SELECT dre.execution_id FROM dq_rule_execution dre
            WHERE dre.rule_id = dr.rule_id AND dre.status = 'success'
            ORDER BY dre.completed_at DESC NULLS LAST LIMIT 1
        ) latest_exec ON TRUE
        JOIN dq_result res ON res.execution_id = latest_exec.execution_id
        WHERE dr.table_id = :tid AND dr.active_flag = TRUE AND dr.status = 'active'
        """,
        {"tid": table_id},
    )
    # pass_percentage is Postgres NUMERIC -> psycopg2
    # SQLAlchemy returns decimal.Decimal, not float. Python's decimal
    # module deliberately refuses mixed Decimal/float arithmetic (the
    # /100.0 below), unlike int, which silently upcasts -- found via real
    # Postgres testing (every single table's context compile failed
    # identically once real dq_result rows existed to read). Cast to
    # float here, matching the float(config[...]) casts already done a
    # few lines below in compute_trust_score() for the same underlying
    # reason.
    values = [float(r["pass_percentage"]) for r in rows if r["pass_percentage"] is not None]
    if not values:
        return None
    return (sum(values) / len(values)) / 100.0  # stored 0-100, normalize to 0-1


def _layer_weight(table_row: Dict[str, Any], tenant_id: str) -> float:
    """
    layers are tenant-defined free text (data_layers.html's
    own caption: "e.g. Bronze/Silver/Gold... no fixed set") -- there is no
    reliable "gold"/"silver"/"bronze" STRING to match against, so this
    deliberately deviates illustrative example weighting
    (which named those three) and instead normalizes the layer's
    `sequence` against the tenant's max sequence: a table with no layer
    assigned gets the lowest weight (0.1, matching "unassigned"
    tier); a table in the tenant's highest-sequence layer gets 1.0.
    """
    layer_id = table_row.get("layer_id")
    if not layer_id:
        return 0.1
    layer = metadata.get_data_layer(layer_id)
    if not layer or not layer.get("sequence"):
        return 0.1
    max_seq_row = None   # no layers in the open edition (get_data_layer -> None above)
    pass  # (full-version code removed in the open edition)
    max_seq = max_seq_row["m"] if max_seq_row and max_seq_row["m"] else layer["sequence"]
    return layer["sequence"] / max_seq if max_seq else 0.1


def _freshness_decay(table_row: Dict[str, Any]) -> float:
    """Linear decay over 30 days since last_landed_at, floored at 0 --
    a table that's never landed data gets 0 (no freshness signal at all),
    not a misleadingly neutral default."""
    last_landed_at = table_row.get("last_landed_at")
    if last_landed_at is None:
        return 0.0
    if isinstance(last_landed_at, str):
        last_landed_at = datetime.fromisoformat(last_landed_at)
    if last_landed_at.tzinfo is None:
        last_landed_at = last_landed_at.replace(tzinfo=timezone.utc)
    days_old = (datetime.now(timezone.utc) - last_landed_at).days
    return max(0.0, 1.0 - (days_old / 30.0))


def _format_tags(raw: Optional[str]) -> str:
    """
    real, pre-existing gap found while building the
    metrics LLM extension -- tags/ai_tags (both table- and column-level)
    were fetched into semantic_table/semantic_columns dicts but NEVER
    included in searchable_text anywhere, at either level. whole
    point was tag generation improving retrieval; until this fix, every
    tag ever generated (241 column tags + 33 table tags in the user's
    first real run) was completely inert for Layer 2/3 -- present in
    the database, absent from every embedding. Parses defensively, same
    posture as update_ai_layer._parse_tag_list()'s consumers -- tags/
    ai_tags are stored as a JSON array string.
    """
    if not raw:
        return "none"
    try:
        tags = json.loads(raw)
        if isinstance(tags, list) and tags:
            return ", ".join(str(t) for t in tags)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return "none"


def compute_trust_score(table_id: str, tenant_id: str) -> float:
    """
    trust_score = dq_pass_rate*dq_weight + layer_weight_value*layer_weight
                + is_reviewed*reviewed_weight + freshness_decay*freshness_weight
    Tenant-configurable weights (trust_score_config), sensible defaults.
    A table with no DQ results yet gets a neutral 0.5 for that term
    (not 0 -- "never assessed" shouldn't score identically to "assessed
    and completely failing"), everything else computed directly.
    """
    config = get_trust_score_config(tenant_id)
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
    semantic_table = semantic.get_semantic_table(table_id) or {}

    dq_pass_rate = _dq_pass_rate(table_id)
    dq_term = dq_pass_rate if dq_pass_rate is not None else 0.5
    layer_term = _layer_weight(table_row, tenant_id)
    reviewed_term = 1.0 if semantic_table.get("is_reviewed") else 0.0
    freshness_term = _freshness_decay(table_row)

    return (
        dq_term * float(config["dq_weight"])
        + layer_term * float(config["layer_weight"])
        + reviewed_term * float(config["reviewed_weight"])
        + freshness_term * float(config["freshness_weight"])
    )


# ---------------------------------------------------------------------------
# Compilation (Layer 1)
# ---------------------------------------------------------------------------
def _compute_source_hash(*parts: Any) -> str:
    """Cheap staleness check -- a hash of everything that feeds the
    compiled text/score, so a recompile can be skipped when nothing
    relevant has actually changed since last time."""
    blob = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Glossary meaning
# ---------------------------------------------------------------------------
# found that glossary MEANING never reached any table/column embedding:
# column searchable_text had no glossary content at all, and table text only
# listed the NAMES of table-level terms. Definitions, synonyms and every
# column-level mapping influenced retrieval only through Layer 3's literal
# substring matcher, so a paraphrase a synonym list didn't literally contain
# got no glossary help. These caps keep one table/column's text well inside
# the embedding input budget (embedding_budget.py truncates as a backstop).
GLOSSARY_DEFINITION_MAX_CHARS = 240
GLOSSARY_MAX_SYNONYMS = 8
GLOSSARY_MAX_TERMS_PER_COLUMN = 5
GLOSSARY_MAX_TABLE_TERMS = 10        # table-level terms, with definitions
GLOSSARY_MAX_COLUMN_TERMS_IN_TABLE = 15  # column-level terms, named in the table text


def _confirmed_glossary_for_table(tenant_id: str, table_id: str) -> Dict[Optional[str], List[Dict[str, Any]]]:
    """Every CONFIRMED glossary term mapped to this table, grouped by
    column_name (None = mapped to the table as a whole). One query per table,
    not one per column.

    Only reviewed AND active terms: an unconfirmed LLM suggestion must not
    steer retrieval (same rule as facts_layer._glossary_words). Uses
    glossary_term_mapping only -- business_glossary.related_table_id/
    related_column_name are legacy and unused by answering."""
    rows = database.fetch_all(
        """
        SELECT g.glossary_id, g.term, g.definition, g.synonyms, m.column_name
        FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        WHERE m.table_id = :table_id AND g.tenant_id = :tid
          AND g.active_flag = TRUE AND g.is_reviewed = TRUE
          AND m.status = 'confirmed'  -- DECISIONS.md #197: the LINK must be confirmed too
        ORDER BY g.term, m.column_name
        """,
        {"table_id": table_id, "tid": tenant_id},
    )
    grouped: Dict[Optional[str], List[Dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(r["column_name"], []).append(r)
    return grouped


def _synonym_list(raw: Optional[str]) -> List[str]:
    seen, out = set(), []
    for s in (raw or "").split(","):
        s = s.strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out[:GLOSSARY_MAX_SYNONYMS]


def _format_glossary_entry(term: Dict[str, Any], with_definition: bool = True) -> str:
    """'Employee Pay Rate — Hourly pay ... (also called: salary, pay, wage)'."""
    text = term["term"]
    definition = " ".join((term.get("definition") or "").split())
    if with_definition and definition:
        if len(definition) > GLOSSARY_DEFINITION_MAX_CHARS:
            definition = definition[:GLOSSARY_DEFINITION_MAX_CHARS - 1].rstrip() + "…"
        text += f" — {definition}"
    synonyms = _synonym_list(term.get("synonyms"))
    if synonyms:
        text += f" (also called: {', '.join(synonyms)})"
    return text


def _glossary_hash_input(terms: List[Dict[str, Any]]) -> List[Any]:
    """Stable, order-independent hash input: any change to a mapped term's
    name, definition or synonyms (or a term being confirmed/rejected/
    mapped/unmapped) changes source_hash, which is what triggers recompile
    AND re-embed (run_embeddings compares embedding_source_hash)."""
    return sorted((t.get("column_name") or "", t["term"], t.get("definition") or "", t.get("synonyms") or "")
                  for t in terms)


def rule_sentence(r: Dict[str, Any]) -> str:
    """the sentence a table's search text carries for one active business rule -- written
    here ONLY, so layer4_assembly can leave exactly these sentences out of the description the query writer reads
    (there a rule is a definition in its own block, not prose that reads like a standing filter). Same text as before
    nothing re-embeds."""
    return (f"Business rule '{r['rule_name']}' defines glossary term '{r['glossary_term']}': "
            f"{r.get('description') or ''} Condition: {business_rules.describe_conditions(r['conditions'])}.")


def compile_table_context(table_id: str) -> Dict[str, Any]:
    """
    THE entry point -- compiles (or skips, if source_hash is unchanged)
    one table's governed_context_table row plus one governed_context_column
    row per column. Returns {"compiled": bool, "context_id": str}.

    Called from asset_building.py's new run_context_compile phase toggle,
    AFTER profiling+DQ have run this sweep (their freshest output is what
    trust_score and searchable_text are built from) -- same sequencing
    principle as standard-DQ-suggestion step.
    """
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if table_row is None:
        raise ValueError(f"table_id '{table_id}' not found in table_metadata.")
    tenant_id = table_row["tenant_id"]

    semantic_table = semantic.get_semantic_table(table_id) or {}
    semantic_columns = {c["column_name"]: c for c in semantic.get_semantic_columns(table_id)}
    columns = database.fetch_all(
        "SELECT column_name, data_type FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position",
        {"id": table_id},
    )
    # full glossary MEANING (definition + synonyms), not
    # just table-level term names, and column-level terms too.
    glossary_by_column = _confirmed_glossary_for_table(tenant_id, table_id)
    table_level_terms = glossary_by_column.get(None, [])
    column_level_terms = [t for col, ts in glossary_by_column.items() if col is not None for t in ts]
    layer_row = metadata.get_data_layer(table_row["layer_id"]) if table_row.get("layer_id") else None

    # --- table-level ai_eligible: the blanket on/off switch only ---
    table_ai_eligible = bool(semantic_table.get("ai_enabled", True))

    # --- searchable_text / compiled_summary ---
    col_bits = []
    listed = []   # only columns the AI may use are NAMED in the table's text
    for col in columns:
        name = col["column_name"]
        if not governance.is_ai_usable(table_id, name, "nl2sql"):
            continue      # a column the model may not use is not described to it -- not even by name
        listed.append(name)
        sc = semantic_columns.get(name, {})
        desc = sc.get("business_description") or sc.get("ai_business_description") or ""
        col_tags = _format_tags(sc.get("tags") or sc.get("ai_tags"))
        bits = f"{sc.get('business_name') or name} ({name}): {desc} [tags: {col_tags}]".strip()
        col_bits.append(bits)

    table_tags = _format_tags(semantic_table.get("tags") or semantic_table.get("ai_tags"))

    # business rules were a completely disconnected
    # feature from this whole pipeline until now -- zero references
    # anywhere in governed_context.py/layer3_retrieval.py/
    # layer4_assembly.py, confirmed by grep before this change. Folding
    # a table's active rules into searchable_text is what lets Layer 3's
    # existing embedding-based retrieval surface them at all -- no new
    # Layer 3 mode needed, since a question that semantically matches a
    # rule's glossary term/description will now also match text that
    # includes the rule itself.
    active_rules = business_rules.list_rules_for_table(table_id)
    rule_bits = [rule_sentence(r) for r in active_rules]  # one writer, text unchanged
    rules_text = " ".join(rule_bits) if rule_bits else ""

    searchable_text = (
        f"Table {table_row['table_name']} — {semantic_table.get('business_name') or table_row['table_name']}. "
        f"Domain: {semantic_table.get('business_domain') or 'unspecified'}. "
        # real gap fixed -- this used to be business_description ONLY,
        # never falling back to ai_business_description at the table level (it already did
        # at the column level two lines up) -- an LLM-generated table description was
        # tracked in source_hash but its actual TEXT never reached searchable_text.
        f"{semantic_table.get('business_description') or semantic_table.get('ai_business_description') or ''} "
        f"Tags: {table_tags}. "
        f"Layer: {layer_row['layer_name'] if layer_row else 'unassigned'}. "
        + _table_glossary_text(table_level_terms, column_level_terms)
        + (f"{rules_text} " if rules_text else "")
        + f"Columns: " + "; ".join(col_bits)
    ).strip()
    compiled_summary = searchable_text  # identical content for now; diverges once a nicer human-facing
                                          # summary format is designed -- not needed for retrieval itself

    trust_score = compute_trust_score(table_id, tenant_id)

    source_hash = _compute_source_hash(
        "listed-columns-v546", sorted(listed),   # recompile every table once; and when approvals change
        semantic_table.get("business_name"), semantic_table.get("business_description"),
        semantic_table.get("ai_business_description"),  # source_hash previously
        # omitted this entirely -- searchable_text DOES fall back to it (line ~225 above via
        # col_bits, and here at table level), but staleness detection didn't track it changing,
        # so an ai_business_description update (rule-based regen, or a future LLM-based
        # generator) would silently fail to trigger a recompile. Real gap, found before it bit
        # anyone.
        semantic_table.get("tags"), semantic_table.get("ai_tags"),  # same class
        # of gap as, just for tags instead of description -- now searchable_text actually
        # USES tags (the fix above), so this recompile trigger is what makes that fix live.
        semantic_table.get("business_domain"), semantic_table.get("is_reviewed"),
        semantic_table.get("ai_enabled"), table_row.get("layer_id"),
        # was the list of table-level term NAMES. A table
        # with no confirmed terms still hashes to [] exactly as before, so
        # tables without glossary content don't recompile/re-embed; a table
        # with terms hashes their full meaning (names, definitions, synonyms,
        # table- and column-level).
        _glossary_hash_input(table_level_terms + column_level_terms) if (table_level_terms or column_level_terms) else [],
        [
            # business_name added -- searchable_text's
            # col_bits above uses it, but a rename never triggered a recompile.
            (c["column_name"], semantic_columns.get(c["column_name"], {}).get("business_name"),
             semantic_columns.get(c["column_name"], {}).get("business_description"),
             semantic_columns.get(c["column_name"], {}).get("ai_business_description"),
             semantic_columns.get(c["column_name"], {}).get("tags"),
             semantic_columns.get(c["column_name"], {}).get("ai_tags"))
            for c in columns
        ],
        round(trust_score, 4),
        # rule_id + conditions + rule_name tracked here
        # -- an added, edited, or deactivated rule must trigger a
        # recompile the same way any other searchable_text input does.
        # Sorted by rule_id for a stable hash regardless of query order.
        sorted([(r["rule_id"], r["rule_name"], r["description"], json.dumps(r["conditions"], sort_keys=True)) for r in active_rules]),
    )

    existing = database.fetch_one("SELECT context_id, source_hash FROM governed_context_table WHERE table_id = :id", {"id": table_id})
    if existing and existing["source_hash"] == source_hash:
        # REAL pre-existing bug, found while building Job
        # 3a -- this early return used to skip the per-column loop
        # below too. The table hash does not (and should not) track per-
        # column AI approval, so revoking one column's nl2sql approval
        # (governance.set_ai_approval) and recompiling left governed_
        # context_column.ai_eligible TRUE indefinitely -- Layer 3 column
        # scoring, Layer 4 and fact retrieval all kept treating a revoked
        # column as approved until something UNRELATED about the table
        # changed. Verified live: revoked orders.amount, recompiled,
        # ai_eligible stayed TRUE. Columns now always recompile; each
        # already carries its own source_hash (which includes ai_eligible),
        # so an unchanged column still triggers no re-embed.
        for col in columns:
            _compile_column_context(table_id, tenant_id, col["column_name"], semantic_columns.get(col["column_name"], {}),
                                    glossary_by_column.get(col["column_name"], []))
        logger.info("compile_table_context(%s): table source_hash unchanged, table row skipped; columns recompiled", table_id)
        return {"compiled": False, "context_id": existing["context_id"]}

    context_id = existing["context_id"] if existing else f"gctx_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO governed_context_table (context_id, tenant_id, table_id, searchable_text, compiled_summary, trust_score, ai_eligible, source_hash, last_compiled_at)
        VALUES (:context_id, :tenant_id, :table_id, :searchable_text, :compiled_summary, :trust_score, :ai_eligible, :source_hash, :now)
        ON CONFLICT (table_id) DO UPDATE SET
            searchable_text = EXCLUDED.searchable_text, compiled_summary = EXCLUDED.compiled_summary,
            trust_score = EXCLUDED.trust_score, ai_eligible = EXCLUDED.ai_eligible,
            source_hash = EXCLUDED.source_hash, last_compiled_at = EXCLUDED.last_compiled_at
        """,
        {
            "context_id": context_id, "tenant_id": tenant_id, "table_id": table_id,
            "searchable_text": searchable_text, "compiled_summary": compiled_summary,
            "trust_score": trust_score, "ai_eligible": table_ai_eligible,
            "source_hash": source_hash, "now": now,
        },
    )

    for col in columns:
        _compile_column_context(table_id, tenant_id, col["column_name"], semantic_columns.get(col["column_name"], {}),
                                glossary_by_column.get(col["column_name"], []))

    logger.info("compile_table_context(%s): compiled, trust_score=%.3f, ai_eligible=%s", table_id, trust_score, table_ai_eligible)
    return {"compiled": True, "context_id": context_id}


def _table_glossary_text(table_level_terms: List[Dict[str, Any]], column_level_terms: List[Dict[str, Any]]) -> str:
    """Table searchable_text's glossary section. Keeps the
    exact earlier wording "Glossary terms: none. " for a table with no
    confirmed terms, so those tables' text is unchanged."""
    if not table_level_terms and not column_level_terms:
        return "Glossary terms: none. "
    out = ""
    if table_level_terms:
        out += "Glossary: " + "; ".join(
            _format_glossary_entry(t) for t in table_level_terms[:GLOSSARY_MAX_TABLE_TERMS]) + ". "
    if column_level_terms:
        out += "Column glossary: " + "; ".join(
            f"{_format_glossary_entry(t, with_definition=False)} [{t['column_name']}]"
            for t in column_level_terms[:GLOSSARY_MAX_COLUMN_TERMS_IN_TABLE]) + ". "
    return out


def _compile_column_context(table_id: str, tenant_id: str, column_name: str, semantic_column: Dict[str, Any],
                            glossary_terms: Optional[List[Dict[str, Any]]] = None) -> None:
    """
    ai_eligible here is governance.is_ai_usable(table_id, column_name,
    "nl2sql") SPECIFICALLY -- not semantic_column_metadata.ai_enabled or
    any generic flag. Defaults FALSE (secure by default) until a human
    explicitly approves this exact column for nl2sql via governance.py.

    tenant_id is a REQUIRED parameter here (not derived
    inside this function) because governed_context_column.tenant_id is
    NOT NULL with no default -- this function used to omit it from the
    INSERT entirely, which failed every single call with a NOT-NULL
    violation, silently swallowed by asset_building.py's deliberately
    fail-safe _maybe_compile_context(). Found via real Postgres testing:
    governed_context_table had 31 real rows, governed_context_column had
    zero, for every table, every run.
    """
    desc = semantic_column.get("business_description") or semantic_column.get("ai_business_description") or ""
    # `tags` was fetched here before this fix but never actually used
    # dead code. Now folds in ai_tags too (human first, same fallback order as `desc` above).
    col_tags = _format_tags(semantic_column.get("tags") or semantic_column.get("ai_tags"))
    searchable_text = (
        f"{semantic_column.get('business_name') or column_name} ({column_name}): {desc} "
        f"[type: {semantic_column.get('semantic_type') or 'unknown'}, role: {semantic_column.get('data_role') or 'unknown'}, "
        f"tags: {col_tags}]"
    ).strip()
    # the confirmed glossary terms mapped to THIS column
    # definition + everyday synonyms -- so "salary" can match `rate` by
    # meaning, not only when the question literally contains a listed synonym.
    # Layer 4 renders this same text into the SQL prompt, so the definition
    # reaches SQL generation too. Nothing appended when there are none, so a
    # column without terms keeps its exact earlier text and hash.
    glossary_terms = (glossary_terms or [])[:GLOSSARY_MAX_TERMS_PER_COLUMN]
    if glossary_terms:
        searchable_text += " Glossary: " + "; ".join(_format_glossary_entry(t) for t in glossary_terms) + "."
    ai_eligible = governance.is_ai_usable(table_id, column_name, "nl2sql")

    # REAL bug, found on the user's own real run -- this
    # function never wrote source_hash at all (column exists in the schema,
    # just never populated), so it sat permanently NULL. run_embeddings.py's
    # staleness check is `embedding_source_hash IS DISTINCT FROM source_hash`
    # -- SQL treats NULL IS DISTINCT FROM NULL as FALSE, so a column could
    # NEVER be detected as needing re-embedding after its first embed, no
    # matter how much searchable_text actually changed. Concretely
    # column-tags fix never actually reached a real embedding, because this
    # bug silently ate the re-embed trigger. Computed the same way
    # compile_table_context() does, from the same inputs that feed
    # searchable_text above.
    source_hash = _compute_source_hash(
        semantic_column.get("business_name"), semantic_column.get("business_description"),
        semantic_column.get("ai_business_description"), semantic_column.get("semantic_type"),
        semantic_column.get("data_role"), semantic_column.get("tags"), semantic_column.get("ai_tags"),
        ai_eligible,
        # only appended when non-empty, so a column with
        # no confirmed glossary terms keeps its exact earlier hash (no
        # spurious re-embed of every column on deploy).
        *([_glossary_hash_input(glossary_terms)] if glossary_terms else []),
    )

    context_column_id = f"gctxcol_{uuid.uuid4().hex[:12]}"
    database.execute(
        """
        INSERT INTO governed_context_column (context_column_id, tenant_id, table_id, column_name, searchable_text, ai_eligible, source_hash, last_compiled_at)
        VALUES (:id, :tenant_id, :table_id, :column_name, :searchable_text, :ai_eligible, :source_hash, :now)
        ON CONFLICT (table_id, column_name) DO UPDATE SET
            searchable_text = EXCLUDED.searchable_text, ai_eligible = EXCLUDED.ai_eligible,
            source_hash = EXCLUDED.source_hash, last_compiled_at = EXCLUDED.last_compiled_at
        """,
        {
            "id": context_column_id, "tenant_id": tenant_id, "table_id": table_id, "column_name": column_name,
            "searchable_text": searchable_text, "ai_eligible": ai_eligible, "source_hash": source_hash,
            "now": datetime.now(timezone.utc),
        },
    )


def get_table_context(table_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one("SELECT * FROM governed_context_table WHERE table_id = :id", {"id": table_id})


# ---------------------------------------------------------------------------
# Metrics catch-up -- always said metric_metadata
# "already exists, gets ai_eligible/embedding_vector added, no new table."
# ai_eligible landed with; searchable_text/trust_score/source_hash and
# the embedding columns are added here, directly onto metric_metadata --
# no separate governed_context_metric table, since a metric is already one
# denormalized row (unlike table/column context, which had to be fused
# from ~6 scattered tables to begin with).
#
# One real difference from compile_table_context()/_compile_column_context():
# ai_eligible for a metric is NOT derived/computed here at all -- it's a
# plain human-set field directly on metric_metadata itself (set at
# creation, toggled from the Metrics page), always live, nothing to keep
# in sync with a separate cached copy. compile_metric_context() reads it
# only to fold it into source_hash (so a manual toggle still counts as a
# meaningful change worth noting in the hash, even though this function
# never writes ai_eligible itself).
# ---------------------------------------------------------------------------
def compile_metric_context(metric_id: str) -> Dict[str, Any]:
    """
    Compiles (or skips, if source_hash is unchanged) one metric's
    searchable_text/trust_score, writing them directly onto its
    metric_metadata row. Returns {"compiled": bool, "metric_id": str}.

    trust_score is NOT computed independently here -- it's borrowed
    directly from the metric's base table's already-computed
    governed_context_table.trust_score (own
    reasoning: duplicating the DQ/layer/review/freshness formula for a
    metric that has no data of its own to assess would be hollow -- a
    metric is only as trustworthy as the table it's computed from). A
    metric with no base_table_id, or whose base table hasn't been
    compiled yet, gets the same neutral 0.5 fallback compute_trust_score()
    uses for "never assessed."
    """
    metric = database.fetch_one("SELECT * FROM metric_metadata WHERE metric_id = :id", {"id": metric_id})
    if metric is None:
        raise ValueError(f"metric_id '{metric_id}' not found in metric_metadata.")

    base_table_name = None
    base_trust_score = 0.5
    if metric.get("base_table_id"):
        base_table = database.fetch_one(
            "SELECT table_name FROM table_metadata WHERE table_id = :id", {"id": metric["base_table_id"]}
        )
        base_table_name = base_table["table_name"] if base_table else None
        base_context = get_table_context(metric["base_table_id"])
        if base_context and base_context.get("trust_score") is not None:
            base_trust_score = float(base_context["trust_score"])

    # description falls back to ai_business_description
    # when the human field is empty -- same COALESCE order as tables/columns,
    # built correctly from the start this time (fix to the two
    # places that got this wrong originally). Tags folded in via the same
    # _format_tags() helper added.
    metric_description = metric.get("business_description") or metric.get("ai_business_description") or ""
    metric_tags = _format_tags(metric.get("ai_tags"))  # no separate human 'tags' field for metrics -- synonyms fills that role, already included below
    searchable_text = (
        f"Metric {metric['metric_name']}. "
        f"Domain: {metric.get('business_domain') or 'unspecified'}. "
        f"{metric_description} "
        f"Definition: {metric.get('business_definition') or metric.get('sql_expression') or 'not specified'}. "
        f"Aggregation: {metric.get('aggregation_method') or 'unspecified'}"
        f"{(' (' + metric['unit_of_measure'] + ')') if metric.get('unit_of_measure') else ''}. "
        f"Base table: {base_table_name or 'none'}. "
        f"Tags: {metric_tags}. "
        f"Synonyms: {metric.get('synonyms') or 'none'}."
    ).strip()

    source_hash = _compute_source_hash(
        metric["metric_name"], metric.get("business_description"), metric.get("ai_business_description"),
        metric.get("ai_tags"), metric.get("business_definition"),
        metric.get("sql_expression"), metric.get("base_table_id"), metric.get("aggregation_method"),
        metric.get("unit_of_measure"), metric.get("business_domain"), metric.get("synonyms"),
        metric.get("ai_eligible"), round(base_trust_score, 4),
    )

    if metric.get("source_hash") == source_hash:
        logger.info("compile_metric_context(%s): source_hash unchanged, skipping recompile", metric_id)
        return {"compiled": False, "metric_id": metric_id}

    database.execute(
        """
        UPDATE metric_metadata
        SET searchable_text = :searchable_text, trust_score = :trust_score,
            source_hash = :source_hash, last_compiled_at = :now
        WHERE metric_id = :metric_id
        """,
        {
            "searchable_text": searchable_text, "trust_score": base_trust_score,
            "source_hash": source_hash, "now": datetime.now(timezone.utc), "metric_id": metric_id,
        },
    )
    logger.info("compile_metric_context(%s): compiled, trust_score=%.3f", metric_id, base_trust_score)
    return {"compiled": True, "metric_id": metric_id}


def compile_metrics_for_table(table_id: str) -> List[Dict[str, Any]]:
    """
    Compiles every ACTIVE metric whose base_table_id is this table --
    the hook asset_building.py's _maybe_compile_context() calls right
    after compile_table_context() succeeds for that table, so a metric
    recompiles on the same sweep cadence as its base table (and picks up
    the base table's freshly-recomputed trust_score, not a stale one).
    Fail-safe per metric, matching the caller's own per-table fail-safe
    posture -- one bad metric shouldn't block the others.
    """
    metric_ids = database.fetch_all(
        "SELECT metric_id FROM metric_metadata WHERE base_table_id = :tid AND active_flag = TRUE",
        {"tid": table_id},
    )
    results = []
    for row in metric_ids:
        try:
            results.append(compile_metric_context(row["metric_id"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("compile_metrics_for_table: failed for metric_id=%s", row["metric_id"], exc_info=True)
    return results


def get_metric_context(metric_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one("SELECT * FROM metric_metadata WHERE metric_id = :id", {"id": metric_id})
