"""the Explorer workbench's QUERY HISTORY and SAVED QUERIES.

Both are PRIVATE to the person: every read and write is scoped by (tenant_id, user_id), so nobody sees, replaces or
deletes another person's history or saved queries. History stores the SQL, the table, when it ran, rows, duration and
the outcome -- never result rows -- and keeps only the newest `explorer_history_keep` runs per person (a setting in
semantic_evidence_setting, platform default 200, a workspace may override). Nothing here reads data files.
"""
import uuid
from typing import Any, Dict, List, Optional

import database

NAME_MAX = 120
SQL_MAX = 20000
_MESSAGE_MAX = 500
_DEFAULT_KEEP = 200


def _keep(tenant_id: str) -> int:
    import evidence_roles
    try:
        value = evidence_roles.settings(tenant_id).get("explorer_history_keep")
        return max(1, int(value)) if value is not None else _DEFAULT_KEEP
    except (TypeError, ValueError):
        return _DEFAULT_KEEP


def _table_name(tenant_id: str, table_id: Optional[str]) -> Optional[str]:
    if not table_id:
        return None
    row = database.fetch_one("SELECT table_name FROM table_metadata WHERE table_id = :id AND tenant_id = :t",
                             {"id": table_id, "t": tenant_id})
    return row["table_name"] if row else None


def record_run(tenant_id: str, user_id: str, table_id: Optional[str], sql: str, result: Dict[str, Any]) -> None:
    """One run into this person's history, then trim it to the newest N (this person only)."""
    ok = result.get("status") == "success"
    secs = result.get("execution_time_seconds")
    database.execute(
        "INSERT INTO explorer_query_history (tenant_id, user_id, table_id, table_name, sql_text, status, row_count, "
        "duration_ms, message) VALUES (:t, :u, :x, :n, :sql, :st, :rows, :ms, :msg)",
        {"t": tenant_id, "u": user_id, "x": table_id, "n": _table_name(tenant_id, table_id),
         "sql": (sql or "")[:SQL_MAX], "st": "success" if ok else "error",
         "rows": int(result.get("row_count") or 0) if ok else None,
         "ms": int(round(float(secs) * 1000)) if secs is not None else None,
         "msg": None if ok else (str(result.get("error") or "")[:_MESSAGE_MAX] or None)})
    database.execute(
        "DELETE FROM explorer_query_history WHERE tenant_id = :t AND user_id = :u AND history_id NOT IN ("
        "SELECT history_id FROM explorer_query_history WHERE tenant_id = :t AND user_id = :u "
        "ORDER BY ran_at DESC, history_id DESC LIMIT :keep)",
        {"t": tenant_id, "u": user_id, "keep": _keep(tenant_id)})


def list_history(tenant_id: str, user_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT history_id, table_id, table_name, sql_text, status, row_count, duration_ms, message, ran_at "
        "FROM explorer_query_history WHERE tenant_id = :t AND user_id = :u ORDER BY ran_at DESC, history_id DESC LIMIT :n",
        {"t": tenant_id, "u": user_id, "n": max(1, min(int(limit), 500))})


def clear_history(tenant_id: str, user_id: str) -> int:
    n = database.fetch_one("SELECT count(*) AS n FROM explorer_query_history WHERE tenant_id = :t AND user_id = :u",
                           {"t": tenant_id, "u": user_id})["n"]
    database.execute("DELETE FROM explorer_query_history WHERE tenant_id = :t AND user_id = :u",
                     {"t": tenant_id, "u": user_id})
    return int(n)


def save_query(tenant_id: str, user_id: str, name: str, sql: str, table_id: Optional[str]) -> str:
    """Save (or, with the same name, replace) one of this person's queries. ValueError in plain words on bad input."""
    name = (name or "").strip()
    sql = (sql or "").strip()
    if not name:
        raise ValueError("Give the query a name.")
    if len(name) > NAME_MAX:
        raise ValueError(f"The name is too long: at most {NAME_MAX} characters.")
    if not sql:
        raise ValueError("There is no SQL to save.")
    if len(sql) > SQL_MAX:
        raise ValueError(f"The SQL is too long to save: at most {SQL_MAX:,} characters.")
    table_name = _table_name(tenant_id, table_id) if table_id else None
    if table_id and table_name is None:
        raise ValueError("That table is not in this workspace.")
    existing = database.fetch_one(
        "SELECT query_id FROM explorer_saved_query WHERE tenant_id = :t AND user_id = :u AND name = :n",
        {"t": tenant_id, "u": user_id, "n": name})
    if existing:
        database.execute("UPDATE explorer_saved_query SET sql_text = :sql, table_id = :x, table_name = :tn, "
                         "updated_at = now() WHERE query_id = :q",
                         {"sql": sql, "x": table_id, "tn": table_name, "q": existing["query_id"]})
        return existing["query_id"]
    query_id = "sq_" + uuid.uuid4().hex[:16]
    database.execute("INSERT INTO explorer_saved_query (query_id, tenant_id, user_id, name, sql_text, table_id, table_name) "
                     "VALUES (:q, :t, :u, :n, :sql, :x, :tn)",
                     {"q": query_id, "t": tenant_id, "u": user_id, "n": name, "sql": sql, "x": table_id, "tn": table_name})
    return query_id


def list_saved(tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT query_id, name, sql_text, table_id, table_name, updated_at FROM explorer_saved_query "
        "WHERE tenant_id = :t AND user_id = :u ORDER BY lower(name)", {"t": tenant_id, "u": user_id})


def delete_saved(tenant_id: str, user_id: str, query_id: str) -> bool:
    row = database.fetch_one("SELECT query_id FROM explorer_saved_query WHERE query_id = :q AND tenant_id = :t AND user_id = :u",
                             {"q": query_id, "t": tenant_id, "u": user_id})
    if not row:
        return False
    database.execute("DELETE FROM explorer_saved_query WHERE query_id = :q", {"q": query_id})
    return True
