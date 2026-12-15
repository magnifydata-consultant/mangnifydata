"""
facts_layer.py. The Facts Layer: sits AFTER
Discovery Layer and Inference & Suggestion Layer, BEFORE Query Layer
(Layer 3/4/5) -- a genuine third category, not an extension of either
(full reasoning). This module builds Job 1 only this round:
Profile Facts extraction. Metric-Value Facts and Analytical Facts are
real, named, NOT built this round (scoped this round to schema
Profile Facts specifically).

Profile Facts: reshapes what profiling.py ALREADY computed
(profiling_results: min/max, distinct_values where gate allowed
capture, table-level row_count) into directly-answerable facts. Zero
new computation -- same relationship governed_context_table already
has to semantic_table_metadata: a compiled, purpose-built view of data
that already exists elsewhere.

Governance: a fact is only extracted if its SOURCE is already
ai_eligible -- governed_context_table.ai_eligible for the table-level
row_count fact, governed_context_column.ai_eligible for column-level
min/max/distinct_values facts. No new governance mechanism; inherited
directly, own design.

Deliberately does NOT embed anything this round -- extraction
(Layer-1-equivalent) and embedding (Layer-2-equivalent) stay separate
steps, same split this whole pipeline has used from the start
(governed_context.py's compile vs. run_embeddings.py's embed). A fact's
searchable_text is built and stored, ready for a future embedding pass
-- Layer 3's fact_bypass extension is real, scoped work, not done here.

Job 3a (Analytical Facts) added below Job 1
bounded single-table combinatorics: every AI-eligible,
low-cardinality column is a grouping key; every AI-eligible numeric
column in the SAME table (excluding keys) is a measure; one GROUP BY per
grouping key computes count/sum/avg/min/max for every measure at once,
plus a plain row count per group. Candidates are created UNREVIEWED
(is_reviewed=FALSE) -- the "is this combination worth keeping" review
named; only approved ones are embedded (run_embeddings.py already
filters is_reviewed=TRUE) and retrievable (layer3_retrieval.py). See
extract_analytical_facts() and the review functions after it.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import audit
import database
import governance
import metadata

logger = logging.getLogger(__name__)

MIN_MAX_ATTRIBUTE_IDS = ("min_value", "max_value")
DISTINCT_VALUES_ATTRIBUTE_ID = "distinct_values"
ROW_COUNT_ATTRIBUTE_ID = "row_count"


# =============================================================================
# Answer-time staleness ceiling (freshness design)
# =============================================================================
# computed_at = when a fact's value was last VERIFIED against the data (the
# profiling run for Profile Facts; the query run for metric values and
# analytical facts -- refreshed even when a re-run finds the value unchanged).
# A fact older than its type's limit is not served. Defaults reflect how fast
# each kind of value moves: metric values are business numbers that change
# daily; group-by distributions shift slowly; row counts/ranges slowest.
DEFAULT_MAX_AGE_HOURS: Dict[str, Optional[int]] = {"metric_value": 24, "analytical": 168, "profile": 720}
MAX_AGE_LIMIT_HOURS = 8784  # one (leap) year -- anything longer is "no limit" in all but name
FACT_TYPE_LABELS = {"metric_value": "Metric values", "analytical": "Analytical facts", "profile": "Profile facts"}


def get_fact_max_ages(tenant_id: str) -> Dict[str, Dict[str, Any]]:
    """Effective limit per fact type for this tenant, with where it came from:
    {"metric_value": {"hours": 24, "source": "default"|"tenant", "default": 24}, ...}.
    hours=None means no limit."""
    rows = {r["fact_type"]: r for r in database.fetch_all(
        "SELECT fact_type, max_age_hours FROM fact_freshness_config WHERE tenant_id = :t", {"t": tenant_id})}
    out = {}
    for ft, default in DEFAULT_MAX_AGE_HOURS.items():
        if ft in rows:
            out[ft] = {"hours": rows[ft]["max_age_hours"], "source": "tenant", "default": default}
        else:
            out[ft] = {"hours": default, "source": "default", "default": default}
    return out


def set_fact_max_age(tenant_id: str, fact_type: str, hours: Optional[int], actor: Optional[str] = None) -> None:
    """Tenant override for one fact type. hours=None = explicitly no limit.
    Validated here (not just in the UI) -- same "enforce at write time"
    posture as cardinality threshold setters."""
    if fact_type not in DEFAULT_MAX_AGE_HOURS:
        raise ValueError(f"fact_type must be one of {sorted(DEFAULT_MAX_AGE_HOURS)}, got {fact_type!r}")
    if hours is not None:
        try:
            hours = int(hours)
        except (TypeError, ValueError):
            raise ValueError(f"max age must be a whole number of hours, got {hours!r}")
        if not 1 <= hours <= MAX_AGE_LIMIT_HOURS:
            raise ValueError(f"max age must be between 1 and {MAX_AGE_LIMIT_HOURS} hours (or no limit), got {hours}")
    database.execute(
        "INSERT INTO fact_freshness_config (tenant_id, fact_type, max_age_hours, updated_by, updated_at) "
        "VALUES (:t, :ft, :h, :a, now()) ON CONFLICT (tenant_id, fact_type) DO UPDATE SET "
        "max_age_hours = EXCLUDED.max_age_hours, updated_by = EXCLUDED.updated_by, updated_at = now()",
        {"t": tenant_id, "ft": fact_type, "h": hours, "a": actor})
    audit.log_event(tenant_id, "fact_max_age_set", actor or "unknown",
                    details=f"{fact_type}={'no limit' if hours is None else f'{hours}h'}")


def reset_fact_max_age(tenant_id: str, fact_type: str, actor: Optional[str] = None) -> None:
    """Remove the tenant override -- back to DEFAULT_MAX_AGE_HOURS."""
    n = database.execute("DELETE FROM fact_freshness_config WHERE tenant_id = :t AND fact_type = :ft",
                         {"t": tenant_id, "ft": fact_type})
    if n:
        audit.log_event(tenant_id, "fact_max_age_reset", actor or "unknown", details=fact_type)


def staleness_cutoffs(tenant_id: str, now: Optional[datetime] = None) -> Dict[str, Optional[datetime]]:
    """fact_type -> the oldest acceptable computed_at (None = no limit).
    Fact types not listed (e.g. a future Job 3b type) are never refused
    here -- an unconfigured new type is served, not silently hidden."""
    from datetime import timedelta
    now = now or datetime.now(timezone.utc)
    return {ft: (None if cfg["hours"] is None else now - timedelta(hours=cfg["hours"]))
            for ft, cfg in get_fact_max_ages(tenant_id).items()}


def is_stale(fact_type: str, computed_at: Optional[datetime], cutoffs: Dict[str, Optional[datetime]]) -> bool:
    cutoff = cutoffs.get(fact_type)
    return cutoff is not None and (computed_at is None or computed_at < cutoff)


def describe_age(computed_at: Optional[datetime], now: Optional[datetime] = None) -> str:
    if computed_at is None:
        return "unknown age"
    secs = ((now or datetime.now(timezone.utc)) - computed_at).total_seconds()
    if secs < 3600:
        return f"{max(1, int(secs // 60))} min old"
    if secs < 172800:
        return f"{int(secs // 3600)} h old"
    return f"{int(secs // 86400)} days old"


def _compute_source_hash(*parts: Any) -> str:
    """Same staleness-check shape as governed_context.py's own --
    deliberately not imported cross-module (precedent), a tiny
    enough function to duplicate rather than reach into another
    module's private helper for."""
    import hashlib
    blob = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def fetch_eligible_tables(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Tables whose governed_context_table.ai_eligible is already TRUE
    -- the table-level governance gate this whole extraction is scoped
    by, inherited directly rather than re-decided here."""
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name, gc.ai_eligible
        FROM table_metadata t
        JOIN governed_context_table gc ON gc.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
          AND gc.ai_eligible = TRUE
        ORDER BY t.table_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def fetch_eligible_columns(table_id: str) -> List[Dict[str, Any]]:
    """Columns whose governed_context_column.ai_eligible is already
    TRUE -- the column-level gate, independently checked from the
    table-level one above, same "check every level separately"
    discipline established for Layer 5's SQL safety checks."""
    return database.fetch_all(
        "SELECT column_name FROM governed_context_column WHERE table_id = :id AND ai_eligible = TRUE",
        {"id": table_id},
    )


def _fetch_profiling_values(table_id: str, column_name: Optional[str], attribute_ids: tuple) -> Dict[str, str]:
    """Latest value per attribute_id for one column (or, when
    column_name is None, for the table's row_count -- which is stored
    per-column in profiling_results, so any one column's value is
    taken). Same DISTINCT ON ... ORDER BY profiled_at DESC pattern
    fetch_distinct_values() already established."""
    if column_name is not None:
        rows = database.fetch_all(
            "SELECT DISTINCT ON (attribute_id) attribute_id, attribute_value, profiled_at FROM profiling_results "
            "WHERE table_id = :tid AND column_name = :col AND attribute_id = ANY(:aids) "
            "ORDER BY attribute_id, profiled_at DESC",
            {"tid": table_id, "col": column_name, "aids": list(attribute_ids)},
        )
    else:
        rows = database.fetch_all(
            "SELECT DISTINCT ON (attribute_id) attribute_id, attribute_value, profiled_at FROM profiling_results "
            "WHERE table_id = :tid AND attribute_id = ANY(:aids) "
            "ORDER BY attribute_id, profiled_at DESC LIMIT 1",
            {"tid": table_id, "aids": list(attribute_ids)},
        )
    out: Dict[str, Any] = {r["attribute_id"]: r["attribute_value"] for r in rows}
    # when these values were actually MEASURED. A Profile
    # Fact is exactly as fresh as the profiling run it was reshaped from --
    # not as fresh as the extraction that reshaped it. Returned under a key
    # that can't collide with an attribute_id.
    if rows:
        out["__profiled_at__"] = max(r["profiled_at"] for r in rows)
    return out


def _refresh_computed_at(existing: Dict[str, Any], computed_at: datetime, exact: bool = False) -> None:
    """`computed_at` means "when this value was last
    VERIFIED against the data". Before an unchanged re-run skipped the
    write entirely, so a value re-verified this morning kept a month-old
    computed_at -- a staleness ceiling would then have refused perfectly
    fresh facts. Forward-only by default (a query just ran -> "now" is always
    the latest verification), computed_at column only.

    exact=True (Profile Facts): the profiling run's time is AUTHORITATIVE, so
    it is set in either direction. Found on the first live run: facts
    extracted by earlier code carry the EXTRACTION time, which is later than
    the profiling time; forward-only could never correct that, so every
    existing profile fact would have overstated its freshness until the next
    profiling run. With exact=True the first post-deploy extraction fixes them."""
    if existing.get("computed_at") is None or existing["computed_at"] < computed_at or (exact and existing["computed_at"] != computed_at):
        database.execute("UPDATE intelligence_fact SET computed_at = :c WHERE fact_id = :id",
                         {"c": computed_at, "id": existing["fact_id"]})


def _upsert_fact(tenant_id: str, fact_type: str, fact_subtype: str, fact_text: str, fact_value: Any, searchable_text: str,
                  source_hash: str, sources: List[Dict[str, Optional[str]]],
                  computed_at: Optional[datetime] = None) -> Tuple[str, str]:
    """
    One fact, written idempotently: if an identical-shaped fact already
    exists for this tenant/fact_type/fact_subtype/first source (checked
    via source_hash, same skip-if-unchanged discipline governed_context.py
    already uses), this UPDATEs it in place rather than creating a
    duplicate row on every re-run. `sources` is a list of
    {connection_id, table_id, column_name, role} dicts -- almost always
    one entry this round (Profile Facts), the shape ready for
    Analytical Facts' multi-source case later.

    `fact_subtype` is a REQUIRED discriminator, not
    optional -- (tenant_id, fact_type, table_id, column_name) alone is
    NOT unique: a single column can produce both a min_max fact and a
    distinct_values fact, both fact_type='profile', same table_id/
    column_name. Omitting fact_subtype from the lookup made the second
    write silently overwrite the first (found by actually running this
    against a real database, not caught by mocks) -- never omit it here.

    Returns (fact_id, status) where status is "created"/"updated"/
    "unchanged": previously this returned just
    fact_id and the caller counted every call as "created", even a pure
    no-op idempotent skip, so a real re-run with nothing to do still
    reported "7 facts created_or_updated" identically to the first run.
    Caught the same way as the collision above -- by actually running
    this twice against a real database and comparing the numbers, not by
    reading the code and assuming the counter meant what its name says.
    """
    now = datetime.now(timezone.utc)
    computed_at = computed_at or now  # profile facts pass the PROFILING time
    first_source = sources[0]
    existing = database.fetch_one(
        """
        SELECT f.fact_id, f.source_hash, f.computed_at, f.searchable_text FROM intelligence_fact f
        JOIN intelligence_fact_source s ON s.fact_id = f.fact_id
        WHERE f.tenant_id = :tid AND f.fact_type = :ft AND f.fact_subtype = :fst AND s.table_id = :table_id
          AND (s.column_name = :col OR (s.column_name IS NULL AND :col IS NULL))
        """,
        {"tid": tenant_id, "ft": fact_type, "fst": fact_subtype, "table_id": first_source["table_id"], "col": first_source.get("column_name")},
    )
    if existing and existing["source_hash"] == source_hash:
        # the value is unchanged, but it may have been
        # RE-MEASURED more recently -- move computed_at forward (never back),
        # and touch nothing else: updated_at and source_hash stay put, so this
        # still counts as "unchanged" and triggers no re-embed.
        _refresh_computed_at(existing, computed_at, exact=True)  # _upsert_fact is Profile Facts only
        _refresh_searchable_text(existing["fact_id"], existing.get("searchable_text"), searchable_text)
        return existing["fact_id"], "unchanged"

    if existing:
        fact_id = existing["fact_id"]
        database.execute(
            "UPDATE intelligence_fact SET fact_text = :text, fact_value = :val, searchable_text = :st, "
            "source_hash = :sh, computed_at = :cat, updated_at = :now WHERE fact_id = :id",
            {"text": fact_text, "val": json.dumps(fact_value), "st": searchable_text, "sh": source_hash, "now": now,
             "cat": computed_at, "id": fact_id},
        )
        return fact_id, "updated"

    fact_id = f"fact_{uuid.uuid4().hex[:12]}"
    database.execute(
        """
        INSERT INTO intelligence_fact (fact_id, tenant_id, fact_type, fact_subtype, fact_text, fact_value,
                                        searchable_text, source_hash, computed_at, is_reviewed, created_at, updated_at)
        VALUES (:id, :tid, :ft, :fst, :text, :val, :st, :sh, :cat, TRUE, :now, :now)
        """,
        {"id": fact_id, "tid": tenant_id, "ft": fact_type, "fst": fact_subtype, "text": fact_text, "val": json.dumps(fact_value),
         "st": searchable_text, "sh": source_hash, "now": now, "cat": computed_at},
    )
    for src in sources:
        database.execute(
            "INSERT INTO intelligence_fact_source (fact_source_id, fact_id, connection_id, table_id, column_name, role) "
            "VALUES (:id, :fid, :cid, :tid, :col, :role)",
            {"id": f"factsrc_{uuid.uuid4().hex[:12]}", "fid": fact_id, "cid": src["connection_id"],
             "tid": src["table_id"], "col": src.get("column_name"), "role": src.get("role", "profile_source")},
        )
    return fact_id, "created"


def _retire_profile_fact(tenant_id: str, table_id: str, column_name: str, subtype: str) -> int:
    """delete a Profile Fact that no longer qualifies
    (profile facts have no review/reject state to preserve -- they're
    deterministic, is_reviewed=TRUE by default). Sources cascade."""
    rows = database.fetch_all(
        "SELECT DISTINCT f.fact_id FROM intelligence_fact f JOIN intelligence_fact_source s ON s.fact_id = f.fact_id "
        "WHERE f.tenant_id = :tid AND f.fact_type = 'profile' AND f.fact_subtype = :st "
        "  AND s.table_id = :t AND s.column_name = :c",
        {"tid": tenant_id, "st": subtype, "t": table_id, "c": column_name},
    )
    for r in rows:
        database.execute("DELETE FROM intelligence_fact WHERE fact_id = :id", {"id": r["fact_id"]})
    return len(rows)


def extract_profile_facts_for_table(tenant_id: str, connection_id: str, table_id: str, table_name: str,
                                    confirm_large: bool = False) -> Dict[str, Any]:
    """All Profile Facts for one table: row_count (table-level, if
    captured) + min/max and distinct_values per eligible column (if
    captured). Returns counts, not raised exceptions -- one column's
    missing/malformed profiling data should never block another
    column's fact, same per-item resilience this whole codebase's
    suggestion scripts already use.

    created/updated/unchanged are now genuinely
    distinct counts (previously "created" incremented on every
    successful _upsert_fact call, including a pure idempotent no-op --
    a second identical run reported the exact same "created" number as
    the first, which is what actually exposed both bugs fixed in)."""
    created = updated = unchanged = skipped = retired = not_categorical = 0

    def _tally(status: str) -> None:
        nonlocal created, updated, unchanged
        if status == "created":
            created += 1
        elif status == "updated":
            updated += 1
        else:
            unchanged += 1

    # a table profiled from a SAMPLE (a paid platform) -- its facts come from exact queries,
    # never from the sample; a large table is refused unless confirmed (nothing is built, nothing retired)
    exact: Optional[Dict[Optional[str], Dict[str, Any]]] = None
    if _is_sampled(table_id):
        from engines import cost_guard
        try:
            exact = _exact_profile_values(_connection_row(connection_id), table_id, table_name, confirm_large)
        except cost_guard.CostGuardRefused as exc:
            return {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0, "retired": 0, "not_categorical": 0,
                    "refused": str(exc)}

    def _vals(column: Optional[str], attribute_ids: tuple) -> Dict[str, Any]:
        if exact is None:
            return _fetch_profiling_values(table_id, column, attribute_ids)
        e = exact.get(column) or {}
        got = {a: e[a] for a in attribute_ids if a in e}
        if got:
            got["__profiled_at__"] = e.get("__profiled_at__")
        return got

    row_count_vals = _vals(None, (ROW_COUNT_ATTRIBUTE_ID,))
    if ROW_COUNT_ATTRIBUTE_ID in row_count_vals:
        rc = row_count_vals[ROW_COUNT_ATTRIBUTE_ID]
        text = f"The {table_name} table has {rc} rows."
        source_hash = _compute_source_hash(table_id, "row_count", rc)
        _, status = _upsert_fact(
            tenant_id, "profile", "row_count", text, {"row_count": rc},
            _descriptor(tenant_id, table_id, table_name, "profile", "row_count"), source_hash,
            [{"connection_id": connection_id, "table_id": table_id, "column_name": None, "role": "profile_source"}],
            computed_at=row_count_vals.get("__profiled_at__"),
        )
        _tally(status)

    for col in fetch_eligible_columns(table_id):
        col_name = col["column_name"]
        minmax = _vals(col_name, MIN_MAX_ATTRIBUTE_IDS)
        if "min_value" in minmax and "max_value" in minmax:
            lo, hi = minmax["min_value"], minmax["max_value"]
            text = f"The {col_name} column in {table_name} ranges from {lo} to {hi}."
            source_hash = _compute_source_hash(table_id, col_name, "min_max", lo, hi)
            _, status = _upsert_fact(
                tenant_id, "profile", "min_max", text, {"min": lo, "max": hi},
                _descriptor(tenant_id, table_id, table_name, "profile", "min_max", column=col_name), source_hash,
                [{"connection_id": connection_id, "table_id": table_id, "column_name": col_name, "role": "profile_source"}],
                computed_at=minmax.get("__profiled_at__"),
            )
            _tally(status)
        else:
            skipped += 1

        if exact is not None and (exact.get(col_name) or {}).get("__too_many__"):
            # more values in the whole table than its threshold -- whatever the sample showed, not a category
            retired += _retire_profile_fact(tenant_id, table_id, col_name, "distinct_values")
            not_categorical += 1
            continue
        dv = _vals(col_name, (DISTINCT_VALUES_ATTRIBUTE_ID,))
        if DISTINCT_VALUES_ATTRIBUTE_ID in dv:
            try:
                values = json.loads(dv[DISTINCT_VALUES_ATTRIBUTE_ID])
            except (json.JSONDecodeError, TypeError):
                skipped += 1
                continue
            # low cardinality alone doesn't make a
            # CATEGORY. A long-text/XML column in a tiny table (e.g.
            # jobcandidate.resume, 13 rows) passed the <=50 test while every
            # "value" was a whole document -- ~30k-token facts that failed
            # embedding, and whole resumes sent out as "distinct values".
            # Checked on profiling stats first, then on the actual values
            # (authoritative even when length stats weren't profiled). A fact
            # that no longer qualifies is RETIRED, not left to be served.
            import fact_eligibility
            st = _column_stats(table_id, col_name)
            ok, why = fact_eligibility.distinct_values_eligible(
                st["data_type"], st["distinct_count"], st["max_length"], st["avg_length"])
            if ok:
                ok, why = fact_eligibility.distinct_values_list_ok(values)
            if not ok:
                n_retired = _retire_profile_fact(tenant_id, table_id, col_name, "distinct_values")
                retired += n_retired
                not_categorical += 1
                logger.info("distinct_values not captured for %s.%s: %s%s", table_name, col_name, why,
                            f" (retired {n_retired} existing fact)" if n_retired else "")
                continue
            text = f"The {col_name} column in {table_name} has these values: {', '.join(str(v) for v in values)}."
            source_hash = _compute_source_hash(table_id, col_name, "distinct_values", values)
            _, status = _upsert_fact(
                tenant_id, "profile", "distinct_values", text, {"distinct_values": values},
                _descriptor(tenant_id, table_id, table_name, "profile", "distinct_values", column=col_name, labels=values),
                source_hash,
                [{"connection_id": connection_id, "table_id": table_id, "column_name": col_name, "role": "profile_source"}],
                computed_at=dv.get("__profiled_at__"),
            )
            _tally(status)
        else:
            skipped += 1

    return {"created": created, "updated": updated, "unchanged": unchanged, "skipped": skipped,
            "retired": retired, "not_categorical": not_categorical}


def extract_profile_facts(tenant_id: str, connection_id: str, confirm_large: bool = False) -> Dict[str, Any]:
    """Main entry point: every ai_eligible table in the connection.: `refused` lists the large tables on a paid
    platform that were not read (confirm_large=True reads them)."""
    tables = fetch_eligible_tables(tenant_id, connection_id)
    total_created = total_updated = total_unchanged = total_skipped = total_retired = total_not_cat = 0
    refused: List[str] = []
    for t in tables:
        result = extract_profile_facts_for_table(tenant_id, connection_id, t["table_id"], t["table_name"],
                                                 confirm_large=confirm_large)
        if result.get("refused"):
            refused.append(result["refused"])
        total_created += result["created"]
        total_updated += result["updated"]
        total_unchanged += result["unchanged"]
        total_skipped += result["skipped"]
        total_retired += result["retired"]
        total_not_cat += result["not_categorical"]
    return {
        "tables_processed": len(tables),
        "facts_created": total_created,
        "facts_updated": total_updated,
        "facts_unchanged": total_unchanged,
        "facts_skipped": total_skipped,
        # columns whose values aren't a category (long
        # text / XML / JSON) -- no distinct_values fact; any existing one retired.
        "distinct_values_not_categorical": total_not_cat,
        "facts_retired": total_retired,
        "refused": refused,
    }


# =============================================================================
# Job 3a -- Analytical Facts (original Job 3, split out as
# Job 3a, built by)
# =============================================================================
ANALYTICAL_FACT_TYPE = "analytical"
SUBTYPE_GROUP_COUNT = "group_count"          # rows per group, no measure
SUBTYPE_GROUP_AGGREGATE = "group_aggregate"  # count/sum/avg/min/max of one measure per group
NULL_GROUP_LABEL = "(null)"


def _analytical_fact_key(table_id: str, dimension: str, measure: Optional[str]) -> str:
    """the stable identity (intelligence_fact.fact_key).
    (fact_type, fact_subtype, first source) is NOT unique for Analytical
    Facts -- one grouping key yields one fact per measure, all sharing the
    same first source -- the exact collision class already hit once."""
    return f"analytical:{table_id}:{dimension}:{measure or '*'}"


def _latest_distinct_count(table_id: str, column_name: str) -> Optional[int]:
    row = database.fetch_one(
        "SELECT attribute_value FROM profiling_results WHERE table_id = :tid AND column_name = :col "
        "AND attribute_id = 'distinct_count' ORDER BY profiled_at DESC LIMIT 1",
        {"tid": table_id, "col": column_name},
    )
    if not row:
        return None
    try:
        return int(float(row["attribute_value"]))
    except (TypeError, ValueError):
        return None


def _relationship_key_columns(table_id: str) -> set:
    """Columns on EITHER side of an active relationship touching this
    table. Excluded as measures: summing/averaging a join key (customer_id)
    is a structurally meaningless aggregate, never a useful fact."""
    rows = database.fetch_all(
        "SELECT source_table_id, source_column, target_table_id, target_column FROM table_relationship_metadata "
        "WHERE active_flag = TRUE AND (source_table_id = :id OR target_table_id = :id)",
        {"id": table_id},
    )
    cols = set()
    for r in rows:
        if r["source_table_id"] == table_id:
            cols.add(r["source_column"])
        if r["target_table_id"] == table_id:
            cols.add(r["target_column"])
    return cols


# =============================================================================
# (build 4, P4c) -- the facts apply the rules the BUSINESS SIGNED OFF
# =============================================================================
# A rule is applied only when the consultant STATED it in a field AND the business CONFIRMED it
# a current-rows rule = a confirmed, active business rule with the same conditions as the consultant's current_rule for
# the table; a latest-row rule = a confirmed, active metric on the table with latest_per; code labels = the
# consultant's code_labels for a dimension whose vocabulary term was confirmed at sign-off.
def _latest_business_model(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    row = database.fetch_one(
        "SELECT business_model FROM consultant_business_model WHERE tenant_id = :t AND connection_id = :c "
        "AND business_model IS NOT NULL ORDER BY created_at DESC LIMIT 1", {"t": tenant_id, "c": connection_id})
    bm = (row or {}).get("business_model") or {}
    return json.loads(bm) if isinstance(bm, str) else bm


def _condition_set(conds: Any) -> Optional[frozenset]:
    import business_rules
    if isinstance(conds, str):
        try:
            conds = json.loads(conds)
        except ValueError:
            return None
    if not isinstance(conds, list) or not conds:
        return None
    norm = business_rules.normalize_conditions(
        [{**c, "operator": c.get("operator") or c.get("op")} for c in conds if isinstance(c, dict)])
    return frozenset((str(c.get("column") or "").lower(), c.get("operator"),
                      None if c.get("value") is None else json.dumps(c.get("value"), default=str).lower()) for c in norm)


def scope_rule_for_table(tenant_id: str, connection_id: str, table_id: str, table_name: str) -> Optional[Dict[str, Any]]:
    """The signed-off scope of a table's rows, or None: {"kind": "current", "name", "conditions"} or
    {"kind": "latest", "key", "order_by"}. A current-rows rule wins over a latest-row rule."""
    bm = _latest_business_model(tenant_id, connection_id)
    stated = [_condition_set((e.get("current_rule") or {}).get("filters")) for e in bm.get("entities") or []
              if isinstance(e, dict) and isinstance(e.get("current_rule"), dict)
              and str(e["current_rule"].get("table") or "").lower() == table_name.lower()]
    stated = {s for s in stated if s}
    if stated:
        for br in database.fetch_all(
                "SELECT rule_name, conditions FROM business_rule_metadata WHERE tenant_id = :t AND table_id = :tid "
                "AND is_active = TRUE AND is_reviewed = TRUE ORDER BY rule_name", {"t": tenant_id, "tid": table_id}):
            if _condition_set(br["conditions"]) in stated:
                conds = br["conditions"]
                return {"kind": "current", "name": br["rule_name"],
                        "conditions": json.loads(conds) if isinstance(conds, str) else conds}
    cols = {r["column_name"] for r in database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :t", {"t": table_id})}
    for m in database.fetch_all(
            "SELECT latest_per FROM metric_metadata WHERE tenant_id = :t AND base_table_id = :tid AND active_flag = TRUE "
            "AND is_reviewed = TRUE AND latest_per IS NOT NULL ORDER BY metric_name", {"t": tenant_id, "tid": table_id}):
        lp = m["latest_per"]
        lp = json.loads(lp) if isinstance(lp, str) else lp
        if isinstance(lp, dict) and lp.get("key") in cols and lp.get("order_by") in cols:
            return {"kind": "latest", "key": lp["key"], "order_by": lp["order_by"]}
    return None


def confirmed_code_labels(tenant_id: str, connection_id: str, table_name: str) -> Dict[str, Dict[str, str]]:
    """{column: {code_key: label}} for this table's dimensions confirmed at sign-off that the consultant labelled."""
    import consultant
    confirmed = {r["column_name"].lower() for r in database.fetch_all(
        "SELECT column_name FROM vocabulary_draft WHERE tenant_id = :t AND connection_id = :c AND kind = 'dimension' "
        "AND lower(table_name) = lower(:tn) AND decision = 'confirmed' AND published_at IS NOT NULL "
        "AND column_name IS NOT NULL", {"t": tenant_id, "c": connection_id, "tn": table_name})}
    out: Dict[str, Dict[str, str]] = {}
    for d in _latest_business_model(tenant_id, connection_id).get("key_dimensions") or []:
        ref, labels = (d or {}).get("column") or "", (d or {}).get("code_labels")
        if "." not in ref or not isinstance(labels, dict) or not labels:
            continue
        tbl, col = ref.rsplit(".", 1)
        if tbl.lower() == table_name.lower() and col.lower() in confirmed:
            out[col.lower()] = {consultant.code_key(k): str(v) for k, v in labels.items() if str(v).strip()}
    return out


def build_analytical_candidates(tenant_id: str, connection_row: Dict[str, Any], table_row: Dict[str, Any]) -> Dict[str, Any]:
    """
    the structurally-bounded candidate set for one table,
    computed deterministically -- no LLM involved anywhere.

    Grouping keys (dimensions): AI-eligible columns (governed_context_
    column.ai_eligible, checked per column) whose LATEST profiled
    distinct_count is between 1 and the column's effective low-cardinality
    threshold, resolved fresh through real column -> table ->
    connection -> tenant cascade (profiling.LOW_CARDINALITY_THRESHOLD as
    the final fallback) -- the same definition of "low-cardinality"
    profiling.py itself uses, not a second one.

    Measures: AI-eligible columns with a numeric data_type (profiling.py's
    own _is_numeric_sql_type(), not a second heuristic), EXCLUDING primary
    keys and relationship key columns (summing an ID is meaningless). A
    numeric low-cardinality column (e.g. quantity 1-5) can be BOTH a
    dimension and a measure -- just never against itself.

    Returns {"dimensions": [...], "measures": [...], "excluded": {col: reason}}
    -- the exclusions are returned, not silently dropped, so the CLI can
    show WHY a column produced nothing.
    """
    import profiling  # local: profiling pulls in pandas; keep Job 1's import cost unchanged

    table_id = table_row["table_id"]
    eligible = {r["column_name"] for r in fetch_eligible_columns(table_id)}
    columns = database.fetch_all(
        "SELECT c.column_name, c.data_type, c.is_primary_key, s.low_cardinality_threshold "
        "FROM column_metadata c LEFT JOIN semantic_column_metadata s "
        "  ON s.table_id = c.table_id AND s.column_name = c.column_name "
        "WHERE c.table_id = :id ORDER BY c.ordinal_position",
        {"id": table_id},
    )
    rel_keys = _relationship_key_columns(table_id)
    # (phase 3f): the column evidence decides what is a measure, how it is aggregated, and
    # what may group; a column without a stored verdict keeps the rules below as they were
    import fact_evidence
    kinds = {r["column_name"]: r["kind"] for r in database.fetch_all(
        "SELECT column_name, kind FROM column_evidence WHERE table_id = :id", {"id": table_id})}
    import fact_eligibility
    rc_raw = _fetch_profiling_values(table_id, None, (ROW_COUNT_ATTRIBUTE_ID,)).get(ROW_COUNT_ATTRIBUTE_ID)
    try:
        table_row_count = int(float(rc_raw)) if rc_raw not in (None, "") else None
    except (TypeError, ValueError):
        table_row_count = None
    dimensions: List[Dict[str, Any]] = []
    measures: List[Dict[str, Any]] = []
    excluded: Dict[str, str] = {}

    for col in columns:
        name = col["column_name"]
        if name not in eligible:
            excluded[name] = "not ai_eligible"
            continue

        threshold = metadata.get_effective_low_cardinality_threshold(
            column_row={"low_cardinality_threshold": col.get("low_cardinality_threshold")},
            table_row=table_row, connection_row=connection_row,
        ) or profiling.LOW_CARDINALITY_THRESHOLD
        distinct_count = _latest_distinct_count(table_id, name)
        is_dimension = distinct_count is not None and 0 < distinct_count <= threshold
        not_a_key_reason = None
        if is_dimension:
            # same "is it really a CATEGORY" rule as
            # distinct_values (convention -- the sibling that picks from
            # the same low-cardinality notion), plus: an all-unique column
            # gives one row per group, a single-value column gives one group
            # -- neither is an aggregation. Such existing facts are retired
            # by the normal "no longer a candidate" path below.
            st = _column_stats(table_id, name)
            ok, why = fact_eligibility.grouping_key_eligible(
                col.get("data_type"), distinct_count, table_row_count, st["max_length"], st["avg_length"],
                is_primary_key=bool(col.get("is_primary_key")),
                is_numeric=profiling._is_numeric_sql_type(col.get("data_type")))
            if not ok:
                is_dimension, not_a_key_reason = False, why
            elif not fact_evidence.dimension_allowed(kinds.get(name)):
                is_dimension, not_a_key_reason = False, f"a {kinds.get(name)} column cannot group (#443)"
        if is_dimension:
            # an all-unique LABEL (a lookup's names) keeps its
            # measure facts ("shipbase by ship method") but not a count fact --
            # "1 row per name" says nothing.
            all_unique = (table_row_count is not None and table_row_count > 1
                          and distinct_count >= table_row_count)
            dimensions.append({"column_name": name, "distinct_count": distinct_count, "threshold": threshold,
                               "all_unique": all_unique})

        is_numeric = profiling._is_numeric_sql_type(col.get("data_type"))
        aggregates = fact_evidence.measure_aggregates(kinds.get(name))
        if is_numeric and not col.get("is_primary_key") and name not in rel_keys and aggregates:
            measures.append({"column_name": name, "data_type": col.get("data_type"), "aggregates": aggregates})
        elif not is_dimension:
            if is_numeric and aggregates is None and not col.get("is_primary_key") and name not in rel_keys:
                excluded[name] = f"a {kinds.get(name)} column -- not a measure (#443)"
            elif not_a_key_reason:
                excluded[name] = f"not a grouping key: {not_a_key_reason}"
            elif distinct_count is None:
                excluded[name] = "no profiled distinct_count (run profiling first)"
            elif col.get("is_primary_key") or name in rel_keys:
                excluded[name] = "key column (primary/relationship key) -- not a meaningful measure"
            elif not is_numeric:
                excluded[name] = f"not low-cardinality ({distinct_count} > threshold {threshold}) and not numeric"
            else:
                excluded[name] = "not low-cardinality"
    return {"dimensions": dimensions, "measures": measures, "excluded": excluded}


def _build_group_sql(dimension: str, measures: List[str], dialect: str, qualified_table: str,
                     where: Optional[str] = None, latest: Optional[Dict[str, str]] = None) -> str:
    """One GROUP BY for one grouping key, every measure aggregated at once
    -- same "one round trip, no row data leaves the database" SQL-pushdown
    discipline profiling.py uses. Measure aggregates are aliased
    positionally (m0_sum, m1_avg, ...) so a column name never has to be
    re-quoted as an alias. Dialect handling reuses source.quote_identifier()
    and profiling.py's own cast convention (MySQL has no :: casts)."""
    import source
    q = lambda n: source.quote_identifier(n, dialect)  # noqa: E731
    cast = _double_cast(dialect)
    d = q(dimension)
    parts = [f"{d} AS dim_value", "COUNT(*) AS row_count"]
    for i, m in enumerate(measures):
        c = q(m)
        parts += [f"COUNT({c}) AS m{i}_count", f"SUM({cast(c)}) AS m{i}_sum", f"AVG({cast(c)}) AS m{i}_avg",
                  f"MIN({cast(c)}) AS m{i}_min", f"MAX({cast(c)}) AS m{i}_max"]
    # ORDER BY includes the dimension itself as a tiebreak -- found on the
    # first live run: groups with EQUAL counts (4 statuses x 250
    # rows each) have no defined order under COUNT(*) alone, so the same
    # data could hash differently run to run, reporting a spurious
    # "updated" and triggering a needless re-embed every time.
    # a SCOPE the business signed off -- its current rows (`where`, compiled by business_rules from
    # the confirmed condition) or the latest row per key (`latest`, the same window form as build_metric_sql)
    src = qualified_table
    if latest:
        src = (f"(SELECT *, ROW_NUMBER() OVER (PARTITION BY {q(latest['key'])} ORDER BY {q(latest['order_by'])} DESC "
               f"NULLS LAST) AS byod_rn FROM {qualified_table}) AS latest_rows")
        where = "byod_rn = 1"
    return (f"SELECT {', '.join(parts)} FROM {src}" + (f" WHERE {where}" if where else "")
            + f" GROUP BY {d} ORDER BY COUNT(*) DESC, {d}")


def _family(dialect: Optional[str]) -> str:
    from engines import registry
    try:
        return registry.get(dialect).family
    except Exception:  # noqa: BLE001
        return (dialect or "").lower()


def _double_cast(dialect: Optional[str]):
    """a cast to double each engine accepts. PostgreSQL-like engines keep `:double precision`
    (unchanged); the MySQL family (MariaDB, TiDB ... included -- before, only 'mysql' itself) and Snowflake /
    Databricks use CAST(.. AS DOUBLE); SQL Server and Fabric CAST(.. AS FLOAT); Oracle BINARY_DOUBLE. Before
    every engine but MySQL got `::`, which T-SQL, Oracle and the MySQL variants refuse."""
    fam = _family(dialect)
    if fam in ("mysql", "snowflake", "databricks"):
        return lambda e: f"CAST({e} AS DOUBLE)"
    if fam == "sqlserver":
        return lambda e: f"CAST({e} AS FLOAT)"
    if fam == "oracle":
        return lambda e: f"CAST({e} AS BINARY_DOUBLE)"
    # through numeric -- PostgreSQL refuses money:double precision (every grouping on a table with a
    # money measure failed, a); numeric accepts every numeric type, money included
    return lambda e: f"{e}::numeric::double precision"


# =============================================================================
# facts on the paid / shared platforms: EXACT, under the cost guard
# =============================================================================
# Profiling there reads a SAMPLE. A fact must be true of the table, so a sampled profile is never turned into
# a fact: the row count, min / max and the value lists are computed exactly (one query per table, one per value
# list), analytical facts and metric values run their own exact queries -- all through the platform's own driver
# (source._rows) -- and a table estimated above BYOD_COST_LARGE_ROWS is refused in plain words unless confirmed.
def _platform_source(connection_row: Dict[str, Any]):
    """The SourceConnection when this connection is a guarded (paid / shared) platform, else None."""
    import source
    from engines import cost_guard
    src = source.build_source_connection(connection_row)
    return src if cost_guard.guarded(src.dialect) else None


def _connection_row(connection_id: str) -> Dict[str, Any]:
    return database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c", {"c": connection_id})


def _exact_profile_sql(dialect: str, qualified: str, columns: List[str]) -> str:
    """One exact query: the row count and min / max of each given column."""
    import source
    parts = ["COUNT(*) AS n"]
    for i, c in enumerate(columns):
        qc = source.quote_identifier(c, dialect)
        parts += [f"MIN({qc}) AS c{i}_min", f"MAX({qc}) AS c{i}_max"]
    return f"SELECT {', '.join(parts)} FROM {qualified}"


def _exact_values_sql(dialect: str, qualified: str, column: str, limit: int) -> str:
    """The column's distinct values, at most `limit` of them (one more than the threshold tells 'too many')."""
    import source
    qc = source.quote_identifier(column, dialect)
    if _family(dialect) == "sqlserver":
        return f"SELECT DISTINCT TOP ({int(limit)}) {qc} AS v FROM {qualified} ORDER BY v"
    return f"SELECT DISTINCT {qc} AS v FROM {qualified} ORDER BY v LIMIT {int(limit)}"


def _as_text(v: Any) -> Optional[str]:
    if v is None:
        return None
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def _is_sampled(table_id: str) -> bool:
    """Whether this table's LATEST profiling run came from a sample (marker)."""
    import profiling
    r = database.fetch_one(
        "SELECT bool_or(attribute_id = :s) AS sampled FROM profiling_results WHERE table_id = :t AND run_id = "
        "(SELECT run_id FROM profiling_results WHERE table_id = :t ORDER BY profiled_at DESC LIMIT 1)",
        {"t": table_id, "s": profiling.SAMPLED_ATTRIBUTE_ID})
    return bool(r and r["sampled"])


def _exact_profile_values(connection_row: Dict[str, Any], table_id: str, table_name: str,
                          confirm_large: bool) -> Dict[Optional[str], Dict[str, Any]]:
    """The values a profile fact is built from, computed EXACTLY on the platform: {None: {row_count}, column:
    {min_value, max_value, distinct_values}} -- min / max only for columns the profile measured that way, value
    lists only for columns whose profile captured one (the consent / threshold gates already passed), and a list
    only when the column really has no more values than its threshold. Raises cost_guard.CostGuardRefused."""
    import metadata
    import source
    from engines import cost_guard
    src = source.build_source_connection(connection_row)
    cost_guard.check_full_scan(src, table_name, confirm_large, what=f"Facts on '{table_name}'")
    qualified = source.qualified_table_name(src, table_name)
    now = datetime.now(timezone.utc)
    measured = database.fetch_all(
        "SELECT DISTINCT column_name, attribute_id FROM profiling_results WHERE table_id = :t AND attribute_id = "
        "ANY(:a)", {"t": table_id, "a": ["min_value", "max_value", DISTINCT_VALUES_ATTRIBUTE_ID]})
    eligible = {c["column_name"] for c in fetch_eligible_columns(table_id)}
    minmax_cols = sorted({r["column_name"] for r in measured if r["attribute_id"] == "min_value"} & eligible)
    list_cols = sorted({r["column_name"] for r in measured if r["attribute_id"] == DISTINCT_VALUES_ATTRIBUTE_ID}
                       & eligible)
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :t", {"t": table_id}) or {}
    out: Dict[Optional[str], Dict[str, Any]] = {}
    engine = source.open_engine(src)
    try:
        with engine.connect() as conn:
            cols, rows = source._rows(conn, _exact_profile_sql(src.dialect, qualified, minmax_cols))
            row = dict(zip([str(c).lower() for c in cols], rows[0])) if rows else {}
            out[None] = {ROW_COUNT_ATTRIBUTE_ID: str(int(row.get("n") or 0)), "__profiled_at__": now}
            for i, c in enumerate(minmax_cols):
                lo, hi = _as_text(row.get(f"c{i}_min")), _as_text(row.get(f"c{i}_max"))
                if lo is not None and hi is not None:
                    out.setdefault(c, {"__profiled_at__": now}).update(min_value=lo, max_value=hi)
            for c in list_cols:
                limit = metadata.get_effective_low_cardinality_threshold(None, table_row, connection_row) or 20
                _, vals = source._rows(conn, _exact_values_sql(src.dialect, qualified, c, limit + 1))
                values = [_as_text(v[0]) for v in vals if v[0] is not None]
                entry = out.setdefault(c, {"__profiled_at__": now})
                entry["__too_many__"] = len(vals) > limit
                if not entry["__too_many__"]:
                    entry[DISTINCT_VALUES_ATTRIBUTE_ID] = json.dumps(values)
    finally:
        engine.dispose()
    return out


def _num(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, str):
        v = _parse_formatted_number(v)
    f = float(v)
    return int(f) if f.is_integer() else round(f, 4)


_FORMATTED_NUMBER = re.compile(r"^\(?\s*-?\s*[^\d\s()-]{0,4}\s*-?\s*\d[\d.,\s]*\s*[^\d\s()-]{0,4}\s*\)?$")


def _parse_formatted_number(text: str) -> float:
    """some databases return a number FORMATTED -- PostgreSQL's `money` type (AdventureWorks' sales
    amounts) comes back as '$111,090,000.00', '-$5.00' or '($5.00)', and other locales write '1.234,56 EUR'. Keep only
    the number: currency symbols, letters and spaces dropped; a trailing comma+1-2 digits (and no later dot) is the
    decimal separator, otherwise commas/spaces group thousands. Raises ValueError when no number is left."""
    t = text.strip()
    if not _FORMATTED_NUMBER.match(t):  # e.g. a date '2014-06-30' is not a number -- never turn it into one
        raise ValueError(f"not a number: {text!r}")
    negative = (t.startswith("(") and t.endswith(")")) or t.lstrip().startswith("-") or "-" in t.split()[0][:3]
    t = re.sub(r"[^\d.,]", "", t)
    if "," in t and "." in t:
        if t.rfind(",") > t.rfind("."):
            t = t.replace(".", "").replace(",", ".")  # 1.234,56
        else:
            t = t.replace(",", "")  # 1,234.56
    elif "," in t:
        t = t.replace(",", ".") if re.search(r",\d{1,2}$", t) and t.count(",") == 1 else t.replace(",", "")
    if not re.search(r"\d", t):
        raise ValueError(f"no number in {text!r}")
    f = float(t)
    return -f if negative else f


def _fmt(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return f"{v:,}" if isinstance(v, int) else f"{v:,.4f}".rstrip("0").rstrip(".")


def _label(table_id: str, column_name: str) -> str:
    """Reviewed business_name when one exists, else the raw column name --
    used only in searchable_text, where a human's name for the column
    improves embedding match against how people actually phrase questions."""
    row = database.fetch_one(
        "SELECT business_name, is_reviewed FROM semantic_column_metadata WHERE table_id = :t AND column_name = :c",
        {"t": table_id, "c": column_name},
    )
    if row and row.get("business_name") and row.get("is_reviewed"):
        return row["business_name"]
    return column_name


def _table_label(table_id: str) -> Optional[str]:
    """Reviewed table business_name, same rule as _label() for columns."""
    row = database.fetch_one(
        "SELECT business_name, is_reviewed FROM semantic_table_metadata WHERE table_id = :t", {"t": table_id})
    if row and row.get("business_name") and row.get("is_reviewed"):
        return row["business_name"]
    return None


def _glossary_words(tenant_id: str, table_id: str, column_names: List[str]) -> List[str]:
    """confirmed glossary terms + their synonyms mapped to
    these columns (or to the table as a whole) -- the everyday words people
    actually type ("salary" for rate). Only reviewed, active terms: a
    suggestion nobody confirmed must not steer retrieval."""
    rows = database.fetch_all(
        "SELECT DISTINCT g.term, g.synonyms FROM business_glossary g "
        "JOIN glossary_term_mapping m ON m.glossary_id = g.glossary_id "
        "WHERE g.tenant_id = :tid AND g.active_flag = TRUE AND g.is_reviewed = TRUE AND m.table_id = :t "
        "  AND m.status = 'confirmed' "
        "  AND (m.column_name IS NULL OR m.column_name = ANY(:cols))",
        {"tid": tenant_id, "t": table_id, "cols": [c for c in column_names if c]},
    )
    words: List[str] = []
    for r in rows:
        words.append(r["term"])
        words.extend(x.strip() for x in (r.get("synonyms") or "").split(",") if x.strip())
    return words


def _column_stats(table_id: str, column_name: str) -> Dict[str, Any]:
    """what fact_eligibility needs to tell a CATEGORY
    from a long-text/XML column that merely has few rows. Latest profiled
    max/avg length and distinct_count (absent when that profiling
    attribute is inactive -- the post-fetch value check still applies)."""
    col = database.fetch_one("SELECT data_type FROM column_metadata WHERE table_id = :t AND column_name = :c",
                             {"t": table_id, "c": column_name}) or {}
    vals = _fetch_profiling_values(table_id, column_name, ("max_length", "avg_length", "distinct_count"))

    def _f(k):
        try:
            return float(vals[k]) if vals.get(k) not in (None, "") else None
        except (TypeError, ValueError):
            return None
    dc = _f("distinct_count")
    return {"data_type": col.get("data_type"), "max_length": _f("max_length"), "avg_length": _f("avg_length"),
            "distinct_count": int(dc) if dc is not None else None}


def _descriptor(tenant_id: str, table_id: str, table_name: str, fact_type: str, subtype: str,
                column: Optional[str] = None, dimension: Optional[str] = None,
                labels: Optional[List[Any]] = None, aggregates: Optional[List[str]] = None) -> str:
    """searchable_text for a fact is a DESCRIPTOR -- what the
    fact is about, phrased the way people ask -- built by fact_descriptor.py.
    fact_text stays the complete answer. A descriptor can't overflow the
    embedding input limit and matches questions better than rows of numbers."""
    import fact_descriptor
    cols = [c for c in (column, dimension) if c]
    return fact_descriptor.build_descriptor(fact_descriptor.FactDescriptorInput(
        fact_type=fact_type, fact_subtype=subtype, table_name=table_name,
        table_business_name=_table_label(table_id),
        column_name=column, column_business_name=_label(table_id, column) if column else None,
        dimension_name=dimension, dimension_business_name=_label(table_id, dimension) if dimension else None,
        aggregates=aggregates or [], labels=[str(x) for x in (labels or [])],
        synonyms=_glossary_words(tenant_id, table_id, cols),
    ))


def _refresh_searchable_text(fact_id: str, current: Optional[str], new: str) -> None:
    """an "unchanged" fact (same VALUES) still gets its
    descriptor updated when the descriptor itself changed (new wording,
    a newly confirmed synonym, a reviewed business name). Neither
    source_hash nor updated_at moves -- the values did not change; the
    embedding pass re-embeds because it keys on the text."""
    if current != new:
        database.execute("UPDATE intelligence_fact SET searchable_text = :st WHERE fact_id = :id",
                         {"st": new, "id": fact_id})


def _existing_analytical_facts(tenant_id: str, table_id: str) -> Dict[str, Dict[str, Any]]:
    rows = database.fetch_all(
        "SELECT fact_id, fact_key, source_hash, is_reviewed, active_flag, computed_at, searchable_text FROM intelligence_fact "
        "WHERE tenant_id = :tid AND fact_type = :ft AND fact_key LIKE :prefix",
        {"tid": tenant_id, "ft": ANALYTICAL_FACT_TYPE, "prefix": f"analytical:{table_id}:%"},
    )
    return {r["fact_key"]: r for r in rows}


def get_analytical_fact(tenant_id: str, table_id: str, dimension_column: str,
                        measure_column: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """the one public lookup bind_reference_analyses.py
    needs -- does an Analytical Fact for this exact (table, dimension,
    measure) triple already exist? Job 3a is the only writer of
    these facts; this function never creates or changes one, only finds
    it by the same stable key Job 3a itself uses (_analytical_fact_key()),
    so the binder never has to know that key's shape. Returns None if Job
    3a hasn't produced this combination (not run yet, or the column isn't
    currently eligible as a dimension/measure) -- the caller reports that
    as a gap, it never triggers Job 3a itself (principle: a new
    consumer plugs into the existing pool, it doesn't add an execution
    path)."""
    key = _analytical_fact_key(table_id, dimension_column, measure_column)
    row = database.fetch_one(
        "SELECT fact_id, is_reviewed, active_flag, reference_analysis_id FROM intelligence_fact "
        "WHERE tenant_id = :tid AND fact_type = :ft AND fact_key = :key",
        {"tid": tenant_id, "ft": ANALYTICAL_FACT_TYPE, "key": key})
    return row


def _is_rejected(row: Optional[Dict[str, Any]]) -> bool:
    """Rejected = reviewed AND deactivated (same shape as metrics.reject_
    metric()). Rejection is remembered: a rejected combination is never
    recomputed or resurrected as pending on a later run."""
    return bool(row and row["is_reviewed"] and not row["active_flag"])


def _upsert_analytical_fact(tenant_id: str, existing: Optional[Dict[str, Any]], fact_key: str, subtype: str,
                            fact_text: str, fact_value: Any, searchable_text: str, source_hash: str,
                            sources: List[Dict[str, Optional[str]]]) -> str:
    """
    Keyed on fact_key, NOT on _upsert_fact()'s
    first-source lookup. New facts are inserted is_reviewed=FALSE -- the
    schema's own comment on is_reviewed always said Analytical Facts would
    override the TRUE default. An UPDATE deliberately does NOT touch
    is_reviewed/active_flag: the review question is "is this combination
    worth keeping," not "are these numbers right" (they're deterministic),
    so an approved combination stays approved as its values refresh.
    Insert + its source rows run in ONE transaction -- a fact with no
    intelligence_fact_source rows would be unreachable by every
    connection-scoped query in this project (and uncleanable by
    reset_metadata.py).
    """
    from sqlalchemy import text as sqltext
    now = datetime.now(timezone.utc)
    if existing and existing["source_hash"] == source_hash:
        _refresh_computed_at(existing, now)  # the GROUP BY just re-ran -- verified now
        _refresh_searchable_text(existing["fact_id"], existing.get("searchable_text"), searchable_text)
        return "unchanged"
    if existing:
        database.execute(
            "UPDATE intelligence_fact SET fact_text = :text, fact_value = :val, searchable_text = :st, "
            "source_hash = :sh, computed_at = :now, updated_at = :now WHERE fact_id = :id",
            {"text": fact_text, "val": json.dumps(fact_value), "st": searchable_text, "sh": source_hash,
             "now": now, "id": existing["fact_id"]},
        )
        return "updated"

    fact_id = f"fact_{uuid.uuid4().hex[:12]}"
    with database.get_session() as conn:
        conn.execute(sqltext(
            "INSERT INTO intelligence_fact (fact_id, tenant_id, fact_type, fact_subtype, fact_key, fact_text, fact_value, "
            "searchable_text, source_hash, computed_at, is_reviewed, active_flag, created_at, updated_at) "
            "VALUES (:id, :tid, :ft, :fst, :key, :text, :val, :st, :sh, :now, FALSE, TRUE, :now, :now)"),
            {"id": fact_id, "tid": tenant_id, "ft": ANALYTICAL_FACT_TYPE, "fst": subtype, "key": fact_key,
             "text": fact_text, "val": json.dumps(fact_value), "st": searchable_text, "sh": source_hash, "now": now},
        )
        for src in sources:
            conn.execute(sqltext(
                "INSERT INTO intelligence_fact_source (fact_source_id, fact_id, connection_id, table_id, column_name, role) "
                "VALUES (:id, :fid, :cid, :tid, :col, :role)"),
                {"id": f"factsrc_{uuid.uuid4().hex[:12]}", "fid": fact_id, "cid": src["connection_id"],
                 "tid": src["table_id"], "col": src["column_name"], "role": src["role"]},
            )
    return "created"


def _scope_removes_rows(conn, table_id: str, table_name: str, qualified: str, dialect: str,
                        scope: Dict[str, Any]) -> bool:
    """does the signed-off scope leave out any row? One COUNT each way; on any doubt, True (apply)."""
    from sqlalchemy import bindparam, text as sqltext
    import source
    try:
        total = conn.execute(sqltext(f"SELECT COUNT(*) FROM {qualified}")).scalar()
        if scope["kind"] == "current":
            import business_rules
            where, params, expanding = business_rules._compile_conditions(table_id, scope["conditions"], engine=dialect)
            stmt = sqltext(f"SELECT COUNT(*) FROM {qualified} WHERE {where}")
            if expanding:
                stmt = stmt.bindparams(*[bindparam(n, expanding=True) for n in expanding])
            kept = conn.execute(stmt, params).scalar()
        else:
            kept = conn.execute(sqltext(f"SELECT COUNT(DISTINCT {source.quote_identifier(scope['key'], dialect)}) "
                                        f"FROM {qualified}")).scalar()
        return int(kept) < int(total)
    except Exception:  # noqa: BLE001
        logger.warning("analytical facts: could not size the rule on %s", table_name, exc_info=True)
        conn.rollback()
        return True


def _scope_note(scope: Optional[Dict[str, Any]], table_has_scope: bool, total_rows: int) -> str:
    """what rows a fact covers, said in the fact -- only on a table with a signed-off scope."""
    if scope and scope["kind"] == "current":
        import business_rules
        return f"current rows only ({scope['name']}: {business_rules.describe_conditions(scope['conditions'])})"
    if scope and scope["kind"] == "latest":
        return f"latest row per {scope['key']} (by {scope['order_by']}) only"
    return f"all {total_rows:,} rows, including past rows" if table_has_scope else ""


def _write_grouped_facts(tenant_id: str, connection_row: Dict[str, Any], table_id: str, table_name: str, dname: str,
                         live_measures: List[str], count_rejected: bool, rows: List[Any], existing: Dict[str, Any],
                         counts: Dict[str, Any], key_suffix: str, scope: Optional[Dict[str, Any]], table_has_scope: bool,
                         labels: Dict[str, str], measure_aggs: Optional[Dict[str, List[str]]] = None,
                         comment: Optional[str] = None) -> None:
    """One grouping's count fact and measure facts, for all rows or for a signed-off scope; a code
    is shown with its confirmed meaning."""
    import consultant

    def _shown(g):
        return f"{g['value']} ({g['label']})" if g.get("label") else g["value"]

    # without the consultant's confirmed labels, the database comment's labels -- checked against
    # this grouping's own values
    import evidence_description
    import fact_evidence
    from_comment = {} if labels else fact_evidence.comment_labels(comment, [r["dim_value"] for r in rows])
    groups = []
    for r in rows:
        v = NULL_GROUP_LABEL if r["dim_value"] is None else str(r["dim_value"])
        g = {"value": v, "row_count": int(r["row_count"])}
        if r["dim_value"] is not None and labels.get(consultant.code_key(v)):
            g["label"] = labels[consultant.code_key(v)]
        elif r["dim_value"] is not None and from_comment.get(evidence_description.code_key(v)):
            g["label"] = from_comment[evidence_description.code_key(v)]
        groups.append(g)
    total_rows = sum(g["row_count"] for g in groups)
    note = _scope_note(scope, table_has_scope, total_rows)
    tail = f" -- {note}" if note else ""
    dim_src = {"connection_id": connection_row["connection_id"], "table_id": table_id,
               "column_name": dname, "role": "grouping_key"}
    shown_labels = [_shown(g) for g in groups]

    if not count_rejected:
        count_key = _analytical_fact_key(table_id, dname, None) + key_suffix
        text = (f"Row count of {table_name} by {dname}{tail}: "
                + "; ".join(f"{_shown(g)} = {g['row_count']:,}" for g in groups)
                + f" ({len(groups)} groups, {total_rows:,} rows total).")
        value = {"table": table_name, "dimension": dname, "measure": None, "aggregates": ["count"], "groups": groups}
        if note:
            value["scope"] = note
        st = _descriptor(tenant_id, table_id, table_name, ANALYTICAL_FACT_TYPE, SUBTYPE_GROUP_COUNT,
                         dimension=dname, labels=shown_labels, aggregates=["count"]) + (f" {note}" if note else "")
        counts[_upsert_analytical_fact(
            tenant_id, existing.get(count_key), count_key, SUBTYPE_GROUP_COUNT, text, value, st,
            _compute_source_hash(count_key, groups, *([note] if note else [])), [dim_src])] += 1

    for i, mname in enumerate(live_measures):
        key = _analytical_fact_key(table_id, dname, mname) + key_suffix
        aggs = (measure_aggs or {}).get(mname) or ["count", "sum", "avg", "min", "max"]
        with_sum = "sum" in aggs          # a rate or a price never gets a total
        mgroups = [{**{k: g[k] for k in g}, "count": int(r[f"m{i}_count"]),
                    **({"sum": _num(r[f"m{i}_sum"])} if with_sum else {}),
                    "avg": _num(r[f"m{i}_avg"]), "min": _num(r[f"m{i}_min"]), "max": _num(r[f"m{i}_max"])}
                   for g, r in zip(groups, rows)]
        text = (f"{mname} in {table_name} by {dname}{tail}: "
                + "; ".join(f"{_shown(g)}: " + (f"total {_fmt(g['sum'])}, " if with_sum else "")
                            + f"average {_fmt(g['avg'])}, min {_fmt(g['min'])}, max {_fmt(g['max'])} "
                            f"({g['count']:,} non-null of {g['row_count']:,} rows)"
                            for g in mgroups) + ".")
        value = {"table": table_name, "dimension": dname, "measure": mname,
                 "aggregates": list(aggs), "groups": mgroups}
        if note:
            value["scope"] = note
        st = _descriptor(tenant_id, table_id, table_name, ANALYTICAL_FACT_TYPE, SUBTYPE_GROUP_AGGREGATE,
                         column=mname, dimension=dname, labels=shown_labels,
                         aggregates=list(aggs)) + (f" {note}" if note else "")
        counts[_upsert_analytical_fact(
            tenant_id, existing.get(key), key, SUBTYPE_GROUP_AGGREGATE, text, value, st,
            _compute_source_hash(key, mgroups, *([note] if note else [])),
            [dim_src, {"connection_id": connection_row["connection_id"], "table_id": table_id,
                       "column_name": mname, "role": "measure"}])] += 1


def extract_analytical_facts_for_table(tenant_id: str, connection_row: Dict[str, Any], table_row: Dict[str, Any],
                                       confirm_large: bool = False) -> Dict[str, Any]:
    """
    every Analytical Fact candidate for one table.

    Reads from the LIVE SOURCE -- the same place profiling.profile_table()
    (the path profiling.py's CLI and the /profiling page use for a SOURCE
    connection) reads from, so a Profile Fact and an Analytical Fact about
    the same table describe the same data.

    Defense in depth: a GROUP BY that returns more groups than the
    dimension's threshold (+1 for a NULL group) is DISCARDED, not stored --
    the data changed since profiling and this is no longer a bounded,
    low-cardinality enumeration. The governance ceiling
    MAX_LOW_CARDINALITY_THRESHOLD) is enforced on what actually gets
    stored, not just on what profiling saw earlier.

    Per-dimension resilience: one grouping key's query failing never
    blocks another's (same posture as profiling.py's per-column loop).
    Facts whose combination is no longer a candidate at all (column lost
    ai_eligible, stopped being low-cardinality, etc.) are RETIRED
    (deleted) unless rejected -- rejections are kept as memory. A
    dimension whose query merely FAILED this run is not retired; failure
    is not evidence the combination became invalid.
    """
    import source

    table_id, table_name = table_row["table_id"], table_row["table_name"]
    counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped_rejected": 0, "retired": 0,
              "dimensions_failed": 0, "dimensions_over_threshold": 0}
    cand = build_analytical_candidates(tenant_id, connection_row, table_row)
    existing = _existing_analytical_facts(tenant_id, table_id)

    # the signed-off scope of this table's rows and the confirmed code labels. Not on the paid
    # platforms' driver path -- those keep the all-rows facts only.
    plat_check = _platform_source(connection_row) if cand["dimensions"] else None
    scope = (scope_rule_for_table(tenant_id, connection_row["connection_id"], table_id, table_name)
             if cand["dimensions"] and plat_check is None else None)
    labels = confirmed_code_labels(tenant_id, connection_row["connection_id"], table_name) if cand["dimensions"] else {}
    comments = {r["column_name"]: r["source_comment"] for r in database.fetch_all(
        "SELECT column_name, source_comment FROM column_metadata WHERE table_id = :t AND source_comment IS NOT NULL",
        {"t": table_id})}
    suffix = {"current": ":current", "latest": ":latest"}.get((scope or {}).get("kind"), "")

    candidate_keys = set()
    for dim in cand["dimensions"]:
        keys = [] if dim.get("all_unique") else [_analytical_fact_key(table_id, dim["column_name"], None)]
        keys += [_analytical_fact_key(table_id, dim["column_name"], m["column_name"])
                 for m in cand["measures"] if m["column_name"] != dim["column_name"]]
        candidate_keys.update(keys)
        if scope:
            candidate_keys.update(k + suffix for k in keys)

    if cand["dimensions"]:
        src = source.build_source_connection(connection_row)
        # on a paid platform each GROUP BY reads the whole table -- refused when large unless
        # confirmed, BEFORE anything runs or is retired; and run through the platform's own driver
        plat = _platform_source(connection_row)
        if plat is not None:
            from engines import cost_guard
            try:
                cost_guard.check_full_scan(src, table_name, confirm_large, what=f"Analytical facts on '{table_name}'")
            except cost_guard.CostGuardRefused as exc:
                return dict(counts, refused=str(exc))
        qualified = source.qualified_table_name(src, table_name)
        engine = source.open_engine(src)
        from sqlalchemy import text as sqltext
        try:
            with engine.connect() as conn:
                if scope and not _scope_removes_rows(conn, table_id, table_name, qualified, src.dialect, scope):
                    # a signed-off rule that keeps EVERY row would only repeat the all-rows numbers
                    # under a second label (and call the rest "past rows") -- not applied; the rule itself is unchanged
                    counts["scope_keeps_every_row"] = scope.get("name") or f"latest row per {scope.get('key')}"
                    scope, suffix = None, ""
                    candidate_keys = {k for k in candidate_keys if not k.endswith((":current", ":latest"))}
                for dim in cand["dimensions"]:
                    dname = dim["column_name"]
                    count_key = _analytical_fact_key(table_id, dname, None)
                    live_measures = [
                        m["column_name"] for m in cand["measures"]
                        if m["column_name"] != dname
                        and not _is_rejected(existing.get(_analytical_fact_key(table_id, dname, m["column_name"])))
                    ]
                    rejected_here = sum(
                        1 for m in cand["measures"] if m["column_name"] != dname
                        and _is_rejected(existing.get(_analytical_fact_key(table_id, dname, m["column_name"])))
                    )
                    count_rejected = _is_rejected(existing.get(count_key))
                    counts["skipped_rejected"] += rejected_here + (1 if count_rejected else 0)
                    # all-unique label -> measures only, no count fact
                    # (treated like a rejected count so nothing below writes one).
                    count_rejected = count_rejected or bool(dim.get("all_unique"))
                    if count_rejected and not live_measures:
                        continue  # nothing left to compute for this grouping key
                    runs = [("", None, None)]
                    if scope:
                        runs.append((suffix, scope, None))
                    for key_suffix, sc, _ in runs:
                        where, params, expanding, latest = None, {}, [], None
                        if sc and sc["kind"] == "current":
                            import business_rules
                            try:
                                where, params, expanding = business_rules._compile_conditions(
                                    table_id, sc["conditions"], engine=src.dialect)
                            except Exception:  # noqa: BLE001 -- a rule that no longer compiles: no scoped facts
                                logger.warning("analytical facts: the rule %r on %s no longer compiles", sc.get("name"),
                                               table_name, exc_info=True)
                                counts["dimensions_failed"] += 1
                                continue
                        elif sc and sc["kind"] == "latest":
                            latest = {"key": sc["key"], "order_by": sc["order_by"]}
                        group_sql = _build_group_sql(dname, live_measures, src.dialect, qualified, where=where, latest=latest)
                        try:
                            if plat is not None:
                                cols, raw = source._rows(conn, group_sql)
                                rows = [dict(zip([str(c).lower() for c in cols], r)) for r in raw]
                            else:
                                from sqlalchemy import bindparam
                                stmt = sqltext(group_sql)
                                if expanding:
                                    stmt = stmt.bindparams(*[bindparam(n, expanding=True) for n in expanding])
                                rows = conn.execute(stmt, params).mappings().all()
                        except Exception:
                            logger.warning("analytical facts: GROUP BY %s on %s failed", dname, table_name, exc_info=True)
                            if plat is None:
                                conn.rollback()
                            counts["dimensions_failed"] += 1
                            continue
                        if len(rows) > dim["threshold"] + 1:
                            counts["dimensions_over_threshold"] += 1
                            continue
                        _write_grouped_facts(tenant_id, connection_row, table_id, table_name, dname, live_measures,
                                             count_rejected, rows, existing, counts, key_suffix, sc, bool(scope),
                                             labels.get(dname.lower()) or {},
                                             measure_aggs={m["column_name"]: m.get("aggregates") for m in cand["measures"]},
                                             comment=comments.get(dname))
        finally:
            engine.dispose()

    for key, row in existing.items():
        if key not in candidate_keys and not _is_rejected(row):
            database.execute("DELETE FROM intelligence_fact WHERE fact_id = :id", {"id": row["fact_id"]})
            counts["retired"] += 1

    counts["dimensions"] = [d["column_name"] for d in cand["dimensions"]]
    counts["measures"] = [m["column_name"] for m in cand["measures"]]
    counts["excluded"] = cand["excluded"]
    return counts


def extract_analytical_facts(tenant_id: str, connection_id: str, confirm_large: bool = False) -> Dict[str, Any]:
    """
    Job 3a entry point for one connection.

    Gates, each checked here, not assumed from an earlier step:
    - governance.require_active_connection() (shared choke point).
    - governance.sample_data_allowed(): an Analytical Fact's group labels
      ARE literal column values (every status, every country) -- the same
      exposure as profiling.py's distinct_values capture, so
      the same tenant consent gates it. Without consent, Job 3a does
      nothing and says so; it never produces a "labels redacted" variant.
    - Table-level and per-column ai_eligible (build_analytical_candidates).
    """
    conn_row = governance.require_active_connection(connection_id, tenant_id)
    if not governance.sample_data_allowed(tenant_id):
        return {"tables_processed": 0, "blocked": "sample_data_consent is FALSE for this tenant -- Analytical Facts "
                "expose literal group values (same gate as distinct_values capture, DECISIONS.md #114/#170)."}
    totals = {"tables_processed": 0, "facts_created": 0, "facts_updated": 0, "facts_unchanged": 0,
              "facts_skipped_rejected": 0, "facts_retired": 0, "dimensions_failed": 0, "dimensions_over_threshold": 0,
              "refused": [], "warnings": []}
    per_table = {}
    for t in fetch_eligible_tables(tenant_id, connection_id):
        table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": t["table_id"]})
        r = extract_analytical_facts_for_table(tenant_id, conn_row, table_row, confirm_large=confirm_large)
        per_table[t["table_name"]] = r
        if r.get("refused"):
            totals["refused"].append(r["refused"])
        totals["tables_processed"] += 1
        totals["facts_created"] += r["created"]
        totals["facts_updated"] += r["updated"]
        totals["facts_unchanged"] += r["unchanged"]
        totals["facts_skipped_rejected"] += r["skipped_rejected"]
        totals["facts_retired"] += r["retired"]
        totals["dimensions_failed"] += r["dimensions_failed"]
        totals["dimensions_over_threshold"] += r["dimensions_over_threshold"]
        if r["dimensions_failed"]:  # said in the result, not only in the server log
            totals["warnings"].append(f"{r['dimensions_failed']} grouping(s) on '{t['table_name']}' could not be computed "
                                      "-- the technical details are in the server log.")
    totals["pending_review"] = len(list_pending_analytical_facts(tenant_id, connection_id))
    totals["per_table"] = per_table
    return totals


# ---------------------------------------------------------------------------
# Job 3a review -- "is this precomputed combination worth keeping"
# ---------------------------------------------------------------------------
def list_pending_analytical_facts(tenant_id: str, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Unreviewed Analytical Facts, one row per fact (joined on the
    grouping_key source ONLY -- joining all sources would duplicate every
    group_aggregate fact, which has two)."""
    return database.fetch_all(
        """
        SELECT f.fact_id, f.fact_subtype, f.fact_text, f.computed_at, s.connection_id, s.table_id,
               t.table_name, s.column_name AS dimension,
               (SELECT m.column_name FROM intelligence_fact_source m WHERE m.fact_id = f.fact_id AND m.role = 'measure') AS measure
        FROM intelligence_fact f
        JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'grouping_key'
        JOIN table_metadata t ON t.table_id = s.table_id
        WHERE f.tenant_id = :tid AND f.fact_type = 'analytical' AND f.is_reviewed = FALSE AND f.active_flag = TRUE
          AND (CAST(:cid AS TEXT) IS NULL OR s.connection_id = :cid)
        ORDER BY t.table_name, s.column_name, measure NULLS FIRST
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def _review_analytical_fact(fact_id: str, tenant_id: str, approve: bool, reviewed_by: Optional[str]) -> bool:
    """Returns False (no-op) if the fact doesn't exist, isn't this
    tenant's, or isn't an Analytical Fact -- a Profile Fact can never be
    rejected through this path by passing its id."""
    row = database.fetch_one(
        "SELECT f.fact_id, s.table_id, s.column_name FROM intelligence_fact f "
        "JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'grouping_key' "
        "WHERE f.fact_id = :id AND f.tenant_id = :tid AND f.fact_type = 'analytical'",
        {"id": fact_id, "tid": tenant_id},
    )
    if not row:
        return False
    database.execute(
        "UPDATE intelligence_fact SET is_reviewed = TRUE, active_flag = :active, reviewed_by = :by, "
        "reviewed_at = now(), updated_at = now() WHERE fact_id = :id AND tenant_id = :tid",
        {"active": approve, "by": reviewed_by, "id": fact_id, "tid": tenant_id},
    )
    audit.log_event(tenant_id, "analytical_fact_confirmed" if approve else "analytical_fact_rejected",
                    reviewed_by or "unknown", table_id=row["table_id"], column_name=row["column_name"],
                    details=fact_id)
    return True


def confirm_analytical_fact(fact_id: str, tenant_id: str, reviewed_by: Optional[str] = None) -> bool:
    return _review_analytical_fact(fact_id, tenant_id, True, reviewed_by)


def reject_analytical_fact(fact_id: str, tenant_id: str, reviewed_by: Optional[str] = None) -> bool:
    return _review_analytical_fact(fact_id, tenant_id, False, reviewed_by)


def confirm_all_pending_analytical_facts(tenant_id: str, connection_id: Optional[str] = None,
                                         reviewed_by: Optional[str] = None) -> int:
    """Bulk approve -- loops the real confirm function (never a raw bulk
    UPDATE) so every approval gets its own audit row, same choice
    made for glossary/rules/metrics auto-approval."""
    n = 0
    for f in list_pending_analytical_facts(tenant_id, connection_id):
        n += confirm_analytical_fact(f["fact_id"], tenant_id, reviewed_by)
    return n


# =============================================================================
# Job 2 -- Metric-Value Facts (Job 2, built by)
# =============================================================================
METRIC_VALUE_FACT_TYPE = "metric_value"


class MetricExpressionError(ValueError):
    """A confirmed metric's sql_expression can't be safely computed."""


def _parse_and_check_aggregate_expr(sql_expression: str, dialect: str):
    """the parse-and-structural-check core shared by
    build_metric_sql() (single table) and build_joined_metric_sql() (Job 3b,
    one join) -- both must reject the same shapes the same way, so this is
    the one place that logic lives, not two copies that could drift.
    Returns (expr, sg_dialect); raises MetricExpressionError."""
    import sqlglot
    from sqlglot import exp
    import layer5_execution

    sg_dialect = layer5_execution._to_sqlglot_dialect(dialect) or "postgres"
    if not sql_expression or not sql_expression.strip():
        raise MetricExpressionError("metric has no sql_expression")
    try:
        statements = [st for st in sqlglot.parse(f"SELECT {sql_expression}", read=sg_dialect) if st is not None]
    except Exception as exc:
        raise MetricExpressionError(f"could not parse sql_expression: {exc}") from exc
    if (len(statements) != 1 or not isinstance(statements[0], exp.Select) or len(statements[0].expressions) != 1
            or any(v for k, v in statements[0].args.items() if k != "expressions")):
        raise MetricExpressionError("sql_expression must be a single aggregate expression like SUM(amount) -- no FROM/WHERE/GROUP BY, no second statement")
    expr = statements[0].expressions[0]
    if isinstance(expr, exp.Alias):
        expr = expr.this
    if any(True for _ in expr.find_all(exp.Select, exp.Subquery)):
        raise MetricExpressionError("sql_expression may not contain a subquery")
    if any(True for _ in expr.find_all(exp.Window)):
        raise MetricExpressionError("window functions (OVER ...) return one row per source value, not a single metric value")
    if not any(True for _ in expr.find_all(exp.AggFunc)):
        raise MetricExpressionError("sql_expression must contain an aggregate function (SUM, AVG, COUNT, MIN, MAX...)")
    bare = [c.name for c in expr.find_all(exp.Column) if c.find_ancestor(exp.AggFunc) is None]
    if bare:
        raise MetricExpressionError(f"column(s) outside an aggregate would not produce a single value: {', '.join(sorted(set(bare)))}")
    return expr, sg_dialect


def build_metric_sql(sql_expression: str, table_name: str, dialect: str,
                     latest_per: Optional[Dict[str, str]] = None) -> Tuple[str, List[str]]:
    """
    turn a metric's sql_expression (a bare aggregate like
    `SUM(amount)` -- the shape the Metrics page asks for) into one bounded,
    single-scalar query, WITHOUT ever pasting the text into a SQL string.

    The expression is parsed ON ITS OWN as an expression (not a statement),
    checked structurally (_parse_and_check_aggregate_expr, shared with
    build_joined_metric_sql), and then the query is COMPOSED as a
    syntax tree (`SELECT <expr> AS metric_value FROM <table>`). So a
    malicious or malformed expression like `SUM(x) FROM other` /
    `1; DROP ...` / `(SELECT ...)` can't smuggle in a second table, a
    WHERE, a second statement or a subquery -- it fails to parse as a lone
    expression, or fails a check. The composed SQL is then ALSO run through
    explorer_validators.validate_select_sql() -- the same validator Layer 5
    uses -- as defense in depth.

    Returns (sql, referenced_column_names).
    """
    from sqlglot import exp
    import explorer_validators

    expr, sg_dialect = _parse_and_check_aggregate_expr(sql_expression, dialect)
    columns = list(expr.find_all(exp.Column))

    if latest_per:
        # only the LATEST row per key -- composed as a syntax tree like the rest: a derived table
        # over the SAME table (so the validator still sees exactly one table), ROW_NUMBER() by the key, newest first.
        key, order_by = str(latest_per.get("key") or ""), str(latest_per.get("order_by") or "")
        if not (_IDENT.match(key) and _IDENT.match(order_by)):
            raise MetricExpressionError("latest_per needs a plain key column and a plain order column")
        window = exp.Window(this=exp.RowNumber(), partition_by=[exp.column(key)],
                            order=exp.Order(expressions=[exp.Ordered(this=exp.column(order_by), desc=True)]))
        inner = exp.select(exp.Star(), exp.alias_(window, "byod_rn")).from_(exp.to_table(table_name))
        query = (exp.select(exp.alias_(expr.copy(), "metric_value"))
                 .from_(exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("latest_rows"))))
                 .where(exp.EQ(this=exp.column("byod_rn"), expression=exp.Literal.number(1))))
        columns = columns + [exp.column(key), exp.column(order_by)]
    else:
        query = exp.select(exp.alias_(expr.copy(), "metric_value")).from_(exp.to_table(table_name))
    sql = query.sql(dialect=sg_dialect)
    explorer_validators.validate_select_sql(query.sql(dialect="duckdb"), table_name)  # same validator as Layer 5
    return sql, sorted({c.name for c in columns if c.name})


def build_joined_metric_sql(sql_expression: str, source_table: str, source_alias: str,
                            target_table: str, target_alias: str, source_join_column: str,
                            target_join_column: str, dialect: str) -> Tuple[str, List[str], List[str]]:
    """
    Job 3b, minimal viable cross-table metric: exactly
    ONE join, composed as a syntax tree the same anti-injection way
    build_metric_sql() composes a single table, across a relationship the
    CALLER already confirmed exists (never inferred here) -- callers pass
    the join columns from a table_relationship_metadata row that is
    `is_reviewed = TRUE`.

    Every column reference in `sql_expression` must be qualified with
    `source_alias` or `target_alias` (a bare, unqualified column is
    rejected -- ambiguous once two tables are in scope). The composed
    join's ON condition uses exactly `source_join_column`/
    `target_join_column`, from the confirmed relationship, never text
    parsed out of the expression itself.

    THE aggregation-safety rule (not a guess): by this
    codebase's own convention (relationships.py), a relationship's
    `source_table`/`source_column` is always the table that HOLDS the
    foreign key (the "child" / "many" side); `target_table`/
    `target_column` is the referenced ("parent" / "one") side. Joining
    child -> parent preserves exactly one output row per child row (a
    scalar FK matches at most one parent), so aggregating a CHILD-side
    column is always safe. Aggregating a PARENT-side column with SUM, AVG
    or COUNT is NOT safe in general -- if more than one child row shares
    the same parent, that parent's value is counted once per matching
    child, silently inflating a SUM or shifting an AVG. This holds
    regardless of the relationship's stored `cardinality` field, which
    `relationships.py` currently writes as an unverified default ("N:1"
    for every suggestion, human-corrected only if someone edits it) -- not
    something to trust for a correctness guarantee. MIN and MAX are the
    one exception: duplicating a value never changes its minimum or
    maximum, so `MIN(joined.order_date)` / `MAX(joined.total_amount)` are
    safe no matter how many child rows share that parent. So: a
    `target_alias`-qualified column may appear either inside MIN/MAX, or
    not at all -- a bare target column (no GROUP BY exists in this
    expression grammar) or one inside SUM/AVG/COUNT/any other aggregate is
    refused. A metric needing a non-MIN/MAX aggregate of the parent side
    should be authored the other direction (the parent's own table as
    `source_table`, if it holds a matching FK back) or waits on a future
    relationship known to be genuinely 1:1.

    A SEPARATE, narrower validator than build_metric_sql()'s
    (explorer_validators.validate_select_sql only ever allows one table) --
    re-checks table count, join count, and the join condition
    independently of how this function itself composed the query, same
    "verify what you built, don't just trust it" posture established.

    Returns (sql, source_side_columns, target_side_columns).
    """
    from sqlglot import exp
    import layer5_execution

    if source_alias == target_alias:
        raise MetricExpressionError("source_alias and target_alias must differ")
    expr, sg_dialect = _parse_and_check_aggregate_expr(sql_expression, dialect)
    columns = list(expr.find_all(exp.Column))
    aliases = {source_alias.lower(), target_alias.lower()}
    unqualified = [c.name for c in columns if not c.table]
    if unqualified:
        raise MetricExpressionError(f"column(s) must be qualified with '{source_alias}.' or '{target_alias}.' "
                                    f"once two tables are joined: {', '.join(sorted(set(unqualified)))}")
    unknown = [f"{c.table}.{c.name}" for c in columns if c.table.lower() not in aliases]
    if unknown:
        raise MetricExpressionError(f"column(s) qualified with an unrecognized alias: {', '.join(sorted(set(unknown)))}")
    aggregated_target = []
    for c in columns:
        if c.table.lower() != target_alias.lower():
            continue
        agg = c.find_ancestor(exp.AggFunc)
        if agg is None:
            continue  # caught separately below (a bare column with no GROUP BY)
        # MIN/MAX of a duplicated value is still correct
        # duplicating a parent row's value across matching child rows never
        # changes its minimum or maximum. SUM/AVG/COUNT are the genuinely
        # unsafe ones (a duplicated value inflates a sum, skews an average,
        # over-counts). So only MIN/MAX may touch the target ('parent') side;
        # anything else on that side is refused.
        if not isinstance(agg, (exp.Min, exp.Max)):
            aggregated_target.append(f"{c.table}.{c.name} (inside {type(agg).__name__.upper()})")
    if aggregated_target:
        raise MetricExpressionError(
            f"{', '.join(sorted(set(aggregated_target)))}: on the referenced ('{target_alias}') side of the join -- "
            f"SUM/AVG/COUNT of it could double-count if more than one '{source_alias}' row shares the same "
            f"'{target_alias}' row (MIN/MAX would be safe -- duplication never changes a minimum or maximum -- "
            f"but this isn't one). Only '{source_alias}'-side columns may otherwise be aggregated in a joined metric.")

    join_on = exp.condition(f"{source_alias}.{source_join_column} = {target_alias}.{target_join_column}")
    query = (exp.select(exp.alias_(expr.copy(), "metric_value"))
            .from_(exp.alias_(exp.to_table(source_table), source_alias))
            .join(exp.alias_(exp.to_table(target_table), target_alias), on=join_on, join_type="inner"))
    sql = query.sql(dialect=sg_dialect)
    _validate_joined_select(query.sql(dialect="duckdb"), source_table, target_table,
                            source_alias, target_alias, source_join_column, target_join_column)
    source_cols = sorted({c.name for c in columns if c.table.lower() == source_alias.lower()})
    target_cols = sorted({c.name for c in columns if c.table.lower() == target_alias.lower()})
    return sql, source_cols, target_cols


def _validate_joined_select(sql: str, source_table: str, target_table: str, source_alias: str, target_alias: str,
                            source_join_column: str, target_join_column: str) -> None:
    """deliberately NOT explorer_validators.validate_select_sql()
    -- that validator hard-refuses more than one table, by design, for
    Layer 5 and the Data Explorer's single-table boundary (untouched by this
    entry). This is a separate, narrower check for exactly this one
    two-table, one-join shape, re-verifying what build_joined_metric_sql()
    just composed rather than trusting it blindly."""
    import sqlglot
    from sqlglot import exp

    statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise MetricExpressionError("joined metric must compose to exactly one SELECT")
    stmt = statements[0]
    if list(stmt.find_all(exp.Anonymous)):
        raise MetricExpressionError("joined metric may not use non-standard functions")
    tables = {t.name.lower() for t in stmt.find_all(exp.Table) if t.name}
    if tables != {source_table.lower(), target_table.lower()}:
        raise MetricExpressionError(f"joined metric must reference exactly '{source_table}' and '{target_table}' "
                                    f"(found: {sorted(tables)})")
    joins = list(stmt.find_all(exp.Join))
    if len(joins) != 1:
        raise MetricExpressionError(f"joined metric must contain exactly one JOIN (found {len(joins)})")
    on = joins[0].args.get("on")
    on_sql = on.sql(dialect="duckdb").lower() if on is not None else ""
    expected_a = f"{source_alias}.{source_join_column} = {target_alias}.{target_join_column}".lower()
    expected_b = f"{target_alias}.{target_join_column} = {source_alias}.{source_join_column}".lower()
    if on_sql not in (expected_a, expected_b):
        raise MetricExpressionError("joined metric's JOIN condition does not match the confirmed relationship's columns")


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def fetch_confirmed_metrics(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Confirmed metrics whose base table is on this connection: reviewed,
    ai_eligible, active -- exactly the set Layer 3's check_metric_match()
    can ever return (plus is_reviewed, belt and braces).

    also excludes any joined_table_id metric explicitly,
    belt and braces alongside create_metric()/confirm_metric() both already
    forcing ai_eligible = FALSE for one -- Job 2's compute path
    (_compute_metric_value -> build_metric_sql) only knows single-table
    metrics; a joined one reaching it would need build_joined_metric_sql()
    instead, not built here (schema + binding only)."""
    return database.fetch_all(
        """
        SELECT m.metric_id, m.metric_name, m.sql_expression, m.unit_of_measure, m.base_table_id, m.latest_per,
               t.table_name, t.connection_id, c.type AS connection_type
        FROM metric_metadata m
        JOIN table_metadata t ON t.table_id = m.base_table_id
        JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE m.tenant_id = :tid AND t.connection_id = :cid
          AND m.active_flag = TRUE AND m.ai_eligible = TRUE AND m.is_reviewed = TRUE
          AND m.joined_table_id IS NULL
        ORDER BY m.metric_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def _format_metric_value(value: Any, unit: Optional[str]) -> str:
    v = _num(value)
    if v is None:
        return "no value (the aggregate returned NULL)"
    return f"{_fmt(v)} {unit}".strip() if unit else _fmt(v)


class MetricExecutionError(RuntimeError):
    """The metric's definition is fine but running it failed (source down,
    credentials, timeout) -- NOT evidence the metric is invalid."""


class MetricCostRefused(MetricExecutionError):
    """the metric would read every row of a LARGE table on a paid platform, not confirmed
    treated like an execution failure: the last good value is kept (and ages), nothing is retired."""


def _guard_metric(tenant_id: str, m: Dict[str, Any], confirm_large: bool) -> None:
    """on a paid platform (and not on a landed copy), a metric reads the whole table -- refuse a large one."""
    import layer5_execution
    import source
    from engines import cost_guard
    resolved = layer5_execution.resolve_execution_connection(m["base_table_id"], tenant_id)
    if resolved["used_landed_copy"]:
        return
    src = source.build_source_connection(resolved["connection_row"])
    if not cost_guard.guarded(src.dialect):
        return
    try:
        cost_guard.check_full_scan(src, m["table_name"], confirm_large, what=f"The metric '{m['metric_name']}'")
    except cost_guard.CostGuardRefused as exc:
        raise MetricCostRefused(str(exc)) from None


def _compute_metric_value(tenant_id: str, m: Dict[str, Any], confirm_large: bool = False) -> Dict[str, Any]:
    """
    THE one path that turns a confirmed metric row
    into a value -- used by the batch job AND by Layer 5's on-demand refresh
    of a stale value, so the two can never validate differently.
    Raises MetricExpressionError for definition/governance problems (the
    caller retires any stored value) and MetricExecutionError for execution
    problems (the caller keeps the last good value).
    """
    import layer5_execution
    sql, cols = build_metric_sql(m["sql_expression"], m["table_name"], (m["connection_type"] or "").lower(),
                                 latest_per=m.get("latest_per"))
    table_ok = database.fetch_one("SELECT ai_eligible FROM governed_context_table WHERE table_id = :id", {"id": m["base_table_id"]})
    if not (table_ok and table_ok["ai_eligible"]):
        raise MetricExpressionError(f"base table '{m['table_name']}' is not AI-eligible")
    eligible = {r["column_name"] for r in fetch_eligible_columns(m["base_table_id"])}
    blocked = [c for c in cols if c not in eligible]
    if blocked:
        raise MetricExpressionError(f"references column(s) not approved for AI use: {', '.join(blocked)}")
    _guard_metric(tenant_id, m, confirm_large)
    try:
        result = layer5_execution.execute_validated_sql(m["base_table_id"], tenant_id, sql, max_rows=2)
    except Exception as exc:
        raise MetricExecutionError(str(exc)) from exc
    if result["row_count"] != 1:
        raise MetricExpressionError(f"expected exactly one row, got {result['row_count']}")
    row = result["rows"][0]
    # Snowflake returns an unquoted alias upper-cased (METRIC_VALUE)
    raw = row["metric_value"] if "metric_value" in row else next(v for k, v in row.items() if k.lower() == "metric_value")
    return {"sql": sql, "cols": cols, "raw": raw, "used_landed_copy": result["used_landed_copy"]}


def _store_metric_value(tenant_id: str, m: Dict[str, Any], connection_id: str, computed: Dict[str, Any]) -> str:
    """Insert / update / refresh-timestamp one metric's value fact. Returns
    'created' | 'updated' | 'unchanged'."""
    from sqlalchemy import text as sqltext
    key = f"metric_value:{m['metric_id']}"
    existing = database.fetch_one(
        "SELECT fact_id, source_hash, computed_at FROM intelligence_fact WHERE tenant_id = :t AND fact_key = :k",
        {"t": tenant_id, "k": key})
    value = _num(computed["raw"])
    lp = m.get("latest_per")
    # say when only each item's LATEST record counts -- otherwise the text reads as an
    # all-records average (the pay-rate fact said "AVG(rate) over employeepayhistory" for 18.19).
    scope = (f", using only each {lp['key']}'s latest record (by {lp['order_by']})" if lp else "")
    text = (f"{m['metric_name']} is {_format_metric_value(computed['raw'], m['unit_of_measure'])} "
            f"({m['sql_expression']} over {m['table_name']}{scope}).")
    fact_value = {"metric_id": m["metric_id"], "metric_name": m["metric_name"], "value": value,
                  "unit": m["unit_of_measure"], "executed_sql": computed["sql"], "used_landed_copy": computed["used_landed_copy"]}
    source_hash = _compute_source_hash(key, computed["sql"] + "|" + text, value)  # a changed wording updates too
    now = datetime.now(timezone.utc)
    if existing and existing["source_hash"] == source_hash:
        _refresh_computed_at(existing, now)  # just re-executed -- verified now
        return "unchanged"
    if existing:
        database.execute(
            "UPDATE intelligence_fact SET fact_text = :text, fact_value = :val, searchable_text = :text, source_hash = :sh, "
            "computed_at = :now, updated_at = :now WHERE fact_id = :id",
            {"text": text, "val": json.dumps(fact_value), "sh": source_hash, "now": now, "id": existing["fact_id"]})
        return "updated"
    fact_id = f"fact_{uuid.uuid4().hex[:12]}"
    with database.get_session() as conn:
        conn.execute(sqltext(
            "INSERT INTO intelligence_fact (fact_id, tenant_id, fact_type, fact_subtype, fact_key, source_metric_id, fact_text, "
            "fact_value, searchable_text, source_hash, computed_at, is_reviewed, active_flag, created_at, updated_at) "
            "VALUES (:id, :tid, :ft, :ft, :key, :mid, :text, :val, :text, :sh, :now, TRUE, TRUE, :now, :now)"),
            {"id": fact_id, "tid": tenant_id, "ft": METRIC_VALUE_FACT_TYPE, "key": key, "mid": m["metric_id"],
             "text": text, "val": json.dumps(fact_value), "sh": source_hash, "now": now})
        # One table-level source row (connection scoping, reset_metadata.py's
        # cleanup path) + one per referenced column (so the retrieval
        # time eligibility re-check covers every column the value depends on).
        for col, role in [(None, "metric_base_table")] + [(c, "metric_input") for c in computed["cols"]]:
            conn.execute(sqltext(
                "INSERT INTO intelligence_fact_source (fact_source_id, fact_id, connection_id, table_id, column_name, role) "
                "VALUES (:id, :fid, :cid, :tid, :col, :role)"),
                {"id": f"factsrc_{uuid.uuid4().hex[:12]}", "fid": fact_id, "cid": connection_id,
                 "tid": m["base_table_id"], "col": col, "role": role})
    return "created"


def _retire_metric_value(tenant_id: str, metric_id: str) -> int:
    return database.execute(
        "DELETE FROM intelligence_fact WHERE tenant_id = :t AND fact_key = :k", {"t": tenant_id, "k": f"metric_value:{metric_id}"})


def extract_metric_value_facts(tenant_id: str, connection_id: str, confirm_large: bool = False) -> Dict[str, Any]:
    """
    Job 2 entry point for one connection. For every
    confirmed metric: compose + validate its query (build_metric_sql), check
    the base table and every referenced column are AI-eligible, execute it
    through Layer 5's OWN execute_validated_sql() (same connection a live
    answer would use), and store the value as a fact_type='metric_value'
    fact. No review step (the definition was already confirmed).

    NOT embedded and NOT matched by check_fact_match(): the METRIC itself is
    already embedded and matched (metric_bypass); Layer 5 reads the value
    via get_metric_value_fact().

    Definition/governance failure -> the stored value is RETIRED. Execution
    failure (source down, credentials, timeout) -> the last good value is
    KEPT, computed_at unchanged so it keeps aging (finding 3), and the
    staleness ceiling decides whether it may still be served.
    """
    governance.require_active_connection(connection_id, tenant_id)
    counts: Dict[str, Any] = {"metrics_processed": 0, "facts_created": 0, "facts_updated": 0, "facts_unchanged": 0,
                              "facts_retired": 0, "facts_kept_after_execution_failure": 0, "failed": [],
                              "refused": []}
    live_metric_ids = set()
    for m in fetch_confirmed_metrics(tenant_id, connection_id):
        counts["metrics_processed"] += 1
        try:
            computed = _compute_metric_value(tenant_id, m, confirm_large=confirm_large)
        except MetricCostRefused as exc:      # not read -- the last good value is kept, like a failure
            counts["refused"].append(str(exc))
            if database.fetch_one("SELECT 1 FROM intelligence_fact WHERE tenant_id = :t AND fact_key = :k",
                                  {"t": tenant_id, "k": f"metric_value:{m['metric_id']}"}):
                live_metric_ids.add(m["metric_id"])
            continue
        except MetricExecutionError as exc:
            counts["failed"].append(f"{m['metric_name']}: execution failed, last value kept -- {exc}")
            if database.fetch_one("SELECT 1 FROM intelligence_fact WHERE tenant_id = :t AND fact_key = :k",
                                  {"t": tenant_id, "k": f"metric_value:{m['metric_id']}"}):
                live_metric_ids.add(m["metric_id"])  # keep it out of the stale sweep below
                counts["facts_kept_after_execution_failure"] += 1
            continue
        except Exception as exc:  # definition or governance invalid -> any stored value is invalid too
            counts["failed"].append(f"{m['metric_name']}: {exc}")
            counts["facts_retired"] += _retire_metric_value(tenant_id, m["metric_id"])
            continue
        live_metric_ids.add(m["metric_id"])
        try:
            counts["facts_" + _store_metric_value(tenant_id, m, connection_id, computed)] += 1
        except Exception as exc:  # noqa: BLE001: one value that cannot be stored never stops the others
            counts["failed"].append(f"{m['metric_name']}: its value could not be stored -- {exc}")
            logger.warning("metric %s: value %r could not be stored", m["metric_id"], computed.get("raw"), exc_info=True)

    # Retire value facts on this connection whose metric is no longer confirmed
    # (rejected / deactivated / AI-eligibility switched off / base table moved).
    stale = database.fetch_all(
        "SELECT f.fact_id FROM intelligence_fact f WHERE f.tenant_id = :t AND f.fact_type = :ft "
        "AND f.fact_id IN (SELECT fact_id FROM intelligence_fact_source WHERE connection_id = :cid) "
        "AND NOT (f.source_metric_id = ANY(:live))",
        {"t": tenant_id, "ft": METRIC_VALUE_FACT_TYPE, "cid": connection_id, "live": list(live_metric_ids) or [""]})
    for r in stale:
        database.execute("DELETE FROM intelligence_fact WHERE fact_id = :id", {"id": r["fact_id"]})
        counts["facts_retired"] += 1
    return counts


def refresh_metric_value(tenant_id: str, metric_id: str) -> Dict[str, Any]:
    """
    recompute ONE confirmed metric's value on demand
    what Layer 5 does when the stored value is past its staleness limit.
    Same validation/governance/execution path as the batch job
    (_compute_metric_value). Returns {"status": "refreshed"|"execution_failed"
    |"invalid"|"not_confirmed", "error"?: str}. "invalid" also retires the
    stored value, exactly as the batch job would.
    """
    rows = database.fetch_all(
        """
        SELECT m.metric_id, m.metric_name, m.sql_expression, m.unit_of_measure, m.base_table_id, m.latest_per,
               t.table_name, t.connection_id, c.type AS connection_type
        FROM metric_metadata m
        JOIN table_metadata t ON t.table_id = m.base_table_id
        JOIN connection_metadata c ON c.connection_id = t.connection_id AND c.active_flag = TRUE
        WHERE m.tenant_id = :tid AND m.metric_id = :mid
          AND m.active_flag = TRUE AND m.ai_eligible = TRUE AND m.is_reviewed = TRUE
        """,
        {"tid": tenant_id, "mid": metric_id},
    )
    if not rows:
        return {"status": "not_confirmed"}
    m = rows[0]
    try:
        computed = _compute_metric_value(tenant_id, m)
    except MetricExecutionError as exc:
        return {"status": "execution_failed", "error": str(exc)}
    except Exception as exc:
        _retire_metric_value(tenant_id, metric_id)
        return {"status": "invalid", "error": str(exc)}
    _store_metric_value(tenant_id, m, m["connection_id"], computed)
    return {"status": "refreshed"}


def get_metric_value_fact(tenant_id: str, metric_id: str) -> Optional[Dict[str, Any]]:
    """
    what Layer 5's metric_bypass reads. Returns the
    stored value only if, RIGHT NOW: the metric is still confirmed (active,
    reviewed, ai_eligible), its base table is still AI-eligible, and every
    column the value was computed from is still AI-eligible -- the same
    "re-check at answer time, never trust a check made at extraction time"
    applies to every other fact. None otherwise.
    """
    row = database.fetch_one(
        """
        SELECT f.fact_id, f.fact_text, f.fact_value, f.computed_at
        FROM intelligence_fact f
        JOIN metric_metadata m ON m.metric_id = f.source_metric_id
        WHERE f.tenant_id = :t AND f.fact_type = 'metric_value' AND f.source_metric_id = :mid AND f.active_flag = TRUE
          AND m.active_flag = TRUE AND m.is_reviewed = TRUE AND m.ai_eligible = TRUE
          AND NOT EXISTS (
              SELECT 1 FROM intelligence_fact_source s
              LEFT JOIN governed_context_table gct ON gct.table_id = s.table_id
              LEFT JOIN governed_context_column gcc ON gcc.table_id = s.table_id AND gcc.column_name = s.column_name
              WHERE s.fact_id = f.fact_id
                AND (gct.ai_eligible IS NOT TRUE OR (s.column_name IS NOT NULL AND gcc.ai_eligible IS NOT TRUE)))
        """,
        {"t": tenant_id, "mid": metric_id},
    )
    if row:
        row["fact_value"] = json.loads(row["fact_value"]) if row["fact_value"] else None
    return row


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Facts Layer (DECISIONS.md #136): extract Profile Facts (Job 1) or Analytical Facts (Job 3a, #170), and review Analytical Facts.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to run for every active SOURCE connection under this tenant (DECISIONS.md #161's sweep convention -- this script never got it originally, a real gap found directly by the user).")
    parser.add_argument("--job", choices=["profile", "analytical", "metric"], default="profile",
                        help="profile (default, Job 1 -- unchanged for every existing caller), analytical (Job 3a, #170), "
                             "or metric (Job 2, #174: compute every confirmed metric's current value).")
    review = parser.add_mutually_exclusive_group()
    review.add_argument("--list-pending", action="store_true", help="List Analytical Facts awaiting review instead of extracting.")
    review.add_argument("--confirm", nargs="+", metavar="FACT_ID", help="Approve these Analytical Facts.")
    review.add_argument("--reject", nargs="+", metavar="FACT_ID", help="Reject these Analytical Facts (remembered -- never recomputed).")
    review.add_argument("--confirm-all-pending", action="store_true", help="Approve every pending Analytical Fact (scoped by --connection-id if given).")
    parser.add_argument("--reviewed-by", default="cli", help="Recorded as reviewed_by and in governance_audit_log.")
    parser.add_argument("--confirm-large", action="store_true",
                        help="DECISIONS.md #362: on a paid platform (Snowflake, Databricks, Fabric), also read tables "
                             "estimated above BYOD_COST_LARGE_ROWS -- each read costs money or shared capacity.")
    return parser.parse_args(argv)


def _run_review(args) -> int:
    if args.connection_id:
        governance.require_active_connection(args.connection_id, args.tenant_id)
    if args.list_pending:
        rows = list_pending_analytical_facts(args.tenant_id, args.connection_id)
        print(json.dumps([{k: r[k] for k in ("fact_id", "table_name", "dimension", "measure", "fact_text")} for r in rows], indent=2))
        return 0
    if args.confirm_all_pending:
        n = confirm_all_pending_analytical_facts(args.tenant_id, args.connection_id, args.reviewed_by)
        print(json.dumps({"confirmed": n}, indent=2))
        return 0
    ids, approve = (args.confirm, True) if args.confirm else (args.reject, False)
    results = {fid: (confirm_analytical_fact if approve else reject_analytical_fact)(fid, args.tenant_id, args.reviewed_by) for fid in ids}
    print(json.dumps({"confirmed" if approve else "rejected": [k for k, v in results.items() if v],
                      "not_found": [k for k, v in results.items() if not v]}, indent=2))
    return 0 if all(results.values()) else 1


def main(argv=None) -> int:
    args = _parse_args(argv)
    try:
        if args.list_pending or args.confirm or args.reject or args.confirm_all_pending:
            return _run_review(args)

        extract = {"analytical": extract_analytical_facts, "metric": extract_metric_value_facts}.get(args.job, extract_profile_facts)
        if args.connection_id:
            # single-connection mode never checked
            # active_flag -- facts_layer.py was the one script
            # require_active_connection() pass missed (sweep mode was
            # already safe, via list_active_source_connections()). Checked
            # for both jobs now.
            governance.require_active_connection(args.connection_id, args.tenant_id)
            print(json.dumps(extract(args.tenant_id, args.connection_id, confirm_large=args.confirm_large),
                             indent=2, default=str))
            return 0
    except governance.ConnectionUnavailableError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 1

    # sweep every active SOURCE connection when none
    # is given -- same convention already built into description_
    # generation.py/suggest_metrics.py/suggest_glossary_terms.py/
    # suggest_business_rules.py/update_ai_layer.py/run_embeddings.py.
    # facts_layer.py was the one real script left out of that pass --
    # found directly by the user hitting exactly this gap.
    connections = governance.list_active_source_connections(args.tenant_id)
    if not connections:
        print(json.dumps({"error": f"Tenant '{args.tenant_id}' has no active SOURCE connections."}, indent=2))
        return 0
    results = {}
    grand: Dict[str, int] = {}
    for c in connections:
        result = extract(args.tenant_id, c["connection_id"], confirm_large=args.confirm_large)
        results[c["connection_id"]] = result
        for k, v in result.items():
            if isinstance(v, int) and not isinstance(v, bool):
                grand[k] = grand.get(k, 0) + v
    # a warning is said in the total AND on its own line (stderr keeps stdout JSON) -- the run log
    # shows it; before, groupings that failed were visible only in the server log while the step reported success
    warnings = [w for r in results.values() if isinstance(r, dict) for w in (r.get("warnings") or [])]
    if warnings:
        grand["warnings"] = warnings
        for w in warnings:
            print(f"WARNING: {w}", file=sys.stderr)
    print(json.dumps({"job": args.job, "swept_connections": list(results.keys()), "per_connection": results, "total": grand}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
