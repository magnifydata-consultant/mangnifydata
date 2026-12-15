"""(Scan 1.0 build 1): create a workspace inside the product.

Plain words: a workspace (a tenant) used to be one hand-written database row. Now an administrator creates it -- from
the "New workspace" page or this command -- with a checked name, an id made from the name, an optional time zone,
the AI switched off and no data values allowed to reach a model until someone chooses otherwise, and a line in the
governance log saying who created it.

    python workspaces.py create --name "Synthea test" --admin you@example.com [--tenant-id tenant_synthea]
                                [--time-zone Asia/Karachi]
    python workspaces.py list
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Dict, List, Optional

import database

MAX_NAME = 100
_ID = re.compile(r"^[a-z][a-z0-9_]{2,62}$")


def _require_admin(actor: Optional[str]) -> Dict[str, Any]:
    user = database.fetch_one(
        "SELECT user_id, email, role, active_flag FROM app_user WHERE user_id = :a OR lower(email) = lower(:a)",
        {"a": actor or ""}) if actor else None
    if not user or not user["active_flag"] or user["role"] != "admin":
        raise PermissionError("Only an administrator can create a workspace.")
    return user


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40].strip("_")
    return "tenant_" + (s or "workspace")


def _exists(tenant_id: str) -> bool:
    return bool(database.fetch_one("SELECT 1 AS x FROM tenant_metadata WHERE tenant_id = :t", {"t": tenant_id}))


def _check_time_zone(tz: Optional[str]) -> Optional[str]:
    tz = (tz or "").strip() or None
    if tz is None:
        return None
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001 -- any failure means: not a time zone this server knows
        raise ValueError(f"'{tz}' is not a time zone this server knows -- use a name like Asia/Karachi or Europe/London.")
    return tz


def create_workspace(name: str, admin: Optional[str], tenant_id: Optional[str] = None,
                     time_zone: Optional[str] = None, description: Optional[str] = None) -> str:
    """Create a workspace and return its id. Refuses (ValueError, nothing created) a missing or too-long name, an
    unknown time zone, a malformed or taken id; PermissionError for anyone but an active administrator."""
    user = _require_admin(admin)
    name = (name or "").strip()
    if not name:
        raise ValueError("A workspace needs a name.")
    if len(name) > MAX_NAME:
        raise ValueError(f"A workspace name can be at most {MAX_NAME} characters.")
    tz = _check_time_zone(time_zone)
    if tenant_id:
        tenant_id = tenant_id.strip()
        if not _ID.match(tenant_id):
            raise ValueError("A workspace id uses lower-case letters, digits and underscores (3 to 63, starting "
                             "with a letter).")
        if _exists(tenant_id):
            raise ValueError(f"A workspace with the id '{tenant_id}' already exists.")
    else:
        base, n = _slug(name), 1
        tenant_id = base
        while _exists(tenant_id):
            n += 1
            tenant_id = f"{base}_{n}"
    database.execute(
        "INSERT INTO tenant_metadata (tenant_id, tenant_name, description, time_zone, llm_mode, sample_data_consent) "
        "VALUES (:t, :n, :d, :z, 'DISABLED', FALSE)",
        {"t": tenant_id, "n": name, "d": (description or "").strip() or None, "z": tz})
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, :a, :u, :d)",
                     {"t": tenant_id, "a": "workspace_created", "u": user["email"],
                      "d": json.dumps({"name": name, "time_zone": tz})})
    return tenant_id


def list_workspaces() -> List[Dict[str, Any]]:
    return database.fetch_all("SELECT tenant_id, tenant_name, time_zone, llm_mode, active_flag, created_at "
                              "FROM tenant_metadata ORDER BY tenant_name")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Workspaces: create (administrators) and list.")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create a workspace")
    c.add_argument("--name", required=True)
    c.add_argument("--admin", required=True, help="the administrator's email or user id")
    c.add_argument("--tenant-id", default=None, help="optional; made from the name when left out")
    c.add_argument("--time-zone", default=None, help="e.g. Asia/Karachi; the server's own when left out")
    sub.add_parser("list", help="list the workspaces")
    a = p.parse_args(argv)
    if a.cmd == "list":
        for w in list_workspaces():
            print(f"{w['tenant_id']}  {w['tenant_name']}  time zone: {w['time_zone'] or '(server)'}  AI: "
                  f"{w['llm_mode']}{'' if w['active_flag'] else '  (inactive)'}")
        return 0
    try:
        tid = create_workspace(a.name, a.admin, tenant_id=a.tenant_id, time_zone=a.time_zone)
    except (ValueError, PermissionError) as exc:
        print(f"Not created: {exc}")
        return 1
    print(f"Created workspace {tid} ('{a.name}'). AI is off and no data values reach a model until you choose "
          f"otherwise (AI Configuration).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
