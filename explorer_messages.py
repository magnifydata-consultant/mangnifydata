"""plain words for every reason an Explorer query did not run (closes).

The validator, the resolver and DuckDB answer in their own words ("Binder Error ... Candidate bindings ... LINE 1",
sqlglot class names with terminal colour codes, a server file path). `plain(raw, table, columns)` turns each known
shape into a sentence a person can act on, plus an optional hint; anything unrecognised becomes one honest generic
sentence. The ORIGINAL text is never returned -- the caller logs it. Pure functions; no I/O.
"""
import difflib
import re
from typing import Dict, List, Optional

GENERIC = "The query did not run. Nothing was changed; the details are in the server log."

_TYPE_WORDS = {
    "INT8": "a whole number", "INT16": "a whole number", "INT32": "a whole number", "INT64": "a whole number",
    "INT128": "a whole number", "TINYINT": "a whole number", "SMALLINT": "a whole number", "INTEGER": "a whole number",
    "BIGINT": "a whole number", "HUGEINT": "a whole number", "UINT8": "a whole number", "UINT16": "a whole number",
    "UINT32": "a whole number", "UINT64": "a whole number",
    "DOUBLE": "a number", "FLOAT": "a number", "DECIMAL": "a number", "REAL": "a number",
    "DATE": "a date", "TIMESTAMP": "a date and time", "TIME": "a time", "BOOLEAN": "true or false",
}


def _q(text: str) -> str:
    return "\u201c" + text + "\u201d"


def _closest(word: str, columns: List[str]) -> Optional[str]:
    hits = difflib.get_close_matches(word.lower(), [c.lower() for c in columns], n=1, cutoff=0.6)
    if not hits:
        return None
    return next(c for c in columns if c.lower() == hits[0])


def _type_words(t: str) -> str:
    base = re.sub(r"\(.*", "", t.strip().upper())
    return _TYPE_WORDS.get(base, "that type")


def plain(raw: Optional[str], table: str, columns: List[str]) -> Dict[str, Optional[str]]:
    """{'error': sentence, 'hint': sentence or None}. Never contains the raw engine text."""
    text = (raw or "").strip()
    first = text.split("\n", 1)[0]

    def out(error: str, hint: Optional[str] = None) -> Dict[str, Optional[str]]:
        return {"error": error, "hint": hint}

    # -- the validator (explorer_validators.validate_select_sql) -----------------------------------------------
    if first == "Query is empty.":
        return out("Write a query first.", f"For example: SELECT * FROM {table} LIMIT 100")
    if first.startswith("Could not parse SQL"):
        m = re.search(r"Line (\d+), Col: (\d+)", text)
        where = f" near line {m.group(1)}, column {m.group(2)}" if m else ""
        return out(f"The SQL could not be read{where}.",
                   "Check for a missing comma, quote, bracket or keyword just before that point.")
    if first.startswith("Only a single statement is allowed") or first.startswith("Exactly one statement"):
        return out("Run one statement at a time.", "Remove everything after the first semicolon, or run the other "
                   "statement in a new tab.")
    if first.startswith("Only SELECT queries are allowed"):
        return out("Only SELECT queries can run here: the Explorer cannot change data.")
    m = re.match(r"Function\(s\) not allowed here: (.+?)\. ", first)
    if m:
        return out(f"These are not allowed in the Explorer: {m.group(1)}.",
                   "Only read-only analytics functions can be used (counts, sums, text, number and date helpers).")
    if first.startswith("Query must select FROM"):
        return out(f"Add FROM {table}: each query reads the table chosen for its tab.")
    m = re.match(r"Only the single selected asset can be queried.*?\(found references to: (.+)\)\.", first)
    if m:
        return out(f"Each query reads one table; this one names {m.group(1)}.",
                   "Query each table in its own tab (double-click it in the navigator).")
    m = re.match(r"Query must reference '(.+?)' \(found '(.+?)'\)\.", first)
    if m:
        return out(f"This tab queries {m.group(1)}, but the SQL reads {m.group(2)}.",
                   f"Double-click {m.group(2)} in the navigator to query it in its own tab.")

    # -- the resolver (explorer_target_resolver.resolve_target) -------------------------------------------------
    if ("nothing has landed yet" in text or "no data file exists yet" in text
            or "no data has been ingested yet" in text):
        return out(f"{table} has not been landed yet, so there is no copy to query.",
                   "Land the table first (Connect & run); it then appears in the navigator.")
    if "lands in a configured target database" in text:
        return out(f"{table} lands in a target database, which the Explorer cannot read yet.",
                   "Query that database with its own tools for now.")
    if "was not found, is inactive, or does not belong" in text or "connection for" in text and "not found" in text:
        return out("That table is not available in this workspace any more.", "Reload the page to refresh the navigator.")
    if "unsupported target format" in text:
        return out(f"{table} is stored in a format the Explorer cannot read.")

    # -- the engine (explorer_duckdb_engine) ----------------------------------------------------------------------
    if first.startswith("Query timed out after"):
        m = re.search(r"after (\d+)s", first)
        secs = m.group(1) if m else "30"
        return out(f"The query took longer than {secs} seconds and was stopped.",
                   "Add a WHERE or a LIMIT, or group by fewer things.")
    if first.startswith("Could not read the underlying data file"):
        return out(f"The landed data for {table} could not be read. Nothing was changed; the details are in the server log.",
                   "Landing the table again usually fixes this.")
    body = re.sub(r"^Query failed:\s*", "", text)
    m = re.search(r'Referenced column "(.+?)" not found', body) or re.search(r'does not have a column named "(.+?)"', body)
    if m:
        col = m.group(1)
        near = _closest(col, columns)
        return out(f"{_q(col)} is not a column of {table}." + (f" Did you mean {_q(near)}?" if near else ""),
                   None if near else "Open the table in the navigator to see its columns.")
    m = re.search(r'Referenced table "(.+?)" not found', body)
    if m:
        return out(f"This tab queries {table}, but the SQL reads {m.group(1)}.")
    m = re.search(r'column "(.+?)" must appear in the GROUP BY clause', body)
    if m:
        return out(f"{_q(m.group(1))} must be in GROUP BY, or inside a count, sum, min or max.",
                   f"For example: ... GROUP BY {m.group(1)}")
    if "WHERE clause cannot contain aggregates" in body:
        return out("Conditions on counts or sums go in HAVING, not WHERE.",
                   "For example: ... GROUP BY jobtitle HAVING COUNT(*) > 1")
    if "GROUP BY clause cannot contain aggregates" in body:
        return out("GROUP BY lists columns, not a count or a sum.", "Put the count in SELECT and group by the column.")
    m = re.search(r"Could not convert string '(.*?)' to (\w+)", body)
    if m:
        return out(f"\u2018{m.group(1)}\u2019 is not {_type_words(m.group(2))}, so it could not be compared or converted.",
                   "Compare a number column with a number and a date column with a date (for example DATE '2024-01-31').")
    m = re.search(r"No function matches the given name and argument types '([^'(]+)\(", body)
    if m:
        name = m.group(1)
        return out(f"{name} cannot be used on this kind of value.",
                   "Convert the column first, for example CAST(column AS TEXT) for text functions.")
    # -- the SOURCE database's own errors (the Explorer on PostgreSQL / MySQL)
    m = re.search(r'column "?([\w.]+?)"? does not exist', body) or re.search(r"Unknown column '([^']+)'", body)
    if m:
        col = m.group(1).split(".")[-1]
        near = _closest(col, columns)
        return out(f"{_q(col)} is not a column of {table}." + (f" Did you mean {_q(near)}?" if near else ""),
                   None if near else "Open the table in the navigator to see its columns.")
    if "statement timeout" in body or "maximum statement execution time" in body:
        return out("The query took longer than the time limit and the database stopped it.",
                   "Add a WHERE or a LIMIT, or group by fewer things.")
    if "read-only transaction" in body or "READ ONLY transaction" in body:
        return out("The Explorer only reads: the database refused a change.")
    m = re.search(r'relation "(.+?)" does not exist', body) or re.search(r"Table '(.+?)' doesn't exist", body)
    if m:
        return out(f"{table} is not in the source database any more, or the connection's login cannot see it.",
                   "Run discovery on the connection again to refresh the navigator.")
    if "permission denied" in body or "command denied" in body:
        return out(f"The connection's login is not allowed to read {table}.",
                   "Ask the database's administrator to grant SELECT, or use another login.")
    m = re.search(r'invalid input syntax for type (\w+): "(.*?)"', body)
    if m:
        return out(f"\u2018{m.group(2)}\u2019 is not {_type_words(m.group(1))}, so it could not be compared or converted.",
                   "Compare a number column with a number and a date column with a date (for example DATE '2024-01-31').")
    if "operator does not exist" in body:
        return out("Two values of different kinds were compared (for example a number with text).",
                   "Compare a number column with a number and a text column with text in quotes.")
    if ("could not connect" in body or "Connection refused" in body or "Can't connect to MySQL" in body
            or "timeout expired" in body):
        return out("The source database did not answer.", "Check that it is running and reachable, then run again.")
    if "Out of Memory" in body:
        return out("The query needed more memory than the Explorer allows.", "Add a WHERE or a LIMIT.")
    return out(GENERIC)
