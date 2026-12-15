"""
engines/packs.py: QUERY PACKS.

A query pack is a folder of plain, read-only `.sql` files -- one per named
query -- for one engine: `query_packs/<pack>/<query>.sql`. A customer's DBA
can read exactly what we run. Every named query returns THE SAME COLUMNS for
every engine (the CONTRACT below), so nothing downstream knows which engine
answered.

File header (comment lines at the top):
    -- query: columns
    -- params: schemas            list parameters are bound as expanding lists
    -- requires: 8.0.16           optional: lowest server version
    -- not supported: <reason>    optional: the engine cannot answer this
    -- status answer: nonempty optional: the statement is a `SHOW ... STATUS LIKE '<name>'`, which
                                  every login may run; its (Variable_name, Value) row becomes ONE row of the
                                  contract's single column: true when Value is not empty (no row = no answer)

Rules: scope values travel as bind parameters, never pasted into the
SQL; a query an engine cannot answer says so ("not supported" + reason) --
never an empty result that looks like "nothing there"; a file whose result
does not match the contract fails loudly.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import bindparam, text

PACKS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "query_packs")

# ---------------------------------------------------------------------------
# THE CONTRACT -- one output shape per named query, for every engine
# ---------------------------------------------------------------------------
CONTRACT: Dict[str, Tuple[str, ...]] = {
    "test": ("ok",),
    "can_write": ("can_write", "reason"),
    "list_scopes": ("scope_name", "scope_kind"),
    "session_encrypted": ("encrypted",),        # is THIS session encrypted (TLS)?
    # discovery
    "tables": ("schema_name", "table_name", "table_kind", "estimated_rows"),
    # data_type: the type exactly as the engine declares it; type_kind: base | domain | enum | array |
    # composite | range | other; base_type: a domain's underlying type or an array's element type (else NULL);
    # element_kind: an array element's own type_kind (else NULL); column_default: as the
    # engine writes it in its DDL; collation_name / character_set: only what is set on the column itself
    # (different from its type's / table's default), else NULL; ordinal_position: the engine's own position
    # (may have gaps where columns were dropped)
    "columns": ("schema_name", "table_name", "column_name", "ordinal_position", "data_type", "type_kind",
                "base_type", "element_kind", "is_nullable", "column_default", "is_generated", "collation_name", "character_set"),
    "primary_keys": ("schema_name", "table_name", "constraint_name", "column_name", "key_position"),
    "foreign_keys": ("schema_name", "table_name", "constraint_name", "column_name", "key_position",
                     "referenced_schema", "referenced_table", "referenced_column"),
    # evidence. `definition` = the constraint as the engine writes it, e.g. "UNIQUE (loginid)"
    "unique_keys": ("schema_name", "table_name", "constraint_name", "columns", "definition"),
    "check_constraints": ("schema_name", "table_name", "constraint_name", "definition"),
    "views": ("schema_name", "view_name", "definition"),
    # column_name NULL = a table comment
    "comments": ("schema_name", "table_name", "column_name", "comment"),
    # one row per COLUMN whose type is an enumeration; allowed_values comma-separated, in the declared order
    "enums": ("schema_name", "table_name", "column_name", "type_name", "allowed_values"),
}
DISCOVERY = ("tables", "columns", "primary_keys", "foreign_keys")
EVIDENCE = ("unique_keys", "check_constraints", "views", "comments", "enums")
QUERY_NAMES = tuple(CONTRACT)


class PackError(RuntimeError):
    """A pack file is malformed or its result does not match the contract -- a bug, never hidden."""


@dataclass(frozen=True)
class PackQuery:
    pack: str
    name: str
    sql: str
    list_params: Tuple[str, ...] = ()
    requires: Optional[Tuple[int, ...]] = None
    not_supported: Optional[str] = None
    path: str = ""
    status_answer: Optional[str] = None     # "nonempty" -- see the header doc

@dataclass
class PackResult:
    name: str
    supported: bool
    rows: List[Dict[str, Any]] = field(default_factory=list)
    reason: Optional[str] = None


_HEADER = re.compile(r"^--\s*(query|params|requires|not supported|status answer)\s*:\s*(.*?)\s*$", re.IGNORECASE)


def _parse(pack: str, name: str, path: str) -> PackQuery:
    with open(path, encoding="utf-8") as f:
        body = f.read()
    meta: Dict[str, str] = {}
    for line in body.splitlines():
        if not line.startswith("--"):
            if line.strip():
                break
            continue
        m = _HEADER.match(line)
        if m:
            meta[m.group(1).lower()] = m.group(2)
    if meta.get("query") != name:
        raise PackError(f"{path}: header says query '{meta.get('query')}', file is '{name}'")
    params = tuple(p.strip() for p in (meta.get("params") or "").split(",") if p.strip())
    requires = tuple(int(x) for x in meta["requires"].split(".")) if meta.get("requires") else None
    sql = "\n".join(l for l in body.splitlines() if not l.lstrip().startswith("--")).strip().rstrip(";")
    if not sql and not meta.get("not supported"):
        raise PackError(f"{path}: no SQL and no 'not supported' reason")
    if sql and re.search(r";\s*\S", sql):
        raise PackError(f"{path}: one statement per file")
    if sql and not re.match(r"^\s*(select|with|show|describe)\b", sql, re.IGNORECASE):
        raise PackError(f"{path}: a pack query only reads (SELECT / WITH / SHOW / DESCRIBE)")
    status = (meta.get("status answer") or "").strip().lower() or None
    if status and (status != "nonempty" or len(CONTRACT[name]) != 1
                   or not re.match(r"^\s*show\b.*\bstatus\b", sql, re.IGNORECASE | re.DOTALL)):
        raise PackError(f"{path}: 'status answer: nonempty' needs a SHOW ... STATUS statement and a one-column query")
    return PackQuery(pack, name, sql, params, requires, meta.get("not supported"), path, status)


@lru_cache(maxsize=None)
def load(pack: str) -> Dict[str, PackQuery]:
    """Every query of one pack, checked: only contract names, headers consistent. Missing names are allowed
    (they answer "not supported")."""
    folder = os.path.join(PACKS_DIR, pack)
    if not os.path.isdir(folder):
        raise PackError(f"no query pack folder '{pack}'")
    out: Dict[str, PackQuery] = {}
    for fn in sorted(os.listdir(folder)):
        if not fn.endswith(".sql"):
            continue
        name = fn[:-4]
        if name not in CONTRACT:
            raise PackError(f"{pack}/{fn}: '{name}' is not a contract query ({', '.join(QUERY_NAMES)})")
        out[name] = _parse(pack, name, os.path.join(folder, fn))
    return out


def supports(pack: Optional[str], name: str) -> bool:
    if not pack:
        return False
    q = load(pack).get(name)
    return bool(q and q.sql and not q.not_supported)


def _version_tuple(conn) -> Tuple[int, ...]:
    info = getattr(conn.dialect, "server_version_info", None) or ()
    return tuple(int(x) for x in info if isinstance(x, int))


def run(pack: str, name: str, conn, **params: Any) -> PackResult:
    """Run one named query of a pack on an open SQLAlchemy connection. Returns rows as dicts with exactly the
    contract's columns, or supported=False with the reason."""
    if name not in CONTRACT:
        raise PackError(f"'{name}' is not a contract query")
    q = load(pack).get(name)
    if q is None:
        return PackResult(name, False, reason=f"the {pack} pack has no '{name}' query")
    if q.not_supported:
        return PackResult(name, False, reason=q.not_supported)
    if q.requires:
        have = _version_tuple(conn)
        if have and have < q.requires:
            return PackResult(name, False, reason=f"needs server version {'.'.join(map(str, q.requires))} or later "
                                                  f"(this server: {'.'.join(map(str, have))})")
    stmt = text(q.sql)
    used = set(re.findall(r"(?<!:):([A-Za-z_]\w*)", q.sql))
    for p in q.list_params:
        if p in used:
            stmt = stmt.bindparams(bindparam(p, expanding=True))
    bound = {k: (list(v) if k in q.list_params else v) for k, v in params.items() if k in used}
    missing = used - set(bound)
    if missing:
        raise PackError(f"{pack}/{name}: parameter(s) not given: {', '.join(sorted(missing))}")
    for k in q.list_params:
        if k in bound and not bound[k]:  # an empty list matches nothing; never send IN ()
            return PackResult(name, True, rows=[])
    if hasattr(conn, "run_pack_sql"):          # a platform's own driver (engines/dbapi.py)
        keys, rows = conn.run_pack_sql(q.sql, bound, q.list_params)
        keys = tuple(keys)
    else:
        result = conn.execute(stmt, bound)
        keys = tuple(result.keys())
        rows = result.fetchall()
    if q.status_answer == "nonempty":   # SHOW ... STATUS -> (Variable_name, Value) -> one contract row
        if tuple(k.lower() for k in keys) != ("variable_name", "value"):
            raise PackError(f"{pack}/{name}: a status answer needs (Variable_name, Value), got {list(keys)}")
        return PackResult(name, True, rows=[{CONTRACT[name][0]: bool((r[1] or "").strip())} for r in rows[:1]])
    if tuple(k.lower() for k in keys) != CONTRACT[name]:
        raise PackError(f"{pack}/{name}: returns {list(keys)}, the contract is {list(CONTRACT[name])}")
    return PackResult(name, True, rows=[dict(zip(CONTRACT[name], r)) for r in rows])


def run_many(pack: str, names: Sequence[str], conn, **params: Any) -> Dict[str, PackResult]:
    return {n: run(pack, n, conn, **params) for n in names}
