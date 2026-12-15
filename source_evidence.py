"""
source_evidence.py -- (Phase 2 Block 1; the design is
Tiers A + B). Before the consultant forms its understanding and asks the
business anything, read what the customer's SOURCE database already says about
itself, and keep it as EVIDENCE (never automatic truth -- the business still
confirms; authority order: confirmed answers > BI > query history > view
definitions/comments > names).

Tier A -- definitions in the database (no LLM, cheap):
  view definitions (a view's SQL is business logic already written down),
  table and column comments, CHECK constraints, unique keys, allowed values
  of enum columns.
Tier B -- query history (how people actually use the data).: FOR NOW it comes ONLY from
  the user -- the consultant-questions workbook has a "Query History" sheet where the business pastes the queries
  it runs, each with a short summary of why it was used, at the same time as it answers the consultant's
  questions (add_user_queries()). The database's own history (pg_stat_statements) is NOT read; its reader stays
  below, unused, for later. What is derived from the queries:
  which tables are used most, which tables are queried together (joins),
  which filters recur ("enddate IS NULL" = current), and a few example query
  shapes. Governance: literals are stripped before anything is stored; only
  patterns and counts are kept; it is collected only when the workspace allows
  data-level evidence (sample-data consent), read-only; the app's own queries
  (profiling, discovery -- run as the connection's user) are left out; when
  history is unavailable or off, that is recorded and reported plainly.

Readers exist per DATABASE TYPE (never per use case).
Tier A is read through the engine's QUERY PACK (engines/, query_packs/)
-- one query per kind for the whole scope -- so every engine with a pack gets
evidence: PostgreSQL and MySQL today. A query an engine cannot answer (e.g.
check constraints before MySQL 8.0.16) is reported, never silently empty. Types
without a pack record plainly that their reader is not available yet. The
PostgreSQL history reader (pg_stat_statements) stays below, unused.

Everything is stored in `source_evidence` (replaced per connection on every
collection), `column_metadata.source_comment` is filled, and each
connection's collection is written to the engagement journal with its numbers.

Usage:
    python source_evidence.py collect --tenant-id <t> [--connection-id <c>]
    python source_evidence.py show    --tenant-id <t> --connection-id <c>
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

import database
import governance

logger = logging.getLogger("byod.source_evidence")

MAX_VIEW_CHARS = 1500          # a view's SQL shown to the consultant, per view
MAX_HISTORY_STATEMENTS = 5000  # statements read from the history
MAX_EXAMPLES = 15
MAX_FILTERS = 25
MAX_JOINS = 25

# ---------------------------------------------------------------------------
# Literal stripping -- nothing from the data itself is kept from query text
# ---------------------------------------------------------------------------
_STR = re.compile(r"'(?:[^']|'')*'")
_DOLLAR = re.compile(r"\$\$.*?\$\$", re.DOTALL)
_NUM = re.compile(r"(?<![\w$.])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])")
_WS = re.compile(r"\s+")


def strip_literals(sql: str) -> str:
    """String, dollar-quoted and numeric literals -> '?'; whitespace collapsed. Parameters ($1) stay as they are."""
    s = _DOLLAR.sub("?", sql or "")
    s = _STR.sub("?", s)
    s = _NUM.sub("?", s)
    return _WS.sub(" ", s).strip()


# ---------------------------------------------------------------------------
# Query-history patterns (pure functions; tested without a database)
# ---------------------------------------------------------------------------
def tables_in(sql: str, table_names: List[str]) -> List[str]:
    """Which of these table names the statement mentions (as a whole identifier, optionally schema-qualified)."""
    low = sql.lower()
    return [t for t in table_names if re.search(r'(?<![\w"])"?' + re.escape(t.lower()) + r'"?(?![\w"])', low)]


_PRED = re.compile(
    r'(?:\b[a-z_][\w]*\.)?"?([a-z_][\w]*)"?\s*'
    r'(is\s+not\s+null|is\s+null|=\s*(?:\?|\$\d+|true|false)|<>\s*(?:\?|\$\d+)|!=\s*(?:\?|\$\d+)|'
    r'>=?\s*(?:\?|\$\d+|now\(\)|current_date)|<=?\s*(?:\?|\$\d+|now\(\)|current_date)|in\s*\()',
    re.IGNORECASE)


def filters_in(sql: str) -> List[str]:
    """Normalised filter predicates from the WHERE part: 'enddate IS NULL', 'status = ?', 'orderdate >= ?' ..."""
    m = re.search(r"\bwhere\b(.*?)(\bgroup\s+by\b|\border\s+by\b|\blimit\b|\bhaving\b|$)", sql, re.IGNORECASE | re.DOTALL)
    if not m:
        return []
    out = []
    for col, op in _PRED.findall(m.group(1)):
        op = _WS.sub(" ", op.strip().lower())
        op = re.sub(r"\$\d+", "?", op)
        op = "IN (...)" if op.startswith("in") else op.upper() if op.startswith("is") else op
        out.append(f"{col.lower()} {op}")
    return out


def history_patterns(statements: List[Tuple[str, float]], table_names: List[str]) -> Dict[str, Any]:
    """[(literal-stripped sql, calls)] -> table usage, tables used together, recurring filters, top examples."""
    usage: Counter = Counter()
    joins: Counter = Counter()
    filters: Counter = Counter()
    examples: List[Tuple[float, str, List[str]]] = []
    relevant = 0
    for sql, calls in statements:
        ts = tables_in(sql, table_names)
        if not ts:
            continue
        relevant += 1
        for t in ts:
            usage[t] += calls
        for i, a in enumerate(sorted(ts)):
            for b in sorted(ts)[i + 1:]:
                joins[(a, b)] += calls
        for f in set(filters_in(sql)):
            filters[f] += calls
        if re.match(r"\s*(select|with)\b", sql, re.IGNORECASE):
            examples.append((calls, sql[:400], ts))
    examples.sort(key=lambda x: -x[0])
    return {"relevant_statements": relevant, "usage": usage, "joins": joins.most_common(MAX_JOINS),
            "filters": filters.most_common(MAX_FILTERS), "examples": examples[:MAX_EXAMPLES]}


# ---------------------------------------------------------------------------
# Readers per database type
# ---------------------------------------------------------------------------
def _postgres_catalog(engine, schemas: List[str], tables: List[str]) -> List[Dict[str, Any]]:
    """Tier A for PostgreSQL. Only the given schemas and tables."""
    out: List[Dict[str, Any]] = []
    p = {"schemas": schemas, "tables": tables}
    with engine.connect() as c:
        for r in c.execute(text(
                "SELECT table_name, view_definition FROM information_schema.views "
                "WHERE table_schema = ANY(:schemas) AND table_name = ANY(:tables)"), p).mappings():
            if r["view_definition"]:
                out.append({"table_name": r["table_name"], "kind": "view_definition", "source": "view definition",
                            "content": _WS.sub(" ", r["view_definition"]).strip()[:MAX_VIEW_CHARS]})
        rel = ("FROM pg_class cl JOIN pg_namespace n ON n.oid = cl.relnamespace "
               "WHERE n.nspname = ANY(:schemas) AND cl.relname = ANY(:tables)")
        for r in c.execute(text(f"SELECT cl.relname AS t, obj_description(cl.oid, 'pg_class') AS d {rel}"), p).mappings():
            if r["d"]:
                out.append({"table_name": r["t"], "kind": "table_comment", "source": "table comment", "content": r["d"]})
        for r in c.execute(text(
                f"SELECT cl.relname AS t, a.attname AS col, col_description(cl.oid, a.attnum) AS d, "
                f"ty.typtype, ty.oid AS typoid "
                f"FROM pg_attribute a JOIN pg_class cl ON cl.oid = a.attrelid "
                f"JOIN pg_namespace n ON n.oid = cl.relnamespace JOIN pg_type ty ON ty.oid = a.atttypid "
                f"WHERE n.nspname = ANY(:schemas) AND cl.relname = ANY(:tables) AND a.attnum > 0 "
                f"AND NOT a.attisdropped"), p).mappings():
            if r["d"]:
                out.append({"table_name": r["t"], "column_name": r["col"], "kind": "column_comment",
                            "source": "column comment", "content": r["d"]})
            if r["typtype"] == "e":
                labels = [x[0] for x in c.execute(text(
                    "SELECT enumlabel FROM pg_enum WHERE enumtypid = :o ORDER BY enumsortorder"), {"o": r["typoid"]})]
                out.append({"table_name": r["t"], "column_name": r["col"], "kind": "allowed_values",
                            "source": "enum type", "content": ", ".join(labels)})
        for r in c.execute(text(
                f"SELECT cl.relname AS t, con.contype, con.conname, pg_get_constraintdef(con.oid) AS def "
                f"FROM pg_constraint con JOIN pg_class cl ON cl.oid = con.conrelid "
                f"JOIN pg_namespace n ON n.oid = cl.relnamespace "
                f"WHERE n.nspname = ANY(:schemas) AND cl.relname = ANY(:tables) AND con.contype IN ('c', 'u')"),
                p).mappings():
            kind = "check_constraint" if r["contype"] == "c" else "unique_key"
            out.append({"table_name": r["t"], "kind": kind, "source": "check constraint" if kind == "check_constraint"
                        else "unique key", "content": f"{r['conname']}: {r['def']}"})
    return out


def _postgres_history(engine, table_names: List[str]) -> Tuple[List[Dict[str, Any]], str]:
    """Tier B for PostgreSQL -> (evidence rows, a plain status sentence)."""
    with engine.connect() as c:
        if not c.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")).first():
            return [], ("query history not available: the pg_stat_statements extension is not installed in this "
                        "database (enable it with shared_preload_libraries = 'pg_stat_statements' and "
                        "CREATE EXTENSION pg_stat_statements)")
        try:
            rows = c.execute(text(
                "SELECT query, calls FROM pg_stat_statements "
                "WHERE userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user) "
                "AND dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "ORDER BY calls DESC LIMIT :n"), {"n": MAX_HISTORY_STATEMENTS}).all()
        except Exception as exc:  # noqa: BLE001 -- e.g. no privilege
            return [], f"query history could not be read: {str(exc).splitlines()[0][:200]}"
    stmts = [(strip_literals(q), float(n)) for q, n in rows if q and not q.startswith("<insufficient")]
    pats = history_patterns(stmts, table_names)
    out: List[Dict[str, Any]] = []
    for t, calls in pats["usage"].most_common():
        out.append({"table_name": t, "kind": "table_usage", "source": "query history",
                    "content": f"used in queries run {int(calls)} time(s)", "weight": calls})
    for (a, b), calls in pats["joins"]:
        out.append({"table_name": a, "kind": "join_pattern", "source": "query history",
                    "content": f"{a} queried together with {b} ({int(calls)} time(s))", "weight": calls})
    for f, calls in pats["filters"]:
        out.append({"kind": "filter_pattern", "source": "query history",
                    "content": f"{f} ({int(calls)} time(s))", "weight": calls})
    for calls, sql, ts in pats["examples"]:
        out.append({"table_name": ts[0], "kind": "query_example", "source": "query history (literals removed)",
                    "content": sql, "weight": calls})
    status = (f"query history read: {len(stmts)} statement(s) by other users, {pats['relevant_statements']} "
              f"about this connection's tables" if stmts else
              "query history is available but holds no statements by other users yet")
    return out, status


# Tier A for every engine with a query pack. _postgres_catalog above was the PostgreSQL-only
# reader before; it is kept for comparison in the tests, no longer called.
EVIDENCE_QUERIES = ("views", "comments", "enums", "check_constraints", "unique_keys")
_EVIDENCE_LABELS = {"views": "view definitions", "comments": "comments", "enums": "allowed values (enums)",
                    "check_constraints": "check constraints", "unique_keys": "unique keys"}


def _pack_catalog_evidence(engine, pack: str, schemas: List[str], tables: List[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Tier A through a query pack -> (evidence rows, what this source could not answer, in plain words). Only the
    given tables; the same rows (kinds, sources, wording) the PostgreSQL reader wrote before."""
    from engines import packs
    wanted = set(tables)
    out: List[Dict[str, Any]] = []
    missing: List[str] = []
    with engine.connect() as c:
        res = packs.run_many(pack, EVIDENCE_QUERIES, c, schemas=schemas)
    for name in EVIDENCE_QUERIES:
        if not res[name].supported:
            missing.append(f"{_EVIDENCE_LABELS[name]} ({res[name].reason})")
    for r in res["views"].rows:
        if r["view_name"] in wanted and r["definition"]:
            out.append({"table_name": r["view_name"], "kind": "view_definition", "source": "view definition",
                        "content": _WS.sub(" ", r["definition"]).strip()[:MAX_VIEW_CHARS]})
    enums = {(r["table_name"], r["column_name"]): r["allowed_values"] for r in res["enums"].rows}
    for r in res["comments"].rows:
        if r["table_name"] in wanted and r["column_name"] is None and r["comment"]:
            out.append({"table_name": r["table_name"], "kind": "table_comment", "source": "table comment",
                        "content": r["comment"]})
    for r in res["comments"].rows:
        if r["table_name"] in wanted and r["column_name"] is not None and r["comment"]:
            out.append({"table_name": r["table_name"], "column_name": r["column_name"], "kind": "column_comment",
                        "source": "column comment", "content": r["comment"]})
    for (t, col), values in enums.items():
        if t in wanted:
            out.append({"table_name": t, "column_name": col, "kind": "allowed_values", "source": "enum type",
                        "content": values or ""})
    for name, kind, label in (("check_constraints", "check_constraint", "check constraint"),
                              ("unique_keys", "unique_key", "unique key")):
        for r in res[name].rows:
            if r["table_name"] in wanted:
                out.append({"table_name": r["table_name"], "kind": kind, "source": label,
                            "content": f"{r['constraint_name']}: {r['definition']}"})
    return out, missing


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------
def _store(tenant_id: str, connection_id: str, rows: List[Dict[str, Any]]) -> None:
    now = datetime.now(timezone.utc)
    # only what was READ from the source is replaced; what the business provided is kept
    database.execute("DELETE FROM source_evidence WHERE tenant_id = :t AND connection_id = :c AND provided_by IS NULL",
                     {"t": tenant_id, "c": connection_id})
    for r in rows:
        database.execute(
            "INSERT INTO source_evidence (evidence_id, tenant_id, connection_id, table_name, column_name, kind, content, "
            "source, weight, collected_at) VALUES (:id, :t, :c, :tn, :cn, :k, :ct, :s, :w, :at)",
            {"id": f"ev_{uuid.uuid4().hex[:12]}", "t": tenant_id, "c": connection_id, "tn": r.get("table_name"),
             "cn": r.get("column_name"), "k": r["kind"], "ct": str(r["content"])[:4000], "s": r["source"],
             "w": r.get("weight"), "at": now})


def collect_connection(tenant_id: str, connection_id: str, engine_factory=None) -> Dict[str, Any]:
    """Read the evidence for one connection. Never raises: a problem is recorded, reported and journalled."""
    import source
    conn = governance.require_active_connection(connection_id, tenant_id)
    tables = database.fetch_all("SELECT table_name, source_schema FROM table_metadata WHERE tenant_id = :t "
                                "AND connection_id = :c AND active_flag = TRUE", {"t": tenant_id, "c": connection_id})
    names = [t["table_name"] for t in tables]
    from engines import packs, registry
    dialect = (conn.get("type") or "").strip().lower()
    summary: Dict[str, Any] = {"connection_id": connection_id, "tables": len(names), "counts": {}, "history": None,
                               "problem": None, "not_available": []}
    rows: List[Dict[str, Any]] = []
    try:
        eng = registry.resolve(dialect)
    except registry.UnknownEngine:
        eng = None
    pack = eng.dialect.pack if eng else None
    if not (pack and any(packs.supports(pack, q) for q in EVIDENCE_QUERIES)):
        summary["problem"] = f"no evidence reader for database type '{dialect}' yet -- nothing read"
        rows.append({"kind": "reader_status", "source": "evidence reader", "content": summary["problem"]})
    else:
        try:
            engine = engine_factory(conn) if engine_factory else source._sqlalchemy_engine(source.build_source_connection(conn))
            schemas = sorted({t["source_schema"] for t in tables if t.get("source_schema")} | {eng.default_scope(conn)})
            try:
                found, summary["not_available"] = _pack_catalog_evidence(engine, pack, schemas, names)
            finally:
                if not engine_factory:
                    engine.dispose()
            rows += found
            # query history comes only from the user's file for now -- the database is not read
            n_user = database.fetch_one("SELECT count(*) AS n FROM source_evidence WHERE tenant_id = :t AND "
                                        "connection_id = :c AND provided_by IS NOT NULL AND kind = 'query_example'",
                                        {"t": tenant_id, "c": connection_id})["n"]
            summary["history"] = (f"query history: {n_user} query(ies) provided by the business" if n_user else
                                  "query history: none provided yet -- the business can add its queries, with why "
                                  "each is used, in the consultant-questions workbook (sheet 'Query History')")
        except Exception as exc:  # noqa: BLE001 -- evidence is supplementary; the problem is recorded, not hidden
            summary["problem"] = f"could not read the source: {str(exc).splitlines()[0][:300]}"
            rows.append({"kind": "reader_status", "source": "evidence reader", "content": summary["problem"]})
    _store(tenant_id, connection_id, rows)
    for r in rows:  # the comment also lands where discovery keeps column comments
        if r["kind"] == "column_comment":
            database.execute("UPDATE column_metadata SET source_comment = :d WHERE table_id IN (SELECT table_id FROM "
                             "table_metadata WHERE tenant_id = :t AND connection_id = :c AND table_name = :tn) "
                             "AND column_name = :cn", {"d": r["content"], "t": tenant_id, "c": connection_id,
                                                       "tn": r["table_name"], "cn": r["column_name"]})
    summary["counts"] = dict(Counter(r["kind"] for r in rows if r["kind"] not in ("history_status", "reader_status")))
    _journal(tenant_id, conn, summary)
    return summary


def _journal(tenant_id: str, conn: Dict[str, Any], s: Dict[str, Any]) -> None:
    import engagement
    c = s["counts"]
    parts = [f"{c.get(k, 0)} {label}" for k, label in (
        ("view_definition", "view definition(s)"), ("table_comment", "table comment(s)"),
        ("column_comment", "column comment(s)"), ("check_constraint", "check constraint(s)"),
        ("unique_key", "unique key(s)"), ("allowed_values", "allowed-value list(s)"),
        ("table_usage", "used table(s)"), ("join_pattern", "join pattern(s)"), ("filter_pattern", "filter pattern(s)"))]
    summary = (f"Evidence read from the source {conn.get('connection_name')}: " + ", ".join(parts) + ". "
               + (f"Not available on this source: {'; '.join(s['not_available'])}. " if s.get("not_available") else "")
               + (s["history"] or "") + (f" PROBLEM: {s['problem']}" if s["problem"] else ""))
    at = datetime.now(timezone.utc)
    engagement.record(tenant_id, "problem" if s["problem"] else "outcome", summary.strip(),
                      source_key=f"evidence:{conn['connection_id']}:{at.isoformat()}", step_id="consultant_understand",
                      connection_id=conn["connection_id"], happened_at=at, details=s)


# ---------------------------------------------------------------------------
# query history provided by the business (workbook sheet "Query History")
# ---------------------------------------------------------------------------
PATTERN_KINDS = ("table_usage", "join_pattern", "filter_pattern")


def _num_or_one(v: Any) -> float:
    try:
        n = float(str(v).replace(",", "").strip())
        return n if n > 0 else 1.0
    except (TypeError, ValueError):
        return 1.0


def add_user_queries(tenant_id: str, rows: List[Dict[str, Any]], actor: Optional[str]) -> Dict[str, Any]:
    """rows: [{"connection": name or id or blank, "query": sql, "why": text, "how_often": number or blank}].
    Each query is stored literal-stripped with the business's reason (kept as written); a blank connection is
    worked out from the table names the query mentions. Patterns (usage, tables used together, recurring filters)
    are recomputed from ALL the queries the business provided for that connection. Re-applying the same file adds
    nothing twice. Journalled as the business's answer."""
    conns = governance.list_active_source_connections(tenant_id)
    by_key = {}
    for c in conns:
        by_key[c["connection_id"].lower()] = c
        by_key[(c.get("connection_name") or "").lower()] = c
    tables = {c["connection_id"]: [t["table_name"] for t in database.fetch_all(
        "SELECT table_name FROM table_metadata WHERE tenant_id = :t AND connection_id = :c AND active_flag = TRUE",
        {"t": tenant_id, "c": c["connection_id"]})] for c in conns}
    out = {"added": 0, "updated": 0, "unmatched": [], "no_reason": 0, "connections": set()}
    now = datetime.now(timezone.utc)
    for r in rows:
        sql = strip_literals(str(r.get("query") or ""))
        if not sql:
            continue
        why = str(r.get("why") or "").strip() or None
        if not why:
            out["no_reason"] += 1
        key = str(r.get("connection") or "").strip().lower()
        if key and key in by_key:
            targets = [by_key[key]["connection_id"]]
        else:  # work it out from the tables the query names
            hits = {cid: len(tables_in(sql, ts)) for cid, ts in tables.items()}
            best = max(hits.values()) if hits else 0
            targets = [cid for cid, n in hits.items() if n and n == best]
        if not targets:
            out["unmatched"].append(sql[:120])
            continue
        for cid in targets:
            ts = tables_in(sql, tables.get(cid, []))
            content = sql[:1500] + (f" || why: {why[:500]}" if why else "")
            existing = database.fetch_one(
                "SELECT evidence_id FROM source_evidence WHERE tenant_id = :t AND connection_id = :c AND "
                "provided_by IS NOT NULL AND kind = 'query_example' AND split_part(content, ' || why: ', 1) = :q",
                {"t": tenant_id, "c": cid, "q": sql[:1500]})
            if existing:
                database.execute("UPDATE source_evidence SET content = :ct, weight = :w, provided_by = :a, collected_at = :at "
                                 "WHERE evidence_id = :id", {"ct": content, "w": _num_or_one(r.get("how_often")),
                                                             "a": actor or "user", "at": now, "id": existing["evidence_id"]})
                out["updated"] += 1
            else:
                database.execute(
                    "INSERT INTO source_evidence (evidence_id, tenant_id, connection_id, table_name, kind, content, source, "
                    "weight, provided_by, collected_at) VALUES (:id, :t, :c, :tn, 'query_example', :ct, "
                    "'query history provided by the business', :w, :a, :at)",
                    {"id": f"ev_{uuid.uuid4().hex[:12]}", "t": tenant_id, "c": cid, "tn": ts[0] if ts else None,
                     "ct": content, "w": _num_or_one(r.get("how_often")), "a": actor or "user", "at": now})
                out["added"] += 1
            out["connections"].add(cid)
    for cid in out["connections"]:
        _recompute_user_patterns(tenant_id, cid, tables.get(cid, []), actor, now)
        _journal_user_queries(tenant_id, cid, actor, now)
    out["connections"] = sorted(out["connections"])
    return out


def _recompute_user_patterns(tenant_id: str, cid: str, table_names: List[str], actor: Optional[str], now) -> None:
    qs = database.fetch_all("SELECT content, weight FROM source_evidence WHERE tenant_id = :t AND connection_id = :c "
                            "AND provided_by IS NOT NULL AND kind = 'query_example'", {"t": tenant_id, "c": cid})
    pats = history_patterns([(q["content"].split(" || why: ", 1)[0], float(q["weight"] or 1)) for q in qs], table_names)
    database.execute("DELETE FROM source_evidence WHERE tenant_id = :t AND connection_id = :c AND provided_by IS NOT NULL "
                     "AND kind IN ('table_usage', 'join_pattern', 'filter_pattern', 'history_status')",
                     {"t": tenant_id, "c": cid})
    rows = [{"table_name": t, "kind": "table_usage", "content": f"used in {int(n)} of the business's query run(s)", "weight": n}
            for t, n in pats["usage"].most_common()]
    rows += [{"table_name": a, "kind": "join_pattern", "content": f"{a} queried together with {b} ({int(n)} time(s))",
              "weight": n} for (a, b), n in pats["joins"]]
    rows += [{"kind": "filter_pattern", "content": f"{f} ({int(n)} time(s))", "weight": n} for f, n in pats["filters"]]
    rows.append({"kind": "history_status", "content": f"query history: {len(qs)} query(ies) provided by the business, "
                                                       f"each with why it is used", "weight": None})
    for r in rows:
        database.execute(
            "INSERT INTO source_evidence (evidence_id, tenant_id, connection_id, table_name, kind, content, source, weight, "
            "provided_by, collected_at) VALUES (:id, :t, :c, :tn, :k, :ct, 'query history provided by the business', :w, :a, :at)",
            {"id": f"ev_{uuid.uuid4().hex[:12]}", "t": tenant_id, "c": cid, "tn": r.get("table_name"), "k": r["kind"],
             "ct": r["content"], "w": r["weight"], "a": actor or "user", "at": now})


def _journal_user_queries(tenant_id: str, cid: str, actor: Optional[str], now) -> None:
    import engagement
    qs = database.fetch_all("SELECT content FROM source_evidence WHERE tenant_id = :t AND connection_id = :c AND "
                            "provided_by IS NOT NULL AND kind = 'query_example' ORDER BY weight DESC NULLS LAST",
                            {"t": tenant_id, "c": cid})
    whys = [q["content"].split(" || why: ", 1)[1] for q in qs if " || why: " in q["content"]][:3]
    name = (database.fetch_one("SELECT connection_name FROM connection_metadata WHERE connection_id = :c", {"c": cid})
            or {}).get("connection_name", cid)
    engagement.record(tenant_id, "answer",
                      f"The business provided its query history for {name}: {len(qs)} query(ies), each with why it is "
                      f"used" + (f" -- e.g. {'; '.join(whys)}" if whys else "") + ".",
                      source_key=f"user_queries:{cid}:{now.isoformat()}", step_id="consultant_questions",
                      connection_id=cid, actor=actor, happened_at=now, details={"queries": len(qs)})


def collect(tenant_id: str, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    conns = [governance.require_active_connection(connection_id, tenant_id)] if connection_id \
        else governance.list_active_source_connections(tenant_id)
    return [collect_connection(tenant_id, c["connection_id"]) for c in conns]


def evidence_for(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all("SELECT table_name, column_name, kind, content, source, weight, provided_by FROM source_evidence "
                              "WHERE tenant_id = :t AND connection_id = :c ORDER BY kind, table_name, column_name, "
                              "weight DESC NULLS LAST", {"t": tenant_id, "c": connection_id})


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Evidence from the source database for the consultant (DECISIONS.md #274).")
    p.add_argument("cmd", choices=["collect", "show"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None)
    a = p.parse_args(argv)
    # say it in one line when the table is missing (a stale sql/schema.sql), instead of tracebacks
    if not database.fetch_one("SELECT to_regclass('public.source_evidence') AS x")["x"]:
        print("ERROR: table source_evidence is missing -- run apply_schema.py with the current sql/schema.sql first.")
        return 2
    if a.cmd == "show":
        if not a.connection_id:
            p.error("show needs --connection-id")
        for r in evidence_for(a.tenant_id, a.connection_id):
            where = ".".join(x for x in (r["table_name"], r["column_name"]) if x) or "(connection)"
            print(f"[{r['kind']}] {where}: {r['content'][:200]}  <- {r['source']}")
        return 0
    for s in collect(a.tenant_id, a.connection_id):
        c = s["counts"]
        print(f"{s['connection_id']}: " + (", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "no evidence found")
              + f" | {s['history'] or ''}" + (f" | PROBLEM: {s['problem']}" if s["problem"] else ""))
    return 0  # evidence is supplementary: a problem is recorded and journalled, the consultant still runs


if __name__ == "__main__":
    sys.exit(main())
