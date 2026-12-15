"""(F2-F6): classified data in Ask -- who may see it, what the model may
see of it, and the record of every classified answer.

Plain words: an ADMINISTRATOR sees classified data without an approval; any other user only after an administrator
APPROVES them for this workspace -- "Confidential" and "Restricted" approved separately. Whether the AI model is even
told that classified columns exist is a per-workspace SETTING (`tenant_metadata.classified_model_view`):
  nothing -- the default: the model sees no classified column, so no
                                     classified answer can be written; nothing changes until an administrator says so
  names_and_types                 -- for a cleared person, the model sees the classified column's NAME and TYPE
                                     (never a value, a description or a sample)
  names_and_types_no_restricted   -- the same, but Restricted columns stay hidden from the model
Every answer that used classified data carries a note -- "only approved users can see this" -- and is recorded in
the governance log (who, when, the question, the columns and their classes).

While Ask answers one question, `asking(tenant, person)` holds who is asking (in this process only); Layer 4 and
Layer 5 read it. Outside Ask nothing here applies.

    python classified_access.py list    --tenant-id T
    python classified_access.py grant   --tenant-id T --user someone@example.com --level Confidential --admin you@example.com
    python classified_access.py revoke  --tenant-id T --user someone@example.com --admin you@example.com
    python classified_access.py setting --tenant-id T --model-view names_and_types --admin you@example.com
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import database
import editions

LEVELS = ("Confidential", "Restricted")
RANK = {"Public": 0, "Internal": 1, "Confidential": 2, "Restricted": 3}
MODEL_VIEWS = ("nothing", "names_and_types", "names_and_types_no_restricted")
DEFAULT_VIEW = "nothing"
_CTX: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("classified_ctx", default=None)


# ------------------------------------------------------------------------------------------------ people
def _user(person: Optional[str]) -> Optional[Dict[str, Any]]:
    if not person:
        return None
    return database.fetch_one("SELECT user_id, email, role, active_flag FROM app_user WHERE user_id = :p OR "
                              "lower(email) = lower(:p)", {"p": person})


def _require_admin(admin: Optional[str]) -> Dict[str, Any]:
    u = _user(admin)
    if not u or not u["active_flag"] or u["role"] != "admin":
        raise PermissionError("Only an administrator can approve classified data or change this setting.")
    return u


def clearance(tenant_id: str, person: Optional[str]) -> Optional[str]:
    """The highest class this person may see: 'Restricted' for an administrator; else their approval, or None."""
    if not editions.enabled("access_control"):   # full-version (access_control)
        return None
    pass  # (full-version code removed in the open edition)


def model_view(tenant_id: str) -> str:
    r = database.fetch_one("SELECT classified_model_view AS v FROM tenant_metadata WHERE tenant_id = :t", {"t": tenant_id})
    return (r or {}).get("v") or DEFAULT_VIEW


def set_model_view(tenant_id: str, view: str, admin: Optional[str]) -> None:
    u = _require_admin(admin)
    if view not in MODEL_VIEWS:
        raise ValueError(f"'{view}' is not a setting here ({', '.join(MODEL_VIEWS)}).")
    database.execute("UPDATE tenant_metadata SET classified_model_view = :v WHERE tenant_id = :t", {"v": view, "t": tenant_id})
    _log(tenant_id, "classified_model_view_set", u["email"], {"model_view": view})


def grant(tenant_id: str, user: str, level: str, admin: Optional[str]) -> None:
    if not editions.enabled("access_control"):   # full-version (access_control)
        raise ValueError("Granting others access to classified data is part of the full version.")
    pass  # (full-version code removed in the open edition)


def revoke(tenant_id: str, user: str, admin: Optional[str]) -> None:
    if not editions.enabled("access_control"):   # full-version (access_control)
        raise ValueError("Granting others access to classified data is part of the full version.")
    pass  # (full-version code removed in the open edition)


def grants(tenant_id: str) -> List[Dict[str, Any]]:
    if not editions.enabled("access_control"):   # full-version (access_control)
        return []
    pass  # (full-version code removed in the open edition)


def _log(tenant_id: str, action: str, actor: str, details: Dict[str, Any]) -> None:
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, :a, :u, :d)",
                     {"t": tenant_id, "a": action, "u": actor, "d": json.dumps(details, default=str)})


# ------------------------------------------------------------------------------------------------ while asking
@contextlib.contextmanager
def asking(tenant_id: str, person: Optional[str]):
    token = _CTX.set({"tenant_id": tenant_id, "person": person, "clearance": clearance(tenant_id, person),
                      "view": model_view(tenant_id)})
    try:
        yield
    finally:
        _CTX.reset(token)


def _classes(table_id: str) -> Dict[str, str]:
    import security
    return {c: security.effective_level(v) for c, v in security._get_column_classification(table_id).items()}


def cleared_columns(table_id: str) -> Set[str]:
    """The CLASSIFIED columns of this table the person asking may see (empty outside Ask or without clearance)."""
    ctx = _CTX.get()
    if not ctx or not ctx["clearance"]:
        return set()
    top = RANK[ctx["clearance"]]
    return {c for c, v in _classes(table_id).items() if v in LEVELS and RANK[v] <= top}


def model_extra_columns(table_id: str, already: Set[str]) -> List[Dict[str, Any]]:
    """For Layer 4: the classified columns the MODEL may be told about -- name and type only -- per the setting."""
    ctx = _CTX.get()
    if not ctx or ctx["view"] == "nothing" or not ctx["clearance"]:
        return []
    classes = _classes(table_id)
    types = {r["column_name"]: r["data_type"] for r in database.fetch_all(
        "SELECT column_name, data_type FROM column_metadata WHERE table_id = :t", {"t": table_id})}
    out = []
    for col in sorted(cleared_columns(table_id) - set(already)):
        if ctx["view"] == "names_and_types_no_restricted" and classes[col] == "Restricted":
            continue
        out.append({"column_name": col, "classified": True,
                    "searchable_text": f"{col} ({types.get(col) or 'unknown type'}) -- classified {classes[col]}: "
                                       f"name and type only, no values"})
    return out


def used(pairs: Sequence[Tuple[str, str, str]]) -> List[Dict[str, str]]:
    """[(table_id, table_name, column)] the query read -> the classified ones, with their class and reason."""
    out, seen = [], set()
    for tid, tname, col in pairs:
        if (tid, col) in seen:
            continue
        seen.add((tid, col))
        cls = _classes(tid).get(col)
        if cls in LEVELS:
            r = database.fetch_one("SELECT classification_reason FROM semantic_column_metadata WHERE table_id = :t AND "
                                   "column_name = :c", {"t": tid, "c": col})
            out.append({"table": tname, "column": col, "class": cls, "reason": (r or {}).get("classification_reason") or ""})
    return out


def note(classified: Sequence[Dict[str, str]]) -> Optional[str]:
    if not classified:
        return None
    parts = [f"{c['table']}.{c['column']} ({c['class']}" + (f", {c['reason']}" if c["reason"] else "") + ")"
             for c in classified]
    return ("This answer contains classified data: " + "; ".join(parts) + ". Only approved users can see this.")


def record(tenant_id: str, question: str, classified: Sequence[Dict[str, str]]) -> None:
    ctx = _CTX.get() or {}
    _log(tenant_id, "classified_answer", ctx.get("person") or "(unknown)",
         {"question": question, "columns": list(classified), "clearance": ctx.get("clearance")})


# ------------------------------------------------------------------------------------------------ command
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Classified data in Ask: approvals and the model setting (#546).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    l = sub.add_parser("list")
    l.add_argument("--tenant-id", required=True)
    g = sub.add_parser("grant")
    r = sub.add_parser("revoke")
    s = sub.add_parser("setting")
    for p in (g, r, s):
        p.add_argument("--tenant-id", required=True)
        p.add_argument("--admin", required=True)
    for p in (g, r):
        p.add_argument("--user", required=True)
    g.add_argument("--level", required=True, choices=list(LEVELS))
    s.add_argument("--model-view", required=True, choices=list(MODEL_VIEWS))
    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            print(f"What the model sees of classified columns: {model_view(a.tenant_id)}")
            rows = grants(a.tenant_id)
            for x in rows:
                print(f"  {x['email']}  {x['level']}  (approved by {x['granted_by']}, {x['granted_at']:%Y-%m-%d})")
            print(f"{len(rows)} approved user(s); administrators need no approval.")
        elif a.cmd == "grant":
            grant(a.tenant_id, a.user, a.level, a.admin)
            print(f"{a.user} may now see {a.level} data in Ask (this workspace).")
        elif a.cmd == "revoke":
            revoke(a.tenant_id, a.user, a.admin)
            print(f"{a.user}'s approval for classified data is withdrawn.")
        else:
            set_model_view(a.tenant_id, a.model_view, a.admin)
            print(f"The model now sees of classified columns: {a.model_view}.")
    except (PermissionError, ValueError) as exc:
        print(f"Not changed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
