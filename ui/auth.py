"""
auth.py
=======

Production Readiness Track PR-1 /: real
authentication for BYOD_UI, replacing the free-text "acting as" identity
that had no auth system behind it at all -- confirmed directly in
before this existed: "no login system exists... anyone can
type any role name."

Lives in BYOD_UI (not the BYOD backend) because this is specifically
about protecting the WEB APP -- the backend's own modules (database.py,
etc.) have no concept of "a logged-in person," and shouldn't; they're a
library, not a web service. `app_user`/`auth_config`, however, live in
the SAME `byod_manager` database the backend already owns (schema.sql),
since that's the one shared metadata store both projects already read
from -- this module just queries it via the backend's own `database`
module, the same way app.py already does everywhere else.

Deployment-level config, not per-tenant (for the
reasoning) -- one `auth_config` row controls which login methods are
available for this ENTIRE running BYOD_UI instance, regardless of which
tenant's data someone is currently viewing. Tenant SELECTION (which
tenant a logged-in person is looking at) is a completely separate,
pre-existing concept (get_active_tenant() in app.py) -- this module only
answers "who are you," not "which tenant's data do you want to see."

Three login methods, independently toggleable via `auth_config`:
  - Local password (bcrypt-hashed, never stored/logged in plaintext)
  - Google SSO (OIDC via authlib)
  - Microsoft SSO (OIDC via authlib, Azure AD / Microsoft Entra ID)

`role` on `app_user` deliberately reuses the SAME string space
`data_access_policy.role` already used for masking (per governance.py) --
real auth now POPULATES what was previously a free-typed role name in a
text input; no separate RBAC table was needed, the enforcement mechanism
already existed, it was just never fed a trustworthy identity before.
"""
from __future__ import annotations

import functools
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import os
import sys

# (.3): runnable on its own (`python ui/auth.py create-admin ...`) from any folder
# with no PYTHONPATH -- the backend is the folder above ui/ (BYOD_BACKEND_PATH still overrides).
_BACKEND = os.environ.get("BYOD_BACKEND_PATH") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import bcrypt  # noqa: E402
from flask import g, has_request_context, redirect, session, url_for  # noqa: E402

import database  # noqa: E402 -- the backend's shared DB access module (on the path via _BACKEND above)
import editions  # noqa: E402: sign-in settings are full-version

logger = logging.getLogger("byod_ui.auth")

# Routes reachable WITHOUT being logged in. Kept as a plain set here (not
# scattered across app.py as individual @app.route-level checks) so the
# allowlist is auditable in one place -- anyone reviewing "what can an
# unauthenticated person reach" reads this list, not every route.
PUBLIC_ROUTES = {
    "login", "login_password", "login_google", "login_google_callback",
    "login_microsoft", "login_microsoft_callback", "static",
}


# ---------------------------------------------------------------------------
# auth_config (deployment-level toggle row)
# ---------------------------------------------------------------------------
def get_auth_config() -> Dict[str, Any]:
    """
    Reads the single 'global' auth_config row, creating it with defaults
    (password enabled, both SSO providers disabled) if it doesn't exist
    yet -- so a fresh byod_manager database (schema applied, nothing else
    configured) still has a working login page rather than an error.

    the open edition has no sign-in settings table -- the fixed defaults.
    """
    row = dict(OPEN_AUTH_DEFAULTS)
    pass  # (full-version code removed in the open edition)
    return row


OPEN_AUTH_DEFAULTS = {"config_id": "global", "password_enabled": True, "google_sso_enabled": False,
                      "microsoft_sso_enabled": False}


NO_WAY_IN = ("Not saved: keep at least one way to sign in switched on -- password, or a single sign-on provider that "
             "is configured on this server. Otherwise nobody, administrators included, could sign in.")


def usable_sign_in(config: Dict[str, Any]) -> bool:
    """a USABLE way in -- password, or Google / Microsoft with its client id set on this server."""
    return bool(config.get("password_enabled")
                or (config.get("google_sso_enabled") and os.environ.get("BYOD_GOOGLE_CLIENT_ID"))
                or (config.get("microsoft_sso_enabled") and os.environ.get("BYOD_MICROSOFT_CLIENT_ID")
                    and microsoft_tenant_pinned()))   # Microsoft only with this organisation's tenant


def update_auth_config(**fields) -> None:
    """
    Admin-only (enforced at the route level, not here -- see app.py's
    admin_auth_config_route()). Only ever touches the three boolean
    toggle columns; never anything credential-shaped.
    """
    if not editions.enabled("sign_in"):
        raise ValueError("Sign-in settings are part of the full version.")
    pass  # (full-version code removed in the open edition)


# ---------------------------------------------------------------------------
# app_user
# ---------------------------------------------------------------------------
def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one(
        "SELECT * FROM app_user WHERE email = :email AND active_flag = TRUE", {"email": email.lower().strip()}
    )


def create_user(
    email: str,
    display_name: Optional[str] = None,
    password: Optional[str] = None,
    auth_provider: str = "local",
    sso_subject_id: Optional[str] = None,
    role: str = "analyst",
) -> str:
    """
    `password` is the PLAINTEXT password to hash-and-store -- NEVER pass
    an already-hashed value here, this function does the hashing. Leave
    `password` None for an SSO-only account (password_hash stays NULL;
    verify_password() will simply always fail for that account, which is
    correct -- it has no local password to check).
    """
    user_id = f"user_{uuid.uuid4().hex[:12]}"
    password_hash = None
    if password:
        password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    database.execute(
        "INSERT INTO app_user (user_id, email, display_name, password_hash, auth_provider, sso_subject_id, role) "
        "VALUES (:uid, :email, :name, :ph, :provider, :sub, :role)",
        {
            "uid": user_id, "email": email.lower().strip(), "name": display_name,
            "ph": password_hash, "provider": auth_provider, "sub": sso_subject_id, "role": role,
        },
    )
    return user_id


_STAND_IN: list = []


def _stand_in_hash() -> bytes:
    if not _STAND_IN:
        _STAND_IN.append(bcrypt.hashpw(uuid.uuid4().hex.encode("utf-8"), bcrypt.gensalt()))
    return _STAND_IN[0]


# password guessing is limited per address (lower case) -- for addresses with no account
# too. LOGIN_LIMIT wrong passwords within LOGIN_WINDOW_MINUTES block the address until the oldest of them is that old;
# refused attempts are recorded (`blocked`) but not counted, so a block always ends.
LOGIN_LIMIT = 5
LOGIN_WINDOW_MINUTES = 15


def _login_key(email: str) -> str:
    return (email or "").strip().lower()


def mask_email(email: str) -> str:
    """For the server log: enough to recognise an address, not the whole of it (u***@example.com)."""
    key = _login_key(email)
    name, _, domain = key.partition("@")
    return (name[:1] + "***@" + domain) if domain else "***"


def login_blocked(email: str) -> bool:
    row = database.fetch_one(
        "SELECT count(*) AS n FROM login_failure WHERE email_key = :e AND NOT blocked "
        "AND failed_at > now() - make_interval(mins => :m)", {"e": _login_key(email), "m": LOGIN_WINDOW_MINUTES})
    return bool(row) and int(row["n"]) >= LOGIN_LIMIT


def record_login_failure(email: str, blocked: bool = False) -> None:
    database.execute("INSERT INTO login_failure (email_key, blocked) VALUES (:e, :b)",
                     {"e": _login_key(email), "b": blocked})
    database.execute("DELETE FROM login_failure WHERE failed_at < now() - interval '1 day'")


def clear_login_failures(email: str) -> None:
    database.execute("DELETE FROM login_failure WHERE email_key = :e AND NOT blocked", {"e": _login_key(email)})


def verify_password(email: str, password: str) -> Optional[Dict[str, Any]]:
    """
    Returns the user row if email+password are valid AND the account has
    a local password set (SSO-only accounts have password_hash=NULL and
    will correctly always fail here, not silently succeed). Returns None
    on any failure -- deliberately the SAME error for "no such user" and
    "wrong password," so a login form can't be used to enumerate which
    emails have accounts.
    """
    user = get_user_by_email(email)
    if user is None or not user.get("password_hash"):
        # the same password check against a stand-in, so an unknown address takes as long as a
        # real one -- the timing no longer tells which addresses have accounts.
        bcrypt.checkpw(password.encode("utf-8"), _stand_in_hash())
        return None
    if bcrypt.checkpw(password.encode("utf-8"), user["password_hash"].encode("utf-8")):
        return user
    return None


# (Phase 1 QA): who single sign-on lets in. The user's decision (2026-10-23): INVITED people
# (an account an administrator created -- `python ui/auth.py invite <email>`) PLUS addresses in the domains listed in
# BYOD_SSO_ALLOWED_DOMAINS. Matched by the provider's id first; an invited account is bound to the first sign-on's id
# and refuses any other id for the same address; Google must say the address is verified; Microsoft must be this
# organisation's own tenant. Before: ANY Google / Microsoft account got a new analyst account, and Microsoft
# (`common`) matched existing users by e-mail alone -- the known "nOAuth" takeover pattern.
PUBLIC_MICROSOFT_TENANTS = {"", "common", "organizations", "consumers"}


class SignOnRefused(Exception):
    """A sign-on that must not log anyone in -- the message is one plain sentence for the login page."""


def sso_allowed_domains() -> set:
    return {d.strip().lower().lstrip("@") for d in (os.environ.get("BYOD_SSO_ALLOWED_DOMAINS") or "").split(",")
            if d.strip()}


def microsoft_tenant() -> str:
    return (os.environ.get("BYOD_MICROSOFT_TENANT_ID") or "").strip()


def microsoft_tenant_pinned() -> bool:
    return microsoft_tenant().lower() not in PUBLIC_MICROSOFT_TENANTS


def sign_on_user(provider: str, info: Dict[str, Any]) -> Dict[str, Any]:
    """The app_user a verified Google / Microsoft identity may sign in as -- or SignOnRefused."""
    name = "Google" if provider == "google" else "Microsoft"
    email = (info.get("email") or "").strip().lower()
    sub = str(info.get("sub") or "").strip()
    if not email or not sub:
        raise SignOnRefused(f"Sign-in with {name} did not complete -- try again.")
    if provider == "google" and info.get("email_verified") is not True:
        raise SignOnRefused("Your Google address is not verified -- verify it with Google, then try again.")
    if provider == "microsoft" and (not microsoft_tenant_pinned() or str(info.get("tid") or "") != microsoft_tenant()):
        raise SignOnRefused("This Microsoft account is not from this organisation's Microsoft tenant.")
    row = database.fetch_one("SELECT * FROM app_user WHERE auth_provider = :p AND sso_subject_id = :s",
                             {"p": provider, "s": sub})
    if row is None:
        row = database.fetch_one("SELECT * FROM app_user WHERE email = :e", {"e": email})
        if row is not None and row.get("sso_subject_id"):
            raise SignOnRefused(f"{email} already signs in with a different Google or Microsoft account.")
        if row is not None and row["active_flag"]:
            database.execute("UPDATE app_user SET auth_provider = :p, sso_subject_id = :s WHERE user_id = :u",
                             {"p": provider, "s": sub, "u": row["user_id"]})     # an invited account: bound now
            row = database.fetch_one("SELECT * FROM app_user WHERE user_id = :u", {"u": row["user_id"]})
    if row is not None:
        if not row["active_flag"]:
            raise SignOnRefused("This account has been switched off -- ask an administrator.")
        return row
    if email.rpartition("@")[2] in sso_allowed_domains():
        create_user(email, info.get("name") or email, auth_provider=provider, sso_subject_id=sub, role="analyst")
        return get_user_by_email(email)
    raise SignOnRefused(f"{email} has not been invited -- ask an administrator to invite you.")


def record_login(user_id: str) -> None:
    database.execute(
        "UPDATE app_user SET last_login_at = :now WHERE user_id = :uid",
        {"now": datetime.now(timezone.utc), "uid": user_id},
    )


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------
# (Phase 1 QA): the cookie only says WHICH user and WHICH session; who they are and
# their role come from app_user on every request. A session ends 12 hours after signing in; logging out raises the
# user's session number, so every copy of an earlier cookie stops working (on every device -- "sign out everywhere").
SESSION_HOURS = 12
_SESSION_KEYS = ("user_id", "user_email", "user_display_name", "user_role", "session_version", "login_at")


def log_in_session(user: Dict[str, Any]) -> None:
    for key in _SESSION_KEYS:
        session.pop(key, None)
    row = database.fetch_one("SELECT session_version FROM app_user WHERE user_id = :u", {"u": user["user_id"]})
    session.permanent = True                      # the cookie expires with the session (12 hours), not with the browser
    session["user_id"] = user["user_id"]
    session["user_email"] = user["email"]
    session["user_display_name"] = user.get("display_name") or user["email"]
    session["user_role"] = user["role"]           # kept for display only -- never trusted (current_user reads the database)
    session["session_version"] = int(row["session_version"]) if row else 1
    session["login_at"] = int(time.time())
    if has_request_context():
        g.pop("_auth_user", None)
    record_login(user["user_id"])


def log_out_session() -> None:
    uid = session.get("user_id")
    if uid:
        database.execute("UPDATE app_user SET session_version = session_version + 1 WHERE user_id = :u", {"u": uid})
    for key in _SESSION_KEYS:
        session.pop(key, None)
    if has_request_context():
        g.pop("_auth_user", None)


def _session_user() -> Optional[Dict[str, Any]]:
    """The signed-in person per the DATABASE, or None (and the user part of the cookie cleared) when the cookie is
    from before, older than SESSION_HOURS, ended by a logout, or the account is gone or switched off."""
    uid = session.get("user_id")
    if not uid:
        return None
    version, login_at = session.get("session_version"), session.get("login_at")
    user = None
    if isinstance(version, int) and isinstance(login_at, int) and 0 <= time.time() - login_at < SESSION_HOURS * 3600:
        row = database.fetch_one("SELECT user_id, email, display_name, role, active_flag, session_version FROM app_user "
                                 "WHERE user_id = :u", {"u": uid})
        if row and row["active_flag"] and int(row["session_version"]) == version:
            user = {"user_id": row["user_id"], "email": row["email"],
                    "display_name": row.get("display_name") or row["email"], "role": row["role"]}
    if user is None:
        for key in _SESSION_KEYS:
            session.pop(key, None)
    return user


def sign_in_disabled() -> bool:
    """BYOD_AUTH_DISABLED: tolerant of a stray space or a Windows line ending in the settings file
    (PowerShell can leave `true\r`, which used to read as "sign-in ON")."""
    return (os.environ.get("BYOD_AUTH_DISABLED") or "false").strip().lower() == "true"


LOCAL_ADMIN_ID = "local-admin"
LOCAL_ADMIN_EMAIL = "local-admin@localhost"


def local_admin_mode() -> bool:
    """the OPEN edition with sign-in off -- one person, at this
    machine, who IS the administrator.
    the main app gets the same mode ONLY when asked (BYOD_LOCAL_ADMIN=true with sign-in off)
    it is meant for teams and its port is published on the network, so without the setting sign-in off still means
    "nobody signed in". With sign-in ON the setting does nothing."""
    import editions
    if not sign_in_disabled():
        return False
    return bool(editions.IS_OPEN) or local_admin_requested()


def local_admin_requested() -> bool:
    """BYOD_LOCAL_ADMIN=true -- tolerant of a stray space or a Windows line ending, like BYOD_AUTH_DISABLED."""
    return (os.environ.get("BYOD_LOCAL_ADMIN") or "false").strip().lower() == "true"


def _local_admin() -> Dict[str, Any]:
    """The open edition's single administrator, recorded in app_user once (the admin checks read the database)."""
    database.execute(
        "INSERT INTO app_user (user_id, email, display_name, role, auth_provider, active_flag) "
        "VALUES (:u, :e, 'You (this machine)', 'admin', 'local', TRUE) ON CONFLICT (user_id) DO NOTHING",
        {"u": LOCAL_ADMIN_ID, "e": LOCAL_ADMIN_EMAIL})
    return {"user_id": LOCAL_ADMIN_ID, "email": LOCAL_ADMIN_EMAIL, "display_name": "You (this machine)", "role": "admin"}


def current_user() -> Optional[Dict[str, Any]]:
    if not has_request_context():
        return None
    if "_auth_user" not in g:
        # one database read per request, however often it is asked; the open edition's local administrator
        g._auth_user = _local_admin() if local_admin_mode() else _session_user()
    return g._auth_user


def login_required(view):
    """
    Decorator for individual routes. NOT the primary enforcement
    mechanism, though -- app.py's before_request hook (checking
    PUBLIC_ROUTES) is what actually gates every route by default, so a
    newly added route is protected unless explicitly allowlisted, rather
    than needing this decorator remembered on every single view function.
    This decorator exists for routes that need a clear, explicit,
    self-documenting marker independent of that global hook -- and as a
    second layer, not a substitute for it.
    """
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    """Like login_required, but also requires role == 'admin'."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return redirect(url_for("login"))
        if user["role"] != "admin":
            # the role is the DATABASE's (current_user); the refusal is one plain sentence on the
            # same page connections use (app.py's PermissionError handler), not the server's generic "Forbidden".
            raise PermissionError("Only an administrator can do this.")
        return view(*args, **kwargs)
    return wrapped


# ---------------------------------------------------------------------------
# CLI bootstrap -- same chicken-and-egg problem credential_security.py
# solved for its own domain: a fresh install has no way to create the
# FIRST user through a UI that now requires being logged in to reach.
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import getpass
    import sys

    if len(sys.argv) >= 3 and sys.argv[1] == "invite":
        # an account with no password -- its owner signs in with Google or Microsoft (bound then)
        role = sys.argv[3] if len(sys.argv) > 3 else "analyst"
        if role not in ("analyst", "admin"):
            print("The role is analyst or admin.")
            sys.exit(1)
        if database.fetch_one("SELECT 1 FROM app_user WHERE email = :e", {"e": sys.argv[2].strip().lower()}):
            print(f"'{sys.argv[2].strip().lower()}' already has an account.")
            sys.exit(1)
        create_user(sys.argv[2], role=role)
        print(f"Invited '{sys.argv[2].strip().lower()}' as {role} -- they sign in with Google or Microsoft.")
        sys.exit(0)
    if len(sys.argv) >= 3 and sys.argv[1] == "unblock":
        # lift a sign-in block now instead of waiting LOGIN_WINDOW_MINUTES (the history is kept).
        clear_login_failures(sys.argv[2])
        print(f"Sign-in for '{_login_key(sys.argv[2])}' is no longer blocked.")
        sys.exit(0)
    if len(sys.argv) < 2 or sys.argv[1] != "create-admin":
        print("Usage: python ui/auth.py create-admin <email> [display_name]\n"
              "       python ui/auth.py unblock <email>     (lift a sign-in block after too many wrong passwords)\n"
              "       python ui/auth.py invite <email> [analyst|admin]   (single sign-on: who may sign in)")
        sys.exit(1)

    email = sys.argv[2] if len(sys.argv) > 2 else input("Admin email: ").strip()
    name = sys.argv[3] if len(sys.argv) > 3 else input("Display name (optional): ").strip() or None
    if get_user_by_email(email):
        print(f"A user with email '{email}' already exists.")
        sys.exit(1)
    pw = getpass.getpass("Password: ")
    pw2 = getpass.getpass("Confirm password: ")
    if pw != pw2:
        print("Passwords did not match.")
        sys.exit(1)
    uid = create_user(email, display_name=name, password=pw, role="admin")
    print(f"Created admin user '{email}' (user_id={uid}).")
