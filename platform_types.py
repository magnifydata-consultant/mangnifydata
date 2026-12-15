"""
platform_types.py. The Platform Knowledge Base's DATA TYPES: one place every feature asks
"what does this column's type become on that platform?" (ingestion, transformations, documents, contracts,
reconciliation, migration).

The knowledge is BUILT-IN CONFIGURATION: the CSV files in `knowledge_base/` ship with the app and `apply_schema.py`
loads them into the metadata database on every install and upgrade (`load_builtin`), read-only, tagged with
`knowledge_base/VERSION`. A workspace or the whole installation may OVERRIDE a rule, with a reason
(`add_override`); overrides live apart and survive upgrades. Verification results (tools/verify_type_rules.py, run
on the user's machine) mark a pair of platforms VERIFIED for a type.

  canonical_types.csv  -- the global (hub) types and their parameters (n, p/s, f)
  type_rules.csv       -- global type x platform -> the native type (a template), its fidelity
                          (exact / widened / lossy / unsupported) and note; several rows per cell, each with a
                          condition on the parameters ("p<=31"), the first that holds wins
  type_aliases.csv     -- per platform, the declared type as discovery records it ("numeric(10,2)",
                          "decimal(5,4) unsigned") -> the global type and its parameters (regex; g1 = group 1)
  platform_limits.csv  -- per platform: name length, case of unquoted names, largest decimal, time fractions,
                          empty string = NULL, CHECK / keys enforced

Lookups:
  to_canonical(platform, declared_type)                       -> {"canonical", "params", "needs_profile", "note"}
  target_type(source_platform, declared_type, target_platform, profile=None, tenant_id=None)
                                                              -> {"type", "fidelity", "note", "status", ...}
  native_type(canonical, params, platform, tenant_id=None)    -> the same, from a global type
  limits(platform)                                            -> {limit_key: value}

Everything reads the database when the tables are loaded, else the CSV files (a fresh checkout, tests) -- the same
content either way. Results are cached per process; `refresh()` clears the cache after a load or an override.
Status of a rule: "documented" (from the vendors' documentation) until a verification for that pair passed
("verified") or failed ("failed").
"""
from __future__ import annotations

import ast
import csv
import json
import logging
import operator
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any, Dict, List, Optional

logger = logging.getLogger("byod.platform_types")

KB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge_base")
PLATFORMS = ("oracle", "sqlserver", "postgresql", "mysql", "snowflake", "databricks", "bigquery", "redshift", "db2",
             "teradata", "hana", "iceberg")
FIDELITY = ("exact", "widened", "lossy", "unsupported")
# the engine names the app uses elsewhere -> the Knowledge Base's platform names
PLATFORM_ALIASES = {"postgres": "postgresql", "pg": "postgresql", "mariadb": "mysql", "mssql": "sqlserver",
                    "sql_server": "sqlserver", "azuresql": "sqlserver", "sap_hana": "hana", "db2luw": "db2"}
VARCHAR_HEADROOM = 1.25   # profile-aware text length: the longest value seen, plus a quarter, rounded up to 10


class KnowledgeBaseError(ValueError):
    """A lookup the Knowledge Base cannot answer, in plain words."""


def platform_key(name: str) -> str:
    key = (name or "").strip().lower()
    return PLATFORM_ALIASES.get(key, key)


# ---------------------------------------------------------------------------------------------------------------
# reading the knowledge (database first, CSV files otherwise)
# ---------------------------------------------------------------------------------------------------------------
def _csv(name: str) -> List[Dict[str, str]]:
    with open(os.path.join(KB_DIR, name), encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def kb_version() -> str:
    with open(os.path.join(KB_DIR, "VERSION"), encoding="utf-8") as f:
        return f.read().strip()


def _db_rows(sql: str, params: Optional[dict] = None) -> Optional[List[Dict[str, Any]]]:
    """Rows from the metadata database, or None when the tables are not there (not applied yet, no database)."""
    try:
        import database
        return database.fetch_all(sql, params or {})
    except Exception:  # noqa: BLE001 -- a fresh checkout / a test without the database reads the CSV files
        return None


@lru_cache(maxsize=1)
def _rules() -> Dict[tuple, List[Dict[str, Any]]]:
    rows = _db_rows("SELECT canonical_type, platform, priority, condition, native_type, fidelity, note "
                    "FROM platform_type_rule ORDER BY canonical_type, platform, priority")
    if not rows:
        rows = _csv("type_rules.csv")
    out: Dict[tuple, List[Dict[str, Any]]] = {}
    for r in rows:
        out.setdefault((r["canonical_type"], r["platform"]), []).append(
            {"priority": int(r["priority"]), "condition": r["condition"] or "", "native_type": r["native_type"],
             "fidelity": r["fidelity"], "note": r["note"] or ""})
    for v in out.values():
        v.sort(key=lambda x: x["priority"])
    return out


@lru_cache(maxsize=1)
def _aliases() -> Dict[str, List[Dict[str, Any]]]:
    rows = _db_rows("SELECT platform, priority, pattern, canonical_type, params, needs_profile, note "
                    "FROM platform_type_alias ORDER BY platform, priority")
    if not rows:
        rows = _csv("type_aliases.csv")
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["platform"], []).append(
            {"priority": int(r["priority"]), "regex": re.compile(r["pattern"], re.I), "canonical": r["canonical_type"],
             "params": r["params"] or "", "needs_profile": str(r["needs_profile"]).lower() in ("yes", "true", "t", "1"),
             "note": r["note"] or ""})
    for v in out.values():
        v.sort(key=lambda x: x["priority"])
    return out


@lru_cache(maxsize=1)
def _canonical() -> Dict[str, Dict[str, str]]:
    rows = _db_rows("SELECT canonical_type, grp, params, meaning FROM platform_canonical_type")
    if not rows:
        rows = _csv("canonical_types.csv")
    return {r["canonical_type"]: r for r in rows}


@lru_cache(maxsize=1)
def _limits() -> Dict[str, Dict[str, str]]:
    rows = _db_rows("SELECT limit_key, platform, value FROM platform_limit")
    if not rows:
        rows = _csv("platform_limits.csv")
    out: Dict[str, Dict[str, str]] = {}
    for r in rows:
        out.setdefault(r["platform"], {})[r["limit_key"]] = r["value"]
    return out


def refresh() -> None:
    """Forget what was read (after a load or an override)."""
    for f in (_rules, _aliases, _canonical, _limits):
        f.cache_clear()


# ---------------------------------------------------------------------------------------------------------------
# a tiny, safe expression language for conditions ("p<=31 and s<=9") and templates ("VARCHAR({min(n*4, 65535)})")
# ---------------------------------------------------------------------------------------------------------------
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.FloorDiv: operator.floordiv}
_CMP = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Eq: operator.eq,
        ast.NotEq: operator.ne}
_FUNCS = {"min": min, "max": max}


def _eval(expr: str, names: Dict[str, int]):
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in names:
                raise KnowledgeBaseError(f"the rule needs '{node.id}', which this type does not have")
            return names[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
            return _BIN[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            return all(ev(v) for v in node.values)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP:
            return _CMP[type(node.ops[0])](ev(node.left), ev(node.comparators[0]))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS
                and not node.keywords):
            return _FUNCS[node.func.id](*[ev(a) for a in node.args])
        raise KnowledgeBaseError(f"not allowed in a rule: {ast.dump(node)[:60]}")
    return ev(ast.parse(expr, mode="eval"))


def _render(template: str, params: Dict[str, int]) -> str:
    return re.sub(r"\{([^{}]+)\}", lambda m: str(_eval(m.group(1), params)), template)


# ---------------------------------------------------------------------------------------------------------------
# declared type -> global type
# ---------------------------------------------------------------------------------------------------------------
def to_canonical(platform: str, declared_type: str) -> Dict[str, Any]:
    """The global type of a column as discovery recorded it on `platform` (e.g. "numeric(10,2)" on postgresql ->
    decimal p=10 s=2). KnowledgeBaseError when the platform or the type is not known."""
    pl = platform_key(platform)
    rules = _aliases().get(pl)
    if not rules:
        raise KnowledgeBaseError(f"The Knowledge Base cannot read {platform} types yet.")
    text = re.sub(r"\s+", " ", (declared_type or "").strip())
    for a in rules:
        m = a["regex"].fullmatch(text)
        if not m:
            continue
        params: Dict[str, int] = {}
        for kv in [x for x in a["params"].split(",") if x]:
            k, v = kv.split("=", 1)
            for alt in v.split("|"):
                if alt.startswith("g"):
                    got = m.group(int(alt[1:]))
                    if got is not None:
                        params[k] = int(got)
                        break
                else:
                    params[k] = int(alt)
                    break
        note = a["note"]
        if a["canonical"] == "decimal" and params.get("s", 0) < 0:      # Oracle NUMBER(5,-2): rounds to hundreds
            params["p"], params["s"] = params["p"] - params["s"], 0
            note = (note + "; " if note else "") + "a negative scale (rounding) is kept as whole numbers"
        return {"canonical": a["canonical"], "params": params, "needs_profile": a["needs_profile"], "note": note}
    raise KnowledgeBaseError(f"The Knowledge Base does not know the {platform} type '{declared_type}'.")


# ---------------------------------------------------------------------------------------------------------------
# global type -> native type on a platform
# ---------------------------------------------------------------------------------------------------------------
def _overrides(tenant_id: Optional[str]) -> Dict[tuple, Dict[str, Any]]:
    rows = _db_rows("SELECT tenant_id, canonical_type, platform, native_type, fidelity, note, reason "
                    "FROM platform_type_override WHERE active_flag = TRUE AND (tenant_id IS NULL OR tenant_id = :t) "
                    "ORDER BY (tenant_id IS NULL) DESC, created_at", {"t": tenant_id or ""}) or []
    out: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:   # the installation's first, then the workspace's: the workspace wins
        out[(r["canonical_type"], r["platform"])] = r
    return out


def _status(canonical: str, source_platform: Optional[str], target_platform: str) -> str:
    if not source_platform:
        return "documented"
    row = (_db_rows("SELECT passed FROM platform_type_verification WHERE canonical_type = :c AND "
                    "source_platform = :s AND target_platform = :g ORDER BY ran_at DESC LIMIT 1",
                    {"c": canonical, "s": source_platform, "g": target_platform}) or [None])[0]
    if row is None:
        return "documented"
    return "verified" if row["passed"] else "failed"


def native_type(canonical: str, params: Optional[Dict[str, int]], platform: str, tenant_id: Optional[str] = None,
                source_platform: Optional[str] = None) -> Dict[str, Any]:
    pl = platform_key(platform)
    if canonical not in _canonical():
        raise KnowledgeBaseError(f"'{canonical}' is not a global type of the Knowledge Base.")
    params = dict(params or {})
    ov = _overrides(tenant_id).get((canonical, pl))
    if ov:
        return {"type": _render(ov["native_type"], params), "fidelity": ov["fidelity"], "note": ov["note"] or "",
                "canonical": canonical, "params": params, "source": "override", "reason": ov["reason"],
                "status": "override", "kb_version": kb_version()}
    cell = _rules().get((canonical, pl))
    if not cell:
        raise KnowledgeBaseError(f"The Knowledge Base has no rule for {canonical} on {platform}.")
    for rule in cell:
        if rule["condition"] and not _eval(rule["condition"], params):
            continue
        return {"type": _render(rule["native_type"], params), "fidelity": rule["fidelity"], "note": rule["note"],
                "canonical": canonical, "params": params, "source": "built-in",
                "status": _status(canonical, platform_key(source_platform) if source_platform else None, pl),
                "kb_version": kb_version()}
    raise KnowledgeBaseError(f"No rule for {canonical} {params} on {platform} applies.")


# ---------------------------------------------------------------------------------------------------------------
# the profile-aware choice
# ---------------------------------------------------------------------------------------------------------------
def _profile_choice(c: Dict[str, Any], profile: Dict[str, Any]) -> tuple:
    """(canonical, params, why) -- the tightest SAFE global type the real data allows. `profile` may hold: max_length,
    min_value, max_value, max_scale, distinct_values (a small list), has_time (bool). Anything missing: no change."""
    canonical, params = c["canonical"], dict(c["params"])
    if canonical == "decimal" and c["needs_profile"]:
        scale, lo, hi = profile.get("max_scale"), profile.get("min_value"), profile.get("max_value")
        if scale == 0 and lo is not None and hi is not None:
            lo, hi = Decimal(str(lo)), Decimal(str(hi))
            if -2 ** 31 <= lo and hi < 2 ** 31:
                return "int32", {}, "every value is a whole number within ±2.1 billion"
            if -2 ** 63 <= lo and hi < 2 ** 63:
                return "int64", {}, "every value is a whole number within the 64-bit range"
        if scale is not None and lo is not None and hi is not None:
            digits = max(len(str(abs(int(Decimal(str(lo)))))), len(str(abs(int(Decimal(str(hi)))))))
            p = min(digits + int(scale), 38)
            return "decimal", {"p": p, "s": int(scale)}, f"values use {digits} whole digits and {scale} decimals"
    if canonical == "boolean" and c["needs_profile"]:
        values = profile.get("distinct_values")
        if values is not None and not {str(v) for v in values if v is not None} <= {"0", "1", "True", "False"}:
            return "int8", {}, "values other than 0 and 1 occur: a small number, not a yes / no"
    if canonical == "text" and profile.get("max_length") is not None:
        n = max(10, int(-(-int(profile["max_length"]) * VARCHAR_HEADROOM // 10) * 10))
        if n <= 4000:
            return "varchar", {"n": n}, f"the longest value is {profile['max_length']} characters (room for {n})"
    if canonical == "timestamp" and c["needs_profile"] and profile.get("has_time") is False:
        return "date", {}, "no value has a time of day"
    return canonical, params, None


def target_type(source_platform: str, declared_type: str, target_platform: str,
                profile: Optional[Dict[str, Any]] = None, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """What a column declared `declared_type` on `source_platform` becomes on `target_platform`.
    Returns {"type", "fidelity", "note", "canonical", "params", "source", "status", "warnings", "profile_used",
    "kb_version"}. KnowledgeBaseError when the Knowledge Base cannot answer (unknown platform or type)."""
    c = to_canonical(source_platform, declared_type)
    warnings, used = [], False
    canonical, params = c["canonical"], c["params"]
    if profile:
        canonical, params, why = _profile_choice(c, profile)
        if why:
            used = True
            warnings.append(f"Chosen from the data: {why}.")
    if c["needs_profile"] and not used:
        warnings.append("Decided without the data profile: " + (c["note"] or "the declared type is ambiguous") + ".")
    out = native_type(canonical, params, target_platform, tenant_id, source_platform)
    if c["note"] and c["note"] not in " ".join(warnings):
        warnings.append(c["note"][0].upper() + c["note"][1:] + ".")
    if out["fidelity"] in ("lossy", "unsupported"):
        warnings.append(f"{out['fidelity'].capitalize()}: {out['note'] or 'see the Knowledge Base'}.")
    out.update({"warnings": warnings, "profile_used": used, "declared": declared_type,
                "source_platform": platform_key(source_platform)})
    return out


def limits(platform: str) -> Dict[str, str]:
    pl = platform_key(platform)
    got = _limits().get(pl)
    if got is None:
        raise KnowledgeBaseError(f"The Knowledge Base has no limits for {platform}.")
    return dict(got)


# ---------------------------------------------------------------------------------------------------------------
# loading the built-in rows (apply_schema.py) and overrides
# ---------------------------------------------------------------------------------------------------------------
_TABLES = (  # table, csv, columns
    ("platform_canonical_type", "canonical_types.csv", ("canonical_type", "grp", "params", "meaning")),
    ("platform_type_rule", "type_rules.csv",
     ("canonical_type", "platform", "priority", "condition", "native_type", "fidelity", "note")),
    ("platform_type_alias", "type_aliases.csv",
     ("platform", "priority", "pattern", "canonical_type", "params", "needs_profile", "note")),
    ("platform_limit", "platform_limits.csv", ("limit_key", "platform", "value", "note")),
)


def validate_files() -> List[str]:
    """Problems in the shipped files, in plain words ([] = sound). Run before a load and by the tests."""
    problems = []
    canon = {r["canonical_type"]: r for r in _csv("canonical_types.csv")}
    rules = _csv("type_rules.csv")
    seen = {}
    for r in rules:
        where = f"type_rules.csv {r['canonical_type']} / {r['platform']} #{r['priority']}"
        if r["canonical_type"] not in canon:
            problems.append(f"{where}: unknown global type")
        if r["platform"] not in PLATFORMS:
            problems.append(f"{where}: unknown platform")
        if r["fidelity"] not in FIDELITY:
            problems.append(f"{where}: fidelity must be one of {FIDELITY}")
        seen.setdefault((r["canonical_type"], r["platform"]), []).append(r)
    for c in canon:
        for pl in PLATFORMS:
            cell = seen.get((c, pl))
            if not cell:
                problems.append(f"type_rules.csv: no rule for {c} on {pl}")
            elif cell[-1]["condition"]:
                problems.append(f"type_rules.csv: {c} on {pl} has no rule for every case (the last needs no condition)")
    sample = {"n": 50, "p": 12, "s": 2, "f": 6}
    for r in rules:
        declared = [x for x in (canon.get(r["canonical_type"], {}).get("params") or "").split(",") if x]
        names = {k: sample[k] for k in declared}
        try:
            if r["condition"]:
                _eval(r["condition"], names)
            _render(r["native_type"], names)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"type_rules.csv {r['canonical_type']} / {r['platform']}: {exc}")
    for a in _csv("type_aliases.csv"):
        try:
            rx = re.compile(a["pattern"], re.I)
        except re.error as exc:
            problems.append(f"type_aliases.csv {a['platform']} '{a['pattern']}': {exc}")
            continue
        if a["canonical_type"] not in canon:
            problems.append(f"type_aliases.csv {a['platform']} '{a['pattern']}': unknown global type")
        for kv in [x for x in a["params"].split(",") if x]:
            for alt in kv.split("=", 1)[1].split("|"):
                if alt.startswith("g") and int(alt[1:]) > rx.groups:
                    problems.append(f"type_aliases.csv {a['platform']} '{a['pattern']}': no group {alt}")
    return problems


def load_builtin() -> Dict[str, Any]:
    """Replace the built-in rows with the shipped files, in ONE transaction (all or nothing); overrides and
    verification results are never touched. Called by apply_schema.py on every install / upgrade."""
    problems = validate_files()
    if problems:
        raise KnowledgeBaseError("The Knowledge Base files are not sound:\n" + "\n".join(problems[:20]))
    import database
    from sqlalchemy import text
    version, counts = kb_version(), {}
    with database.get_engine().begin() as conn:
        for table, fname, cols in _TABLES:
            conn.execute(text(f"DELETE FROM {table}"))
            rows = _csv(fname)
            if rows:
                conn.execute(text(f"INSERT INTO {table} ({', '.join(cols)}, kb_version) VALUES "
                                  f"({', '.join(':' + c for c in cols)}, :kb_version)"),
                             [{**{c: r[c] for c in cols}, "kb_version": version} for r in rows])
            counts[table] = len(rows)
        conn.execute(text("INSERT INTO kb_release (domain, kb_version, row_counts, loaded_at) VALUES "
                          "('platform_types', :v, :c, :t)"),
                     {"v": version, "c": json.dumps(counts), "t": datetime.now(timezone.utc)})
    refresh()
    return {"kb_version": version, "rows": counts}


def add_override(canonical: str, platform: str, native: str, fidelity: str, reason: str, actor: str,
                 tenant_id: Optional[str] = None, note: str = "") -> str:
    """Override one cell for a workspace (tenant_id) or the whole installation (None). A reason is required; the
    built-in row is untouched and comes back if the override is switched off."""
    import uuid
    import database
    pl = platform_key(platform)
    if canonical not in _canonical() or pl not in PLATFORMS:
        raise KnowledgeBaseError("Unknown global type or platform.")
    if fidelity not in FIDELITY:
        raise KnowledgeBaseError(f"Fidelity must be one of {FIDELITY}.")
    if not (reason or "").strip():
        raise KnowledgeBaseError("Say why the rule is overridden.")
    _render(native, {"n": 1, "p": 10, "s": 0, "f": 0})   # the template must render
    oid = "kbo_" + uuid.uuid4().hex[:12]
    database.execute("UPDATE platform_type_override SET active_flag = FALSE WHERE canonical_type = :c AND "
                     "platform = :p AND tenant_id IS NOT DISTINCT FROM :t", {"c": canonical, "p": pl, "t": tenant_id})
    database.execute("INSERT INTO platform_type_override (override_id, tenant_id, canonical_type, platform, native_type, "
                     "fidelity, note, reason, created_by, created_at, active_flag) VALUES (:i, :t, :c, :p, :n, :f, :o, "
                     ":r, :a, now(), TRUE)",
                     {"i": oid, "t": tenant_id, "c": canonical, "p": pl, "n": native, "f": fidelity, "o": note,
                      "r": reason.strip(), "a": actor})
    refresh()
    return oid
