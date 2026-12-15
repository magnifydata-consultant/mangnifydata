"""
connections.py -- (step 1, block 2): creating and changing CONNECTIONS, ADMIN ONLY.

Every action that creates or changes a connection -- create, edit, set / replace its credential, test,
activate / deactivate -- lives here, takes the acting user, and REFUSES anyone who is not an active admin
(`app_user.role = 'admin'`) IN CODE (enforced on the server, like NotReviewedError; a page hiding a button
is not the protection). The create-connection screen (block 3) and the existing Connections-page actions call
these functions.

What is stored, and how
  * the connection's own fields -- name, engine (the registry id), role, host, port, database, scope (`schema`),
    TLS mode (`options.tls`, plus `options.tls_ca_file` for 'verify');
  * the LOGIN METHOD in `authentication_type`; its non-secret fields (a user name) in `username` or
    `options.login`; its SECRET fields encrypted: a password in `password` (as before), any other method's
    secrets as ONE encrypted value in `credential_secret`. Secrets are never returned by anything here -- only
    replaced. Without BYOD_CREDENTIAL_KEY nothing secret is saved (never plaintext).
  * who did what and when: `governance_audit_log` (action, actor, the non-secret change) and the engagement
    journal -- never a secret.

`describe()` is what anyone may see: engine, name, role, status, scope, TLS mode, login method, and whether a
credential is set -- never the credential.

(block 3) adds the rest of what the Connections page changes -- retention, the cardinality threshold, a
layer connection derived from another (a clone, credential included) -- the page's read model (`page_rows`,
`engine_choices`, `engine_form`), a test of values NOT yet saved (`test_unsaved`, the screen's "Test" before
"Save"), and a command line for installations where nobody can log in:

    python connections.py list       --tenant-id <t>
    python connections.py test       --tenant-id <t> --connection-id <c> --admin <email>
    python connections.py activate   --tenant-id <t> --connection-id <c> --admin <email>
    python connections.py deactivate --tenant-id <t> --connection-id <c> --admin <email>
    python connections.py set-password --tenant-id <t> --connection-id <c> --admin <email>   (asks; never echoed)
"""
from __future__ import annotations

import json
import editions
import re
import uuid
from typing import Any, Dict, List, Optional

import credential_security
import database
import engagement
import source
from engines import registry
import logging

logger = logging.getLogger("byod.connections")


class NotAdminError(PermissionError):
    """The acting user is not an active admin -- connections are created and changed by admins only."""


ROLES = ("SOURCE", "TARGET")
EDITABLE = ("connection_name", "host", "port", "database", "schema", "tls", "tls_ca_file",
            "consistent_reads")   # read every table of a profiling run in one snapshot (default on)


# ---------------------------------------------------------------------------
# Who may
# ---------------------------------------------------------------------------
def require_admin(actor: Optional[str]) -> Dict[str, Any]:
    """The active admin `actor` names (user id or email), or NotAdminError."""
    user = database.fetch_one(
        "SELECT user_id, email, role, active_flag FROM app_user WHERE user_id = :a OR lower(email) = lower(:a)",
        {"a": actor or ""}) if actor else None
    if not user or not user["active_flag"] or user["role"] != "admin":
        raise NotAdminError("Only an administrator can create or change connections.")
    return user


def _record(tenant_id: str, connection_id: Optional[str], action: str, actor: Dict[str, Any], summary: str,
            details: Optional[Dict[str, Any]] = None, kind: str = "note") -> None:
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, :a, :u, :d)",
                     {"t": tenant_id, "a": action, "u": actor["email"],
                      "d": json.dumps({"connection_id": connection_id, **(details or {})}, default=str)})
    engagement.record(tenant_id, kind, summary, source_key=f"connection:{connection_id}:{action}:{uuid.uuid4().hex[:10]}",
                      connection_id=connection_id, actor=actor["email"], details=details)


# ---------------------------------------------------------------------------
# Reading -- what anyone may see
# ---------------------------------------------------------------------------
def _row(connection_id: str, tenant_id: str) -> Dict[str, Any]:
    row = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                             {"c": connection_id, "t": tenant_id})
    if not row:
        raise ValueError(f"No connection '{connection_id}' in this workspace.")
    return row


def describe(connection_id: str, tenant_id: str) -> Dict[str, Any]:
    """A connection as anyone may see it -- never a secret."""
    r = _row(connection_id, tenant_id)
    try:
        eng = registry.resolve(r["type"])
        engine_name = eng.name
    except registry.UnknownEngine:
        eng, engine_name = None, r["type"]
    opts = source.connection_options(r)
    method = source.login_method_of(r)
    return {
        "connection_id": r["connection_id"], "connection_name": r["connection_name"], "engine": engine_name,
        "role": r.get("connection_role") or "SOURCE", "active": bool(r["active_flag"]), "host": r.get("host"),
        "port": r.get("port"), "database": r.get("database"),
        "scope": eng.default_scope(r) if eng else r.get("schema"),
        "tls": opts.get("tls") or "not set (the driver's default)", "login_method": method,
        "ssh": (f"{opts['ssh'].get('username')}@{opts['ssh'].get('host')}:{opts['ssh'].get('port')} -- "
                + ("key accepted" if opts["ssh"].get("host_key_fingerprint") else "key NOT accepted yet"))
               if opts.get("ssh") else None,
        "user_name": r.get("username") if method in ("password", "key_pair") else (opts.get("login") or {}).get("client_id"),
        "credential_set": bool(r.get("password") if method == "password" else r.get("credential_secret")),
        "credential_encrypted": credential_security.is_encrypted(r.get("password") if method == "password"
                                                                 else r.get("credential_secret")),
    }


# ---------------------------------------------------------------------------
# Checks shared by create and edit
# ---------------------------------------------------------------------------
def _check_tls(eng: registry.Engine, tls: Optional[str], ca_file: Optional[str]) -> None:
    if tls is None:
        if ca_file:
            raise ValueError("A certificate authority file is only used with TLS mode 'verify'.")
        return
    if tls not in eng.transport.tls_modes:
        raise ValueError(f"TLS mode '{tls}' is not offered for {eng.name} "
                         f"(offered: {', '.join(eng.transport.tls_modes) or 'none yet'}).")
    if ca_file and tls != "verify":
        raise ValueError("A certificate authority file is only used with TLS mode 'verify'.")


def _duplicates(tenant_id: str, eng: registry.Engine, host: Any, port: Any, db: Any, scope: Any,
                exclude: Optional[str] = None) -> List[str]:
    # an inactive connection is not a duplicate
    rows = database.fetch_all("SELECT * FROM connection_metadata WHERE tenant_id = :t AND connection_id <> :x "
                              "AND active_flag IS TRUE",
                              {"t": tenant_id, "x": exclude or ""})
    out = []
    for r in rows:
        try:
            other = registry.resolve(r["type"])
        except registry.UnknownEngine:
            continue
        if (other.id == eng.id and (r.get("host") or "").lower() == (host or "").lower()
                and int(r.get("port") or other.transport.default_port or 0) == int(port or eng.transport.default_port or 0)
                and (r.get("database") or "") == (db or "") and other.default_scope(r) == scope):
            out.append(r["connection_name"])
    return out


def _new_id(tenant_id: str, name: str) -> str:
    base = "conn_" + (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40] or "connection")
    cid, n = base, 1
    while database.fetch_one("SELECT 1 FROM connection_metadata WHERE connection_id = :c", {"c": cid}):
        n += 1
        cid = f"{base}_{n}"
    return cid


def _credential_columns(eng: registry.Engine, method: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """The columns a credential is stored in -- secrets encrypted, never plaintext."""
    if method not in eng.transport.login_methods:
        raise ValueError(f"The login method '{method}' is not offered for {eng.name} "
                         f"(offered: {', '.join(eng.transport.login_methods)}).")
    lm = registry.LOGIN_METHODS[method]
    unknown = set(fields) - {f.name for f in lm.fields}
    if unknown:
        raise ValueError(f"Not a field of '{lm.label}': {', '.join(sorted(unknown))}.")
    missing = [f.label for f in lm.fields if f.required and not (fields.get(f.name) or "").strip()]
    if missing:
        raise ValueError(f"Missing for '{lm.label}': {', '.join(missing)}.")
    try:
        if method == "password":
            return {"authentication_type": "password", "username": fields["username"].strip(),
                    "password": credential_security.encrypt_credential(fields["password"]),
                    "credential_secret": None, "_login": None}
        secrets = {k: fields[k] for k in lm.secret_fields if fields.get(k)}
        plain = {k: fields[k].strip() for k in lm.plain_fields if fields.get(k)}
        return {"authentication_type": method, "username": plain.get("username"), "password": None,
                "credential_secret": credential_security.encrypt_secret_fields(secrets), "_login": plain}
    except (RuntimeError, ValueError) as exc:  # no key (RuntimeError) or a malformed one (ValueError)
        if isinstance(exc, ValueError) and "Fernet key" not in str(exc):
            raise
        raise ValueError("Credentials cannot be saved: BYOD_CREDENTIAL_KEY is not set on the server, or it is not "
                         "a valid key.") from None


# ---------------------------------------------------------------------------
# The actions -- admin only
# ---------------------------------------------------------------------------
def create_connection(tenant_id: str, actor: str, *, name: str, engine: str, host: Optional[str], database_name: str,
                      credential: Dict[str, Any], login_method: str = "password", role: str = "SOURCE",
                      port: Optional[int] = None, schema: Optional[str] = None, tls: Optional[str] = "default",
                      tls_ca_file: Optional[str] = None, test: bool = True,
                      extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Create a connection. TLS 'default' = the engine's default for NEW connections (on). Saved even when
    the test fails (an admin may still need to open a firewall); the test result is returned and journaled.
    Returns {connection_id, warnings, test}."""
    admin = require_admin(actor)
    if not database.fetch_one("SELECT 1 FROM tenant_metadata WHERE tenant_id = :t", {"t": tenant_id}):
        raise ValueError(f"No workspace '{tenant_id}'.")
    try:
        eng = registry.resolve(engine)
    except registry.UnknownEngine:
        raise ValueError(f"'{engine}' is not a database type this installation knows.") from None
    name = (name or "").strip()
    if not name:
        raise ValueError("A connection needs a name.")
    role = (role or "SOURCE").upper()
    if role not in ROLES:
        raise ValueError("The role is SOURCE or TARGET.")
    if role == "TARGET" and not editions.enabled("landing_targets"):
        raise ValueError("A target connection is part of the full version; this edition lands data to files on "
                         "this machine.")
    values = {"host": (host or "").strip() or None, "database": (database_name or "").strip() or None,
              "schema": (schema or "").strip() or None,
              "port": int(port) if port not in (None, "") else eng.transport.default_port}
    extra_vals = {f.name: (str((extra or {}).get(f.name) or "").strip() or None)
                  for f in eng.transport.fields if not f.column}           # e.g. a Snowflake account
    missing = [f.label for f in eng.transport.fields if f.required and
               not (values.get(f.name) if f.column else extra_vals.get(f.name))]
    if missing:
        raise ValueError(f"Missing: {', '.join(missing)}.")
    if tls == "default":
        tls = eng.transport.tls_new_default
    _check_tls(eng, tls, tls_ca_file)
    cred = _credential_columns(eng, (login_method or "password").strip().lower(), credential or {})
    opts: Dict[str, Any] = {k: v for k, v in extra_vals.items() if v}
    if tls:
        opts["tls"] = tls
    if tls_ca_file:
        opts["tls_ca_file"] = tls_ca_file
    if cred.pop("_login"):
        opts["login"] = {k: v for k, v in credential.items() if k in registry.LOGIN_METHODS[cred["authentication_type"]].plain_fields}
    probe = {**values, "type": eng.id}
    warnings = []
    dup = _duplicates(tenant_id, eng, values["host"], values["port"], values["database"], eng.default_scope(probe))
    if dup:
        warnings.append(f"This workspace already has a connection to the same server, database and scope: "
                        f"{', '.join(dup)}.")
    cid = _new_id(tenant_id, name)
    database.execute(
        """INSERT INTO connection_metadata (connection_id, tenant_id, connection_name, type, host, port, database,
               schema, username, password, authentication_type, credential_secret, options, connection_role,
               active_flag)
           VALUES (:cid, :t, :name, :type, :host, :port, :db, :schema, :username, :password, :auth, :secret, :opts,
                   :role, TRUE)""",
        {"cid": cid, "t": tenant_id, "name": name, "type": eng.id, "host": values["host"], "port": values["port"],
         "db": values["database"], "schema": values["schema"], "username": cred["username"],
         "password": cred["password"], "auth": cred["authentication_type"], "secret": cred["credential_secret"],
         "opts": json.dumps(opts) if opts else None, "role": role})
    _record(tenant_id, cid, "connection_created", admin,
            f"Connection '{name}' created ({eng.name}, {role}) by {admin['email']}.",
            {"engine": eng.id, "role": role, "host": values["host"], "database": values["database"],
             "scope": values["schema"], "tls": tls, "login_method": cred["authentication_type"]})
    result = {"connection_id": cid, "warnings": warnings, "test": None}
    if test:
        result["test"] = test_connection(cid, tenant_id, actor)
    return result


def _on_off(v: Any) -> bool:
    """a yes / no setting from a form, the command line or code."""
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t in ("on", "yes", "true", "1"):
        return True
    if t in ("off", "no", "false", "0"):
        return False
    raise ValueError(f"Use on or off, not '{v}'.")


def update_connection(connection_id: str, tenant_id: str, actor: str, **changes: Any) -> Dict[str, Any]:
    """Change a connection's own fields (EDITABLE). A credential is changed with set_credential, the active state
    with set_active. Records each field's old and new value (none of them secret)."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    bad = set(changes) - set(EDITABLE)
    if bad:
        raise ValueError(f"Cannot be changed here: {', '.join(sorted(bad))}.")
    eng = registry.resolve(r["type"])
    opts = source.connection_options(r)
    new_tls = changes.get("tls", opts.get("tls")) or None
    new_ca = changes.get("tls_ca_file", opts.get("tls_ca_file")) or None
    if "tls" in changes and new_tls != "verify" and "tls_ca_file" not in changes:
        new_ca = None
    _check_tls(eng, new_tls, new_ca)
    cols: Dict[str, Any] = {}
    for k in ("connection_name", "host", "port", "database", "schema"):
        if k in changes:
            v = changes[k]
            v = (int(v) if v not in (None, "") else None) if k == "port" else ((v or "").strip() or None)
            if k == "connection_name" and not v:
                raise ValueError("A connection needs a name.")
            cols[k] = v
    for f in eng.transport.fields:
        if f.required and f.name in cols and not cols[f.name]:
            raise ValueError(f"Missing: {f.label}.")
    old_consistent = opts.get("consistent_reads", True) is not False
    new_consistent = (_on_off(changes["consistent_reads"]) if "consistent_reads" in changes else old_consistent)
    opts = {k: v for k, v in opts.items() if k not in ("tls", "tls_ca_file", "consistent_reads")}
    if new_tls:
        opts["tls"] = new_tls
    if new_ca:
        opts["tls_ca_file"] = new_ca
    if not new_consistent:
        opts["consistent_reads"] = False          # stored only when switched OFF (on is the default)
    old = source.connection_options(r)
    changed = {k: [r.get(k), v] for k, v in cols.items() if r.get(k) != v}
    for k, v in (("tls", new_tls), ("tls_ca_file", new_ca)):
        if old.get(k) != v:
            changed[k] = [old.get(k), v]
    if old_consistent != new_consistent:
        changed["consistent_reads"] = [old_consistent, new_consistent]
    if not changed:
        return {"connection_id": connection_id, "changed": {}, "warnings": []}
    sets = ", ".join(f"{k} = :{k}" for k in cols)
    database.execute(f"UPDATE connection_metadata SET {sets + ', ' if sets else ''}options = :opts, updated_at = now() "
                     "WHERE connection_id = :cid AND tenant_id = :t",
                     {**cols, "opts": json.dumps(opts) if opts else None, "cid": connection_id, "t": tenant_id})
    merged = {**r, **cols}
    warnings = []
    dup = _duplicates(tenant_id, eng, merged.get("host"), merged.get("port"), merged.get("database"),
                      eng.default_scope(merged), exclude=connection_id)
    if dup:
        warnings.append(f"Another connection points to the same server, database and scope: {', '.join(dup)}.")
    _record(tenant_id, connection_id, "connection_updated", admin,
            f"Connection '{merged['connection_name']}' changed by {admin['email']}: {', '.join(sorted(changed))}.",
            {"changed": changed})
    return {"connection_id": connection_id, "changed": changed, "warnings": warnings}


def set_credential(connection_id: str, tenant_id: str, actor: str, login_method: str,
                   fields: Dict[str, Any]) -> Dict[str, Any]:
    """Set or REPLACE a connection's credential (and possibly its login method). The previous secret is
    overwritten, never returned; the record says which method was set, never a value."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    eng = registry.resolve(r["type"])
    method = (login_method or "password").strip().lower()
    cred = _credential_columns(eng, method, fields or {})
    login = cred.pop("_login")
    opts = source.connection_options(r)
    opts.pop("login", None)
    if login:
        opts["login"] = login
    database.execute(
        """UPDATE connection_metadata SET authentication_type = :auth, username = :username, password = :password,
               credential_secret = :secret, options = :opts, updated_at = now()
           WHERE connection_id = :cid AND tenant_id = :t""",
        {"auth": cred["authentication_type"], "username": cred["username"], "password": cred["password"],
         "secret": cred["credential_secret"], "opts": json.dumps(opts) if opts else None,
         "cid": connection_id, "t": tenant_id})
    _record(tenant_id, connection_id, "connection_credential_replaced", admin,
            f"Credential of connection '{r['connection_name']}' replaced by {admin['email']} "
            f"(login method: {registry.LOGIN_METHODS[method].label}).", {"login_method": method})
    return {"connection_id": connection_id, "login_method": method}


def test_connection(connection_id: str, tenant_id: str, actor: str) -> Dict[str, Any]:
    """Test a connection (source.test_connection: plain words, read-only) and record the outcome."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    res = source.test_connection(r)
    _record(tenant_id, connection_id, "connection_tested", admin,
            f"Connection '{r['connection_name']}' tested by {admin['email']}: {res['message']}"
            + (f" Warnings: {' '.join(res['warnings'])}" if res["warnings"] else ""),
            {"ok": res["ok"], "problem": res["problem"], "encrypted": res["encrypted"], "can_write": res["can_write"]},
            kind="outcome" if res["ok"] else "problem")
    return res


def set_active(connection_id: str, tenant_id: str, actor: str, active: bool) -> Dict[str, Any]:
    """Activate or deactivate a connection (toggle, now admin-only in code)."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    if bool(r["active_flag"]) == bool(active):
        return {"connection_id": connection_id, "active": bool(active), "changed": False}
    database.execute("UPDATE connection_metadata SET active_flag = :a, updated_at = now() "
                     "WHERE connection_id = :c AND tenant_id = :t", {"a": bool(active), "c": connection_id, "t": tenant_id})
    word = "activated" if active else "deactivated"
    _record(tenant_id, connection_id, f"connection_{word}", admin,
            f"Connection '{r['connection_name']}' {word} by {admin['email']}.")
    return {"connection_id": connection_id, "active": bool(active), "changed": True}


# ---------------------------------------------------------------------------
# the rest of the Connections page's actions (admin only)
# ---------------------------------------------------------------------------
def set_retention(connection_id: str, tenant_id: str, actor: str, retention_days: Optional[int]) -> Dict[str, Any]:
    """How long landed data of a SOURCE is kept: None = forever, 0 = purge right after use."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    if (r.get("connection_role") or "SOURCE") != "SOURCE":
        raise ValueError("Retention only applies to SOURCE connections.")
    if retention_days is not None and (not isinstance(retention_days, int) or retention_days < 0):
        raise ValueError("Retention days must be blank (keep forever) or a whole number (0 = purge immediately).")
    if r.get("retention_days") == retention_days:
        return {"connection_id": connection_id, "changed": False}
    database.execute("UPDATE connection_metadata SET retention_days = :v, updated_at = now() WHERE connection_id = :c "
                     "AND tenant_id = :t", {"v": retention_days, "c": connection_id, "t": tenant_id})
    _record(tenant_id, connection_id, "connection_retention_set", admin,
            f"Retention of '{r['connection_name']}' set to "
            f"{'keep forever' if retention_days is None else str(retention_days) + ' day(s)'} by {admin['email']}.",
            {"old": r.get("retention_days"), "new": retention_days})
    return {"connection_id": connection_id, "changed": True}


def set_cardinality_threshold(connection_id: str, tenant_id: str, actor: str, value: Optional[int]) -> Dict[str, Any]:
    """The connection tier of the low-cardinality threshold cascade; None = use the workspace default."""
    import metadata
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    if r.get("low_cardinality_threshold") == value:
        return {"connection_id": connection_id, "changed": False}
    metadata.update_connection_fields(connection_id, updated_by=admin["email"], low_cardinality_threshold=value)
    _record(tenant_id, connection_id, "connection_threshold_set", admin,
            f"Low-cardinality threshold of '{r['connection_name']}' set to "
            f"{'the workspace default' if value is None else value} by {admin['email']}.",
            {"old": r.get("low_cardinality_threshold"), "new": value})
    return {"connection_id": connection_id, "changed": True}


def derive_connection(tenant_id: str, actor: str, base_connection_id: str, schema: str,
                      new_connection_id: str) -> str:
    """A layer connection: a copy of another connection (its credential included) with another schema."""
    import metadata
    admin = require_admin(actor)
    base = _row(base_connection_id, tenant_id)
    cid = metadata.clone_connection_with_schema(tenant_id, base_connection_id, schema, new_connection_id)
    _record(tenant_id, cid, "connection_derived", admin,
            f"Connection '{cid}' derived from '{base['connection_name']}' with schema '{schema}' by {admin['email']}.",
            {"from": base_connection_id, "schema": schema})
    return cid


# ---------------------------------------------------------------------------
# what the page shows
# ---------------------------------------------------------------------------
def last_tests(tenant_id: str) -> Dict[str, Dict[str, Any]]:
    """The latest recorded test per connection: when, by whom, ok / problem."""
    out: Dict[str, Dict[str, Any]] = {}
    for r in database.fetch_all("SELECT details, actor, created_at FROM governance_audit_log WHERE tenant_id = :t AND "
                                "action = 'connection_tested' ORDER BY created_at DESC, audit_id DESC", {"t": tenant_id}):
        try:
            d = json.loads(r["details"] or "{}")
        except ValueError:
            continue
        cid = d.get("connection_id")
        if cid and cid not in out:
            out[cid] = {"ok": d.get("ok"), "problem": d.get("problem"), "encrypted": d.get("encrypted"),
                        "can_write": d.get("can_write"), "at": r["created_at"], "by": r["actor"],
                        "message": source.PLAIN_FAILURES.get(d.get("problem"), "The connection works.")
                        if not d.get("ok") else "The connection works."}
    return out


def page_rows(tenant_id: str) -> List[Dict[str, Any]]:
    """Every connection of the workspace as the Connections page shows it -- describe() plus counts and settings.
    No secret is in these rows (the page never receives one)."""
    tests = last_tests(tenant_id)
    rows = database.fetch_all(
        "SELECT c.connection_id, c.retention_days, c.low_cardinality_threshold, c.created_at, "
        "COUNT(t.table_id) AS table_count FROM connection_metadata c LEFT JOIN table_metadata t "
        "ON t.connection_id = c.connection_id AND t.active_flag = TRUE WHERE c.tenant_id = :t "
        "GROUP BY c.connection_id ORDER BY c.connection_name", {"t": tenant_id})
    out = []
    for r in rows:
        d = describe(r["connection_id"], tenant_id)
        d.update(table_count=r["table_count"], retention_days=r["retention_days"],
                 low_cardinality_threshold=r["low_cardinality_threshold"], last_test=tests.get(r["connection_id"]),
                 system=d["engine"] == "local_landing")
        out.append(d)
    return out


def engine_choices() -> List[Dict[str, Any]]:
    """Every engine of the registry for the create screen, with its level statuses -- offered or not, and why."""
    out = []
    for e in registry.all_engines():
        offered = e.status_of("L1").state != registry.NOT_OFFERED
        levels = [{"level": lv, "what": registry.LEVELS[lv], "state": e.status_of(lv).state,
                   "note": e.status_of(lv).note} for lv in registry.LEVELS]
        ready = all(e.status_of(lv).state == registry.VERIFIED for lv in ("L1", "L2"))
        out.append({"id": e.id, "name": e.name, "family": e.family, "tier": e.tier, "offered": offered,
                    "levels": levels,
                    **_plain_card(offered, ready, [CAPABILITY_WORDS[lv] for lv in registry.LEVELS
                                                   if e.status_of(lv).state != registry.NOT_OFFERED])})
    # SaaS apps -- one card, its levels are the apps
    apps = list(registry.API_SOURCES.values())
    out.append({"id": "saas", "name": "SaaS apps (Dynamics 365, SAP, Salesforce, HubSpot, OData)", "family": "saas",
                "tier": 0, "offered": True, "href": "/api-connections/new",
                "levels": [{"level": k.upper()[:7], "what": a.name, "state": a.status.state, "note": a.status.note}
                           for k, a in registry.API_SOURCES.items()],
                **_plain_card(True, any(a.status.state == registry.VERIFIED for a in apps),
                              [a.name for a in apps if a.status.state != registry.NOT_OFFERED])})
    # files are their own family -- one card, its levels are the formats and locations
    kinds = list(registry.FORMATS.values()) + list(registry.LOCATIONS.values())
    out.append({"id": "files", "name": "Files (CSV, Excel, Parquet)", "family": "files", "tier": 0, "offered": True,
                "href": "/files/new",
                "levels": [{"level": k.upper()[:7], "what": f.name, "state": f.status.state, "note": f.status.note}
                           for k, f in list(registry.FORMATS.items()) + list(registry.LOCATIONS.items())],
                **_plain_card(True, any(f.status.state == registry.VERIFIED for f in kinds),
                              [f.name for f in kinds if f.status.state != registry.NOT_OFFERED])})
    return out


# what the New connection screen says about each card -- plain words, never the registry's level
# codes or its test notes (those stay in the registry for the honest status table and the tests).
CAPABILITY_WORDS = {
    "L1": "Connect and test",
    "L2": "Read tables and columns",
    "L3": "Read comments, views and rules",
    "L4": "Profile the data",
    "L5": "Load data into it",
}
AVAILABILITY = {
    "ready": ("Ready", ""),
    "preview": ("Preview", "Not yet confirmed on a real server of this kind."),
    "unavailable": ("Not available yet", ""),
}


def _plain_card(offered: bool, ready: bool, can_do: List[str]) -> Dict[str, Any]:
    key = "unavailable" if not offered else ("ready" if ready else "preview")
    label, hint = AVAILABILITY[key]
    return {"availability": key, "availability_label": label, "availability_hint": hint,
            "can_do": can_do if offered else []}


def engine_form(engine_id: str) -> Dict[str, Any]:
    """What the create screen asks for one engine: its connection fields, login methods with their fields, TLS."""
    e = registry.resolve(engine_id)
    return {
        "id": e.id, "name": e.name, "default_port": e.transport.default_port,
        "fields": [vars(f) for f in e.transport.fields],
        "login_methods": [{"id": m, "label": registry.LOGIN_METHODS[m].label,
                           "fields": [vars(f) for f in registry.LOGIN_METHODS[m].fields]}
                          for m in e.transport.login_methods],
        "tls_modes": [{"id": m, "label": registry.TLS_MODES[m]} for m in e.transport.tls_modes],
        "tls_default": e.transport.tls_new_default, "tls_note": e.transport.tls,
        "scope": e.scope,
    }


def test_unsaved(tenant_id: str, actor: str, *, engine: str, host: Optional[str], database_name: Optional[str],
                 credential: Dict[str, Any], login_method: str = "password", port: Optional[int] = None,
                 schema: Optional[str] = None, tls: Optional[str] = None, tls_ca_file: Optional[str] = None,
                 role: str = "SOURCE", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The screen's "Test" BEFORE "Save": the same plain-words test on values that are not stored. The secret is
    encrypted in memory exactly as it would be stored, so the test goes the same way as the saved connection
    will. Nothing is written; nothing is recorded."""
    require_admin(actor)
    try:
        eng = registry.resolve(engine)
    except registry.UnknownEngine:
        raise ValueError(f"'{engine}' is not a database type this installation knows.") from None
    _check_tls(eng, tls, tls_ca_file)
    cred = _credential_columns(eng, (login_method or "password").strip().lower(), credential or {})
    opts = {k: v for k, v in (("tls", tls), ("tls_ca_file", tls_ca_file)) if v}
    opts.update({f.name: (extra or {}).get(f.name) for f in eng.transport.fields if not f.column and (extra or {}).get(f.name)})
    row = {"connection_id": "(not saved)", "type": eng.id, "host": (host or "").strip() or None,
           "port": int(port) if port not in (None, "") else eng.transport.default_port,
           "database": (database_name or "").strip() or None, "schema": (schema or "").strip() or None,
           "username": cred["username"], "password": cred["password"], "authentication_type": cred["authentication_type"],
           "credential_secret": cred["credential_secret"], "options": json.dumps(opts) if opts else None,
           "connection_role": role}
    return source.test_connection(row)


# ---------------------------------------------------------------------------
# Command line -- for installations where nobody can log
# ---------------------------------------------------------------------------
def _cli_create(a, getpass) -> int:
    """`connections.py create`: the arguments, plus every secret field of the login method ASKED (not shown)."""
    if not a.engine or not a.name:
        raise ValueError("create needs --engine and --name.")
    try:
        eng = registry.resolve(a.engine)
    except registry.UnknownEngine:
        raise ValueError(f"'{a.engine}' is not a database type this installation knows.") from None
    method = (a.login or eng.transport.login_methods[0]).strip().lower()
    if method not in eng.transport.login_methods:
        raise ValueError(f"{eng.name} logs in with: {', '.join(eng.transport.login_methods)}.")
    lm = registry.LOGIN_METHODS[method]
    credential: Dict[str, Any] = {}
    for f in lm.fields:
        if f.secret:
            credential[f.name] = getpass.getpass(f"{f.label} (not shown): ")
        elif f.name == "username" and a.user:
            credential[f.name] = a.user
        else:
            credential[f.name] = input(f"{f.label}: ").strip()
    r = create_connection(a.tenant_id, a.admin, name=a.name, engine=a.engine, host=a.host,
                          database_name=a.file or a.database or "", credential=credential, login_method=method,
                          role=a.role, port=a.port, schema=a.schema, tls=None if a.tls == "none" else a.tls,
                          test=not a.no_test)
    print(f"Created {r['connection_id']} ({eng.name}).")
    for w in r.get("warnings") or []:
        print(f"  WARNING: {w}")
    t = r.get("test")
    if t:
        print(f"  Test: {t.get('message')}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import getpass
    p = argparse.ArgumentParser(description="Connections -- changes are for administrators (--admin <email>).")
    p.add_argument("cmd", choices=["list", "create", "test", "activate", "deactivate", "set-password", "ssh-set",
                                   "ssh-accept", "ssh-remove", "consistent-reads-on", "consistent-reads-off"])
    # (.11): create -- the page's "new connection", here too; secrets are ASKED
    # (not shown), never taken from the command line
    p.add_argument("--engine", help="create: the database type, e.g. postgresql, mysql, sqlserver, oracle, sqlite")
    p.add_argument("--name", help="create: the connection's name")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--database", help="create: the database (for SQLite: the file path on the server)")
    p.add_argument("--file", help="create: SQLite -- the database file's path on the server (same as --database)")
    p.add_argument("--schema", help="create: the scope (schema) to read")
    p.add_argument("--role", default="SOURCE", help="create: SOURCE (default) or TARGET")
    p.add_argument("--login", help="create: the login method (default: the engine's first, e.g. password)")
    p.add_argument("--user", help="create: the user name (asked if needed and not given)")
    p.add_argument("--tls", default="default", help="create: TLS mode (default: the engine's default for new connections)")
    p.add_argument("--no-test", action="store_true", help="create: save without testing")
    p.add_argument("--ssh-host")
    p.add_argument("--ssh-port", type=int, default=22)
    p.add_argument("--ssh-user")
    p.add_argument("--ssh-key-file", help="a private key file instead of a password (the passphrase is asked)")
    p.add_argument("--fingerprint", help="ssh-accept: the SHA256:... fingerprint shown by the test")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id")
    p.add_argument("--admin", help="the email of an active administrator (app_user.role = admin)")
    a = p.parse_args(argv)
    if a.cmd == "list":
        for r in page_rows(a.tenant_id):
            t = r["last_test"]
            print(f"{r['connection_id']}: {r['connection_name']} -- {r['engine']}, {r['role']}, "
                  f"{'active' if r['active'] else 'inactive'}, TLS {r['tls']}, "
                  f"credential {'encrypted' if r['credential_encrypted'] else ('PLAINTEXT' if r['credential_set'] else 'none')}"
                  + (f"; last test {t['at']:%Y-%m-%d %H:%M}: {t['message']}" if t else ""))
        return 0
    if a.cmd == "create":
        try:
            return _cli_create(a, getpass)
        except NotAdminError as exc:
            print(f"REFUSED: {exc}")
            return 3
        except ValueError as exc:
            print(f"NOT DONE: {exc}")
            return 2
    if not a.connection_id:
        p.error("--connection-id is required")
    try:
        if a.cmd == "test":
            r = test_connection(a.connection_id, a.tenant_id, a.admin)
            print(r["message"] + (f" Jump host key: {r['ssh_fingerprint']}" if r.get("ssh_fingerprint") else ""))
            for w in r["warnings"]:
                print(f"  WARNING: {w}")
            return 0 if r["ok"] else 1
        if a.cmd in ("activate", "deactivate"):
            r = set_active(a.connection_id, a.tenant_id, a.admin, a.cmd == "activate")
            print(f"{a.connection_id}: {'active' if r['active'] else 'inactive'}"
                  + ("" if r["changed"] else " (no change)"))
            return 0
        if a.cmd == "ssh-set":
            if a.ssh_key_file:
                secret = {"private_key": open(a.ssh_key_file, encoding="utf-8").read(),
                          "private_key_passphrase": getpass.getpass("Key passphrase (empty if none, not shown): ")}
                method = "key_pair"
            else:
                secret, method = {"password": getpass.getpass("SSH password (not shown): ")}, "password"
            set_ssh_tunnel(a.connection_id, a.tenant_id, a.admin, host=a.ssh_host or "", port=a.ssh_port,
                           username=a.ssh_user or "", method=method, secret=secret)
            print(f"{a.connection_id}: goes through {a.ssh_user}@{a.ssh_host}:{a.ssh_port}. Now run test -- it shows the "
                  f"jump host's key fingerprint -- then ssh-accept --fingerprint <it>.")
            return 0
        if a.cmd == "ssh-accept":
            r = pin_ssh_host_key(a.connection_id, a.tenant_id, a.admin, a.fingerprint or "")
            print(f"{a.connection_id}: jump host key {r['fingerprint']} accepted.")
            return 0
        if a.cmd in ("consistent-reads-on", "consistent-reads-off"):
            r = update_connection(a.connection_id, a.tenant_id, a.admin, consistent_reads=a.cmd.endswith("-on"))
            print("Consistent reads " + ("ON" if a.cmd.endswith("-on") else "OFF") + " for this connection"
                  + ("." if r["changed"] else " (no change)."))
            return 0
        if a.cmd == "ssh-remove":
            r = remove_ssh_tunnel(a.connection_id, a.tenant_id, a.admin)
            print(f"{a.connection_id}: " + ("no longer goes through a jump host." if r["changed"] else "had no jump host."))
            return 0
        require_admin(a.admin)
        cur = _row(a.connection_id, a.tenant_id)
        user = input(f"User name [{cur.get('username') or ''}]: ").strip() or (cur.get("username") or "")
        pw = getpass.getpass("New password (not shown): ")
        set_credential(a.connection_id, a.tenant_id, a.admin, "password", {"username": user, "password": pw})
        print(f"{a.connection_id}: password replaced (stored encrypted).")
        return 0
    except NotAdminError as exc:
        print(f"REFUSED: {exc}")
        return 3
    except ValueError as exc:
        print(f"NOT DONE: {exc}")
        return 2



# ---------------------------------------------------------------------------
# an SSH jump host in front of a database (admin only)
# ---------------------------------------------------------------------------
def set_ssh_tunnel(connection_id: str, tenant_id: str, actor: str, *, host: str, username: str, method: str,
                   secret: Dict[str, Any], port: int = 22) -> Dict[str, Any]:
    """Put the connection behind an SSH jump host. method: password | key_pair; the secret (password, or private key
    + passphrase) is stored as ONE encrypted value; the host key must then be ACCEPTED (pin_ssh_host_key)."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    if method not in ("password", "key_pair"):
        raise ValueError("The SSH login is a password or a key pair.")
    need = ["password"] if method == "password" else ["private_key"]
    if not (host or "").strip() or not (username or "").strip() or any(not (secret.get(k) or "").strip() for k in need):
        raise ValueError("The jump host needs its address, a user name and the " + ("password." if method == "password"
                                                                                  else "private key."))
    try:
        enc = credential_security.encrypt_secret_fields({k: v for k, v in secret.items() if v})
    except (RuntimeError, ValueError):
        raise ValueError("Credentials cannot be saved: BYOD_CREDENTIAL_KEY is not set on the server, or it is not "
                         "a valid key.") from None
    opts = source.connection_options(r)
    old = opts.get("ssh") or {}
    same_host = old.get("host") == host.strip() and int(old.get("port") or 22) == int(port or 22)
    opts["ssh"] = {"host": host.strip(), "port": int(port or 22), "username": username.strip(), "method": method,
                   "secret": enc, "host_key_fingerprint": old.get("host_key_fingerprint") if same_host else None}
    database.execute("UPDATE connection_metadata SET options = :o, updated_at = now() WHERE connection_id = :c",
                     {"o": json.dumps(opts), "c": connection_id})
    _record(tenant_id, connection_id, "ssh_tunnel_set", admin,
            f"Connection '{r['connection_name']}' now goes through the SSH jump host {username}@{host}:{port} "
            f"(set by {admin['email']}).", {"host": host, "port": port, "username": username, "method": method})
    return {"connection_id": connection_id, "host_key_accepted": bool(opts["ssh"]["host_key_fingerprint"])}


def remove_ssh_tunnel(connection_id: str, tenant_id: str, actor: str) -> Dict[str, Any]:
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    opts = source.connection_options(r)
    if opts.pop("ssh", None) is None:
        return {"connection_id": connection_id, "changed": False}
    database.execute("UPDATE connection_metadata SET options = :o, updated_at = now() WHERE connection_id = :c",
                     {"o": json.dumps(opts), "c": connection_id})
    _record(tenant_id, connection_id, "ssh_tunnel_removed", admin,
            f"Connection '{r['connection_name']}' no longer goes through an SSH jump host ({admin['email']}).")
    return {"connection_id": connection_id, "changed": True}


def _ssh_fingerprint_now(ssh: Dict[str, Any]) -> str:
    """the jump host's key as it presents it now -- an unreachable host in plain words (the driver's detail
    goes to the server log only, never to a page)."""
    pass  # (full-version code removed in the open edition)


def ssh_host_key(connection_id: str, tenant_id: str, actor: str) -> Dict[str, Any]:
    """(the pages): ADMIN ONLY. The key the jump host presents NOW, the one accepted (if any), and whether they
    match -- for the person to compare with what the server's owner says before accepting. Nothing is changed."""
    require_admin(actor)
    ssh = source.connection_options(_row(connection_id, tenant_id)).get("ssh")
    if not ssh:
        raise ValueError("This connection does not go through an SSH jump host.")
    now = _ssh_fingerprint_now(ssh)
    accepted = ssh.get("host_key_fingerprint")
    return {"fingerprint": now, "accepted": accepted, "matches": bool(accepted) and accepted == now}


def pin_ssh_host_key(connection_id: str, tenant_id: str, actor: str, fingerprint: str) -> Dict[str, Any]:
    """Accept the jump host's key -- only the fingerprint it presents NOW; any other key is refused from then on."""
    admin = require_admin(actor)
    r = _row(connection_id, tenant_id)
    opts = source.connection_options(r)
    ssh = opts.get("ssh")
    if not ssh:
        raise ValueError("This connection does not go through an SSH jump host.")
    now = _ssh_fingerprint_now(ssh)
    if (fingerprint or "").strip() != now:
        raise ValueError(f"The jump host now presents {now}, not {fingerprint} -- nothing accepted.")
    prev = ssh.get("host_key_fingerprint")
    ssh["host_key_fingerprint"] = now
    database.execute("UPDATE connection_metadata SET options = :o, updated_at = now() WHERE connection_id = :c",
                     {"o": json.dumps(opts), "c": connection_id})
    _record(tenant_id, connection_id, "ssh_host_key_accepted", admin,
            f"SSH jump host key {now} accepted for '{r['connection_name']}' by {admin['email']}"
            + (f" (replacing {prev})" if prev else "") + ".", {"fingerprint": now, "previous": prev})
    return {"fingerprint": now, "previous": prev}


if __name__ == "__main__":  # pragma: no cover -- at the END: every function above is defined
    import sys
    sys.exit(main())
