"""
explorer_validators.py
========================

Data Explorer Milestone 4 (implementation plan section 22): validates
user-submitted SQL BEFORE it ever reaches a query engine.

DELIBERATELY AST-based (via sqlglot), not a keyword blacklist/regex --
this project has been careful about exactly this class of problem
elsewhere (business_rules.py's condition compiler, data_quality.py's rule
compiler both avoid string-based SQL construction), and raw user-typed SQL
is a BIGGER injection surface than either of those, so it deserves at
least the same rigor. A regex blacklist is trivially bypassable (SQL
comments, whitespace tricks, chained statements); parsing the actual
statement structure is not.

This is layer ONE of two independent defenses -- see
explorer_duckdb_engine.py for layer two (enable_external_access=False,
a hard DuckDB connection-level filesystem lockout verified in this
session: even a SQL function call that slips past this validator cannot
actually touch the filesystem, because the connection itself is
configured not to allow it). Neither layer alone is assumed sufficient;
both are required.

V1 rules, verified against sqlglot 30.x in this session:
- Exactly ONE statement (rejects "SELECT ...; DROP TABLE ..." -- sqlglot
  correctly parses that into two separate statement nodes, confirmed).
- That statement must be a SELECT (sqlglot.exp.Select) -- rejects INSERT/
  UPDATE/DELETE/DROP/ALTER/CREATE/ATTACH/COPY/etc. by construction (they
  parse to a different node type entirely, not by name-matching).
- No function calls at all in the FROM/JOIN sources (sqlglot.exp.Anonymous
  -- catches read_csv_auto('/etc/passwd')-style attempts, confirmed).
- Exactly one distinct table reference, and it must match the resolved
  asset's expected name -- rejects joins across other tables/assets in V1
  (implementation plan doesn't require cross-asset joins until later).
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp


# (Phase 3): only these functions may appear in a validated query. Safe, deterministic,
# read-only building blocks of analytics -- aggregates, string / number / date helpers, cast / coalesce. Anything not
# here (version(), current_user, pg_sleep, pg_read_file, sequence / transaction / window / custom functions) is
# refused, so a function sqlglot happens to parse into a typed node can no longer slip past. Names are sqlglot
# sql_name() values (upper-case).
ALLOWED_FUNCTIONS = frozenset({
    # aggregates
    "COUNT", "SUM", "AVG", "MIN", "MAX", "STDDEV", "VARIANCE", "GROUP_CONCAT",
    # window functions (read-only; the facts layer uses ROW_NUMBER() OVER (...) to pick the latest row per key)
    "ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTILE",
    # string
    "UPPER", "LOWER", "TRIM", "LTRIM", "RTRIM", "LENGTH", "SUBSTRING", "CONCAT", "REPLACE", "LEFT", "RIGHT",
    "POSITION", "STR_POSITION", "SPLIT", "LPAD", "RPAD", "PAD", "INITCAP",
    # number
    "ABS", "ROUND", "CEIL", "FLOOR", "POW", "POWER", "SQRT", "MOD", "SIGN", "TRUNC", "EXP", "LN", "LOG", "GREATEST",
    "LEAST",
    # date / time (relative to the row's own data; no "now")
    "DATE_TRUNC", "TIMESTAMP_TRUNC", "EXTRACT", "DATEDIFF", "DATE_ADD", "DATE_SUB", "YEAR", "MONTH", "DAY", "HOUR",
    "MINUTE", "SECOND", "WEEK", "QUARTER", "STR_TO_DATE", "TO_DATE",
    # type / null handling
    "CAST", "TRY_CAST", "COALESCE", "NULLIF", "IF", "IFNULL", "NVL",
    # conditional: CASE ... WHEN only chooses between values (sqlglot
    # parses it as a function node); every function INSIDE it is still checked against this list
    "CASE",
})


class SqlValidationError(ValueError):
    """Raised when submitted SQL fails validation. Message is written to be shown directly to the user (implementation plan section 24: friendly errors, not stack traces)."""


def validate_select_sql(sql: str, expected_table_name: str) -> exp.Select:
    """
    Returns the parsed sqlglot Select expression if `sql` passes every
    check; raises SqlValidationError with a clear reason otherwise.
    Nothing partially valid is ever returned.
    """
    if not sql or not sql.strip():
        raise SqlValidationError("Query is empty.")

    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except Exception as exc:
        raise SqlValidationError(f"Could not parse SQL: {exc}") from exc

    statements = [s for s in statements if s is not None]
    if len(statements) == 0:
        raise SqlValidationError("Query is empty.")
    if len(statements) > 1:
        raise SqlValidationError("Only a single statement is allowed -- remove any additional statements after the first.")

    stmt = statements[0]
    if not isinstance(stmt, exp.Select):
        raise SqlValidationError(
            f"Only SELECT queries are allowed (got {type(stmt).__name__}). "
            f"INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/ATTACH and similar statements are not permitted."
        )

    # only allowlisted functions may appear. Anonymous = a function sqlglot does not know
    # (read_csv_auto, pg_read_file, pg_sleep, ...); a typed exp.Func it DOES know (version()/CurrentVersion,
    # current_user/CurrentUser, nextval, ...) used to pass -- now both are checked against ALLOWED_FUNCTIONS.
    bad = set()
    for node in stmt.walk():
        n = node[0] if isinstance(node, tuple) else node
        if isinstance(n, exp.Anonymous):
            bad.add((n.name or "function").lower())
        elif isinstance(n, exp.Func):
            name = n.sql_name()
            if name not in ALLOWED_FUNCTIONS:
                bad.add(name.lower())
    if bad:
        raise SqlValidationError(
            f"Function(s) not allowed here: {', '.join(sorted(bad))}. Only standard read-only analytics functions "
            f"are permitted (counts, sums, string / number / date helpers); file-reading, system, sequence and "
            f"server-information functions are not."
        )

    tables = [t.name for t in stmt.find_all(exp.Table) if t.name]
    distinct_tables = sorted(set(tables))
    if len(distinct_tables) == 0:
        raise SqlValidationError("Query must select FROM the asset being explored.")
    if len(distinct_tables) > 1:
        raise SqlValidationError(
            f"Only the single selected asset can be queried in this version (found references to: {', '.join(distinct_tables)})."
        )
    if distinct_tables[0].lower() != expected_table_name.lower():
        raise SqlValidationError(
            f"Query must reference '{expected_table_name}' (found '{distinct_tables[0]}')."
        )

    return stmt


def ensure_limit(sql_ast: exp.Select, max_rows: int) -> exp.Select:
    """
    Ensures the query has a LIMIT no greater than `max_rows` -- adds one if
    absent, tightens it if present but larger. Never trusts the client to
    have added a reasonable limit itself (implementation plan section 19:
    bounded results is a V1 requirement, not a suggestion).
    """
    existing = sql_ast.args.get("limit")
    if existing is None:
        return sql_ast.limit(max_rows)

    try:
        existing_value = int(existing.expression.this)
    except (AttributeError, ValueError, TypeError):
        return sql_ast.limit(max_rows)

    if existing_value > max_rows:
        return sql_ast.limit(max_rows)
    return sql_ast


def validate_join_sql(sql: str, table_names, allowed_joins):
    """the rules for a query that JOINS tables (Ask's multi-table answers). Returns
    (parsed Select, {alias or name -> table name, or None for a name the query itself defines (a WITH name or a
    subquery's alias)}, {frozenset of the two (table, column) sides of each relationship the query joined on})
    raises SqlValidationError otherwise. Nothing partly valid.

    `table_names`: the tables the question selected -- the only tables the query may read.
    `allowed_joins`: the relationships Ask may join on among them, each ((table, column), (table, column)); either way.

    (A2): WITH, subqueries and UNION are allowed so a report can be written (percent of total, top N per group,
    period over period, ratios) -- and EVERY rule applies inside them: one SELECT statement at the top; no file /
    system functions; every table read is a selected one (a WITH name may not reuse a table's name); every join is
    `JOIN ... ON a.x = b.y [AND ...]` with no comma / CROSS / NATURAL / USING and nothing but equalities in ON; two
    TABLES are joined only on an allowed relationship (a join to a WITH result or a subquery compares columns the query
    itself computed from checked tables); no `*` result column (COUNT(*) is fine); every column named with its table
    or WITH / subquery alias (`e.patient`), except a name some SELECT list itself defines (ORDER BY n). One alias names
    one thing."""
    if not sql or not sql.strip():
        raise SqlValidationError("Query is empty.")
    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except Exception as exc:
        raise SqlValidationError(f"Could not parse SQL: {exc}") from exc
    if len(statements) != 1:
        raise SqlValidationError("Exactly one statement is allowed.")
    stmt = statements[0]
    if not isinstance(stmt, exp.Select):
        raise SqlValidationError(f"The query must be one SELECT (a UNION goes inside WITH or a subquery; got "
                                 f"{type(stmt).__name__}).")
    if list(stmt.find_all(exp.Anonymous)):
        raise SqlValidationError("Function calls not recognized as standard SQL are not permitted.")
    for bad in [getattr(exp, n) for n in ("Insert", "Update", "Delete", "Merge", "Create", "Drop", "Command")
                if hasattr(exp, n)]:
        if list(stmt.find_all(bad)):
            raise SqlValidationError("Only reading is allowed.")
    allowed_tables = {t.lower() for t in table_names}
    derived = set()                                   # names the query defines: WITH names, subquery aliases
    for cte in stmt.find_all(exp.CTE):
        name = (cte.alias or "").lower()
        if not name:
            raise SqlValidationError("Every WITH part needs a name.")
        if name in allowed_tables:
            raise SqlValidationError(f"A WITH part may not reuse a table's name: {cte.alias}.")
        derived.add(name)
    for sq in stmt.find_all(exp.Subquery):
        if sq.alias:
            derived.add(sq.alias.lower())
    for sel in stmt.find_all(exp.Select):
        for e in sel.expressions:   # COUNT(*) is fine; `*` / `p.*` as a result column returns unchecked columns
            target = e.this if isinstance(e, exp.Alias) else e
            if isinstance(target, exp.Star) or (isinstance(target, exp.Column) and isinstance(target.this, exp.Star)):
                raise SqlValidationError("A query that joins tables must name each column it returns (no * ).")
    aliases = {d: None for d in derived}
    for t in stmt.find_all(exp.Table):
        name = (t.name or "").lower()
        if name in derived and not t.args.get("db"):
            continue                                 # reading a WITH part by its name
        if name not in allowed_tables:
            raise SqlValidationError(f"The query names a table that was not selected for this question: {t.name}.")
        for key in {(t.alias_or_name or name).lower(), name}:
            if aliases.get(key, name) != name:
                raise SqlValidationError(f"The alias {key} names two different things; give each its own alias.")
            aliases[key] = name
    pairs = set()
    for (ta, ca), (tb, cb) in allowed_joins:
        a, b = (ta.lower(), ca.lower()), (tb.lower(), cb.lower())
        pairs.add((a, b))
        pairs.add((b, a))

    def side(col):
        if not isinstance(col, exp.Column) or not col.table:
            raise SqlValidationError("Each join condition must compare two columns, each named with its table.")
        key = col.table.lower()
        if key not in aliases:
            raise SqlValidationError(f"Unknown table or alias in a join condition: {col.table}.")
        return aliases[key], col.name.lower()      # (None, column) for a WITH part or a subquery

    used = set()   # which relationships the query actually joined on (for the answer's note)
    for sel in stmt.find_all(exp.Select):
        for j in sel.args.get("joins") or []:
            kind = (j.args.get("kind") or "").upper()
            if kind == "CROSS" or (j.args.get("method") or "").upper() == "NATURAL" or j.args.get("using"):
                raise SqlValidationError("Only JOIN ... ON with a confirmed relationship is allowed (no CROSS, NATURAL "
                                         "or USING joins).")
            on = j.args.get("on")
            if on is None:
                raise SqlValidationError("Every join needs ON with a relationship (comma joins are not allowed).")
            conditions = list(on.flatten()) if isinstance(on, exp.And) else [on]
            for cond in conditions:
                if not isinstance(cond, exp.EQ) or not (isinstance(cond.this, exp.Column)
                                                        and isinstance(cond.expression, exp.Column)):
                    raise SqlValidationError("Only equality on a relationship may appear in ON; put filters in WHERE.")
                a, b = side(cond.this), side(cond.expression)
                if a[0] is None or b[0] is None:
                    continue                          # a join to a WITH part / subquery: computed from checked tables
                if (a, b) not in pairs:
                    raise SqlValidationError("A join uses columns that no confirmed relationship connects.")
                used.add(frozenset((a, b)))
    for col in stmt.find_all(exp.Column):
        if col.table:
            if col.table.lower() not in aliases:
                raise SqlValidationError(f"Unknown table or alias: {col.table}.")
            continue
        # unqualified: only a name ITS OWN SELECT list defines, used in that SELECT's ORDER BY / GROUP BY / HAVING
        sel = col.find_ancestor(exp.Select)
        own = {(e.alias or "").lower() for e in (sel.expressions if sel else []) if e.alias}
        if col.name.lower() not in own or col.find_ancestor(exp.Order, exp.Group, exp.Having) is None:
            raise SqlValidationError(f"In a query that joins tables every column must name its table: {col.name}.")
    return stmt, aliases, used
