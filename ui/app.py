"""
app.py
=======

Web UI for the BYOD (MagnifyData) platform. Since it lives in
`ui/` INSIDE the backend folder and runs in the same container and image
(served by gunicorn via docker/start_web.sh, port 5000); it imports the backend modules directly and
finds them as the folder above this one (BYOD_BACKEND_PATH still overrides).
Nothing in the backend imports from the UI.

Every page listed under DATA/TRUST/KNOWLEDGE that has a real backend module
(connection_metadata, table_metadata, schema_audit_log, semantic_*_metadata,
run_metadata/etl_run_logs) shows live queries against those tables --
nothing hardcoded, no mock numbers. Nav items with no backend yet
(Pipelines, Transformations, Data Quality, Lineage, Governance, Knowledge
Base, AI Assistant, Settings) route to a single honestly-labeled
placeholder page (`/mock/<name>`) rather than pretending to be real screens.

Run (from the backend folder):
    docker compose up -d                      # the container starts this app
    # or, outside Docker: pip install -r requirements.txt -r requirements-added.txt; python ui/app.py
Then visit http://localhost:5000
"""

from __future__ import annotations

from typing import Any, Dict, Optional  # names used in annotations

import os
import sys
import json
from datetime import datetime, timedelta, timezone
import re
import time
import tempfile
from urllib.parse import quote as _urlquote

# Make the BYOD backend importable. Must happen BEFORE importing database/
# semantic below.: the UI lives in `ui/` INSIDE the backend
# folder and runs in the same container, so the backend is simply the folder
# above this file. BYOD_BACKEND_PATH still overrides it (e.g. tests that point
# at another copy), but nothing has to set it any more.
_BACKEND_PATH = os.environ.get("BYOD_BACKEND_PATH") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_PATH not in sys.path:
    sys.path.insert(0, _BACKEND_PATH)
_UI_DIR = os.path.dirname(os.path.abspath(__file__))   # auth.py sits beside this file, however app.py is started
if _UI_DIR not in sys.path:
    sys.path.append(_UI_DIR)

from flask import Flask, render_template, request, redirect, url_for, session, abort, jsonify, send_file, Response
from werkzeug.utils import secure_filename

try:
    import editions   # first -- the conditional full-version imports below use it
    import database
    import asset_building
    import business_rules
    import credential_security
    import data_quality
    import explorer_service
    import explorer_target_resolver
    import facts_layer
    import flow_controller
    import governance
    import governed_context
    import implementation_runner
    import layer3_retrieval
    import layer4_assembly
    import layer5_execution
    # reference packs are full-version -- a default first, so the open edition sees "not available"
    link_reference_glossary = reference_glossary = reference_metric_pack = None
    pass  # (full-version code removed in the open edition)
    pass  # (full-version code removed in the open edition)
    import metadata
    import metrics
    import profiling
    import relationships
    import review_template
    import run_embeddings
    import security
    import semantic
    import setup_embedding_provider
    import source
    import suggest_business_rules
    import suggest_glossary_terms
    import suggest_metrics
    pass  # (full-version code removed in the open edition)
    import update_ai_layer
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        f"Could not import the BYOD backend from '{_BACKEND_PATH}'. "
        f"The UI runs from the backend folder's ui/ subfolder (DECISIONS.md #421); "
        f"if BYOD_BACKEND_PATH is set, it must name the folder containing database.py."
    ) from exc

from datetime import date as _date
from flask.json.provider import DefaultJSONProvider


class LocalTimeJSONProvider(DefaultJSONProvider):
    """every JSON reply shows a time as the workspace's database reads it.

    Flask's default turns a datetime into an HTTP date in GMT ("Thu, 01 Oct 2026 22:37:48 GMT"), so the
    Ask page showed a fact computed at 03:37 on 2 October (the database's own zone, +05:00) as the evening
    before. The database hands back each time already in ITS zone; this keeps that wall-clock time, in the
    same plain form the pages already use. One place for every JSON route (no page parses these strings).
    A date (a data value in a live answer) is its ISO form instead of a GMT midnight."""

    @staticmethod
    def default(o):
        if isinstance(o, datetime):
            if o != o:  # pandas' "no time" (NaT) is a datetime that cannot be formatted -> null
                return None
            return o.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(o, _date):
            return o.isoformat()
        return DefaultJSONProvider.default(o)

    def dumps(self, obj, **kwargs):
        """every JSON reply is STRICT JSON. Python writes a NaN / Infinity number as a bare word
        the browser cannot parse ("Unexpected token 'N'"), which broke the Explorer on an empty cell. A real NaN /
        Infinity is spelled out as text instead; allow_nan=False makes any miss fail here, in the server log, never
        silently in the browser."""
        kwargs.setdefault("allow_nan", False)
        return super().dumps(_json_safe(obj), **kwargs)


def _json_safe(o):
    """NaN / Infinity floats (numpy's too -- they are floats) -> "NaN" / "Infinity" / "-Infinity",
    through dicts, lists and tuples. Everything else is left to the provider."""
    if isinstance(o, float):
        if o != o:
            return "NaN"
        if o in (float("inf"), float("-inf")):
            return "Infinity" if o > 0 else "-Infinity"
        return o
    if isinstance(o, dict):
        return {k: _json_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_safe(v) for v in o]
    return o


app = Flask(__name__)
app.json = LocalTimeJSONProvider(app)
# PR-1 /: this is a REAL auth secret -- it signs the session cookie that carries a
# logged-in person's identity (user_id/email/role). (Phase 1 QA): there is NO built-in
# fallback any more -- a fixed value in this (public) source let anyone forge an administrator's session. A missing,
# short or published value stops the app at start with one plain sentence (the value itself is never printed).
_SECRET_KEY_MIN = 32
_PUBLISHED_KEYS = {"dev-only-not-for-production", "change-me" * 4, "changeme" * 4}   # values seen in old code / examples
_SECRET_KEY_HOW = ("Create one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\" -- put it in .env "
                   "as SECRET_KEY=<the value> and keep it the same between restarts.")


def _secret_key_or_stop() -> str:
    key = (os.environ.get("SECRET_KEY") or "").strip()
    if not key:
        problem = "SECRET_KEY is not set"
    elif key.lower() in _PUBLISHED_KEYS:
        problem = "SECRET_KEY is a published example value, which anyone can read"
    elif len(key) < _SECRET_KEY_MIN:
        problem = f"SECRET_KEY is too short ({len(key)} characters; at least {_SECRET_KEY_MIN})"
    else:
        return key
    raise SystemExit(f"MagnifyData cannot start: {problem}. It signs who is logged in. {_SECRET_KEY_HOW}")


app.secret_key = _secret_key_or_stop()
# a session lasts 12 hours (was Flask's default 31 days); auth.py also refuses a session
# older than that, so a copied cookie cannot be kept alive by its own requests.
from datetime import timedelta as _timedelta  # noqa: E402
app.config["PERMANENT_SESSION_LIFETIME"] = _timedelta(hours=12)
# the session cookie is not sent with a form posted FROM ANOTHER SITE (SameSite=Lax), so a
# malicious page cannot make a logged-in browser submit forms here. Top-level GET navigation (an SSO login's
# redirect back) still carries it. Plus a per-form token on the connection forms (_csrf_token / _require_csrf).
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)
# (Phase 3): HTTPS behind a reverse proxy. OFF by default -- a plain-HTTP local/demo install is
# unchanged. Set BYOD_BEHIND_HTTPS_PROXY=true when a proxy (nginx, Traefik, a cloud load balancer) terminates HTTPS in
# front: then the app trusts that proxy's X-Forwarded-Proto/Host (ProxyFix -- ONE proxy hop), builds https:// external
# URLs (so the Google/Microsoft sign-on callback is correct), marks the session cookie Secure, and sends HSTS.
BEHIND_HTTPS_PROXY = os.environ.get("BYOD_BEHIND_HTTPS_PROXY", "false").strip().lower() == "true"
if BEHIND_HTTPS_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["PREFERRED_URL_SCHEME"] = "https"


# (Phase 3): the baseline security headers on every response. The pages are server-rendered
# with inline scripts, inline handlers (onsubmit/onchange/onclick) and inline styles and load NOTHING from other
# origins, so the CSP allows inline script/style for THIS origin but locks the high-value directives (no plugins, no
# framing, forms only to us, no base-tag hijack). A nonce-based CSP (dropping 'unsafe-inline') would need every inline
# handler and style moved out -- a much larger change, left as future hardening.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    # (worker-src below: the Explorer's Monaco editor runs its language service in a Web Worker from a blob: URL --
    #  Allowed from this origin and blob only; Monaco is vendored in /static, no external origin.)
    "worker-src 'self' blob:; "
    "child-src 'self' blob:; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()"


@app.after_request
def _security_headers(resp):
    # stay on HTTPS, but only when actually served over HTTPS (behind the proxy).
    if BEHIND_HTTPS_PROXY and request.scheme == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    # the baseline headers on every response.
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    resp.headers.setdefault("Permissions-Policy", _PERMISSIONS_POLICY)
    # a signed-in page / data reply holds the customer's data -- tell the browser and any
    # proxy not to store it (so Back after logout cannot show it). The login page and static assets stay cacheable
    # (auth.current_user() is None there).
    if "Cache-Control" not in resp.headers and auth.current_user() is not None:
        resp.headers["Cache-Control"] = "no-store"
    return resp
# the largest request accepted (the file upload limit + room for the form) -- larger -> 413
app.config["MAX_CONTENT_LENGTH"] = int(float(os.environ.get("BYOD_FILES_MAX_UPLOAD_MB", "200")) * 1024 * 1024) + 1024 * 1024


def _csrf_token() -> str:
    """One random token per session, put in every connection form."""
    import secrets
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def _require_csrf() -> None:
    """A connection form must carry this session's token -- otherwise it did not come from our own page."""
    import hmac
    sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
    if not sent or not hmac.compare_digest(sent, session.get("_csrf") or ""):
        abort(400, description="This form has expired or did not come from this site -- reload the page and try again.")

import auth  # noqa: E402 -- must come after sys.path setup above (auth.py imports `database`)
from authlib.integrations.flask_client import OAuth  # noqa: E402

_oauth = OAuth(app)
# Both providers are registered unconditionally (registration is cheap and
# doesn't require the env vars to be set) -- auth.get_auth_config()'s
# toggles are what actually control whether the login page OFFERS these
# buttons, not whether they're registered. Attempting to actually use a
# provider whose client ID/secret env vars aren't set will fail loudly at
# that point, not silently here.
_oauth.register(
    name="google",
    client_id=os.environ.get("BYOD_GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("BYOD_GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)
_oauth.register(
    name="microsoft",
    client_id=os.environ.get("BYOD_MICROSOFT_CLIENT_ID"),
    client_secret=os.environ.get("BYOD_MICROSOFT_CLIENT_SECRET"),
    server_metadata_url=(
        f"https://login.microsoftonline.com/"
        f"{os.environ.get('BYOD_MICROSOFT_TENANT_ID', 'common')}/v2.0/.well-known/openid-configuration"
    ),
    client_kwargs={"scope": "openid email profile"},
)


@app.before_request
def _require_login():
    """
    PR-1: the actual enforcement mechanism -- every route is
    protected by default; a route must be explicitly listed in
    auth.PUBLIC_ROUTES (checked by Flask endpoint name, not URL path) to
    be reachable while logged out. This means a newly added route is
    SAFE BY DEFAULT (protected unless someone deliberately opts it out),
    the opposite of needing @auth.login_required remembered on every
    single view function.

    BYOD_AUTH_DISABLED: a full kill switch, separate from the auth_config table's
    per-method toggles -- those control which LOGIN METHODS are offered
    to someone who still has to log in; this bypasses the login
    requirement entirely, for local dev/testing convenience. Checked via
    a raw env var (not auth_config/the DB) so it works even before the
    schema's been applied or the DB is reachable at all -- it's meant to
    be the fastest, most reliable way back to pre-PR-1 open-access
    behavior, not a database-dependent setting. get_active_actor() simply
    returns None while this is on (nobody is "logged in"), same fallback
    every existing caller already handles as "unknown actor" -- this is
    NOT a return to the old free-text "acting as" field, which is gone
    for good; it's "no identity at all," the same as before that field
    ever existed.
    """
    if auth.sign_in_disabled():   # tolerant of a stray space / Windows line ending
        if auth.local_admin_mode() and (request.endpoint or "").startswith("login"):
            return redirect(url_for("overview"))   # the open edition has no sign-in page -- Home instead
        return None
    if request.endpoint in auth.PUBLIC_ROUTES or request.endpoint is None:
        return None
    if auth.current_user() is None:
        return redirect(url_for("login"))
    return None


# (Phase 1 QA): EVERY request that changes something carries the session's form token
# checked HERE, once, before any route runs (68 of 148 POST routes had no check). With login on or off; the sign-in
# and logout included. Registered right after the login gate, so a signed-out visitor is still sent to the login page.
_CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.before_request
def _csrf_gate():
    if request.method in _CSRF_METHODS:
        _require_csrf()
    return None


_FORM_OPEN = re.compile(r"<form\b[^>]*>", re.I)
_POSTS = re.compile(r"""\bmethod\s*=\s*["']?post\b""", re.I)
_ACTION = re.compile(r"""\baction\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)


def _posts_here(tag: str) -> bool:
    """A form that POSTS to THIS site (no action, or a path on this site) -- never one posting elsewhere."""
    if not _POSTS.search(tag):
        return False
    m = _ACTION.search(tag)
    action = next((g for g in m.groups() if g is not None), "") if m else ""
    return action == "" or (action.startswith("/") and not action.startswith("//")) or not re.match(r"^[a-z][a-z0-9+.-]*:|^//", action, re.I)


@app.after_request
def _add_form_token(resp):
    """every HTML page's forms that post to this site carry the token (added here, so a new form
    cannot forget it); forms posting elsewhere, JSON and streamed responses are left alone."""
    if resp.mimetype != "text/html" or resp.is_streamed or resp.direct_passthrough:
        return resp
    html = resp.get_data(as_text=True)
    if "<form" not in html.lower():
        return resp
    token = _csrf_token()
    out, pos = [], 0
    for m in _FORM_OPEN.finditer(html):
        out.append(html[pos:m.end()])
        pos = m.end()
        if _posts_here(m.group(0)):
            end = html.lower().find("</form", pos)
            body = html[pos:end if end != -1 else len(html)]
            if 'name="_csrf"' not in body and "name='_csrf'" not in body:
                out.append(f'<input type="hidden" name="_csrf" value="{token}">')
    out.append(html[pos:])
    resp.set_data("".join(out))
    return resp

# Descriptions shown on placeholder pages, pulled from the product vision doc
# sections so the placeholder still communicates real intent, not just "TODO."
_MOCK_DESCRIPTIONS = {
    "Pipelines": "Configurable source-to-raw data movement: load type (full/incremental/CDC), frequency, and run tracking with row counts and duration.",
    "Transformations": "dbt models built on top of ingested sources -- staging, intermediate, and mart layers with test results and lineage.",
    "Data Quality": "Completeness, uniqueness, validity, consistency, and freshness scores at the platform, table, and column level.",
    "Lineage": "Visual, node-based lineage from source through staging to marts and downstream dashboards/AI consumers.",
    "Governance": "PII column inventory, access policies, and classification enforcement -- who can see what, and why.",
    "Knowledge Base": "Upload PDFs/Word/Excel documents; extraction, chunking, embeddings, and retrieval (RAG) over unstructured knowledge.",
    "AI Assistant": "Natural-language question answering grounded in the metadata and semantic layer -- generates, validates, and explains SQL.",
    "Settings": "Tenant configuration, schema drift policies, notification routing, and user/role management.",
}


# ---------------------------------------------------------------------------
# Tenant context
# ---------------------------------------------------------------------------
# There is no login system yet, so "active tenant" is tracked in a signed
# session cookie rather than derived from an authenticated user -- this is
# a real limitation, not hidden: anyone can switch tenants via the dropdown.
# What IS real and enforced: once a tenant is "active," every list query is
# scoped to it (metadata.list_*/ingestion.list_* all REQUIRE tenant_id), and
# every table-specific route verifies the requested table_id actually
# belongs to the active tenant before doing anything with it -- see
# _require_tenant_table() below. That enforcement is real regardless of how
# "active tenant" gets set.
def get_active_tenant() -> Dict[str, Any]:
    tenants = metadata.list_tenants()
    if not tenants:
        abort(500, "No tenants exist in tenant_metadata -- create one before using this UI.")
    active_id = session.get("tenant_id")
    for t in tenants:
        if t["tenant_id"] == active_id:
            return t
    # No valid selection yet -- default to the first tenant and remember it.
    session["tenant_id"] = tenants[0]["tenant_id"]
    return tenants[0]


# the product's AI is shown as "Magnify Data Consultant". DISPLAY ONLY -- the database keeps
# its stored values ('llm', 'system:llm_suggestion', 'llm:<provider>/<model>', ...) unchanged, because logic,
# constraints and existing rows depend on them. Never apply this to a value that is
# sent back to the server (form values, URLs, ids) -- only to text a person reads.
CONSULTANT_NAME = "Magnify Data Consultant"
_LLM_ACTIONS = {"llm_description_run": f"{CONSULTANT_NAME} description run"}
_AN_LLM = re.compile(r"(?<![\w./-])(?:an|the) LLMs?(?![\w./_])", re.IGNORECASE)
_LLM_WORD = re.compile(r"(?<![\w./-])LLMs?(?![\w./_])", re.IGNORECASE)


def _public_failure(what, exc):
    """a page action that caught ANY error says '<what> did not complete.' with a server-log
    reference -- never the exception's own text (driver messages, SQL, HTTP bodies). The detail goes to the log."""
    import public_errors
    return public_errors.failed(what, exc)


import status_words  # noqa: E402: one status vocabulary, one outcome banner
app.jinja_env.filters["status"] = status_words.status_html
app.jinja_env.globals["notice"] = status_words.notice_html
# a page asks whether this edition has a feature (a feature switch, not an edition check)
app.jinja_env.globals["edition_has"] = editions.enabled


@app.template_filter("public")
def public_filter(value):
    """run output on a page never shows script names, file paths or code -- also for lines written
    before the fix and for the append-only journal (which cannot be rewritten)."""
    if not isinstance(value, str):
        return value
    import implementation_runner as _ir
    return _ir.public_text(value)


@app.template_filter("mdc")
def consultant_label(value):
    """'llm' and its stored forms -> "Magnify Data Consultant"; free text: the word LLM -> the name
    (identifiers such as llm_mode, test_llm_x.py, --no-llm and /ai-layer/llm-mode are left alone)."""
    if value is None or not isinstance(value, str):
        return value
    v = value.strip()
    low = v.lower()
    if low in ("llm", "system:llm", "system:llm_suggestion") or low.startswith("llm:"):
        return CONSULTANT_NAME
    if low in _LLM_ACTIONS:
        return _LLM_ACTIONS[low]
    return _LLM_WORD.sub(CONSULTANT_NAME, _AN_LLM.sub("the " + CONSULTANT_NAME, value))


@app.template_filter("duration")
def format_duration(seconds):
    """Human-readable duration for run/table timing (Runs screen,
    requested after the redesign -- total run time and per-table time,
    not just start/end timestamps). None means "still running" or
    "no timing captured" -- rendered as an em dash by the caller, not here."""
    if seconds is None:
        return None
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m"


def get_active_actor() -> Optional[str]:
    """
    PR-1 /: no longer a self-reported free-text
    string -- returns the REAL logged-in user's email, from a verified
    session set by auth.log_in_session() at actual login (password check
    or SSO callback), not a text field anyone could type into. Every
    caller of this function (semantic.py/governance.py/relationships.py/
    security.py's reviewed_by/approved_by/actor parameters) is unchanged
    by this -- they already just take whatever string they're given, so
    the upgrade from "self-reported" to "authenticated" required no
    change on their side, only here at the source.

    Still returns None if somehow called with nobody logged in (shouldn't
    happen given app.py's before_request gate, but kept defensive rather
    than assuming that invariant always holds).
    """
    user = auth.current_user()
    return user["email"] if user else None


@app.route("/login", methods=["GET"])
def login():
    if auth.current_user() is not None:
        return redirect(url_for("overview"))
    config = auth.get_auth_config()
    return render_template("login.html", config=config, error=request.args.get("error"))


@app.route("/login/password", methods=["POST"])
def login_password():
    config = auth.get_auth_config()
    if not config["password_enabled"]:
        # Config was toggled off between page load and submit, or a direct
        # POST bypassing the form -- fail closed, not silently accept it.
        return redirect(url_for("login", error="Password login is not enabled."))
    email = (request.form.get("email") or "").strip()
    password = request.form.get("password") or ""
    # too many wrong passwords for this address -> refused BEFORE the password check, with
    # the SAME message as a wrong password (nothing tells a guesser it is blocked, or that the address exists).
    if auth.login_blocked(email):
        auth.record_login_failure(email, blocked=True)
        app.logger.warning("Sign-in blocked for %s: %d wrong passwords within %d minutes", auth.mask_email(email),
                           auth.LOGIN_LIMIT, auth.LOGIN_WINDOW_MINUTES)
        return redirect(url_for("login", error="Invalid email or password."))
    user = auth.verify_password(email, password)
    if user is None:
        # Deliberately the SAME message whether the email doesn't exist or
        # the password is wrong -- see verify_password()'s own docstring.
        auth.record_login_failure(email)
        return redirect(url_for("login", error="Invalid email or password."))
    auth.clear_login_failures(email)
    auth.log_in_session(user)
    return redirect(url_for("overview"))


@app.route("/login/google")
def login_google():
    config = auth.get_auth_config()
    if not config["google_sso_enabled"]:
        return redirect(url_for("login", error="Google sign-in is not enabled."))
    redirect_uri = url_for("login_google_callback", _external=True)
    return _oauth.google.authorize_redirect(redirect_uri)


def _sign_on_callback(provider: str):
    """one path for both providers. The provider must still be switched on and usable;
    a broken, replayed or refused callback is one plain sentence (the details in the server log), never a server error;
    WHO may sign in is auth.sign_on_user's decision (invited people + listed domains, verified identities only)."""
    name = "Google" if provider == "google" else "Microsoft"
    if not auth.get_auth_config()[f"{provider}_sso_enabled"] or not auth.usable_sign_in({f"{provider}_sso_enabled": True}):
        return redirect(url_for("login", error=f"{name} sign-in is not enabled."))
    client = getattr(_oauth, provider)
    try:
        token = client.authorize_access_token()
        info = token.get("userinfo") or client.parse_id_token(token)
    except Exception:  # noqa: BLE001 -- an outside flow: a stale tab, a replayed link, a refusal at the provider
        app.logger.warning("%s sign-in callback failed", name, exc_info=True)
        return redirect(url_for("login", error=f"Sign-in with {name} did not complete -- try again."))
    try:
        user = auth.sign_on_user(provider, info)
    except auth.SignOnRefused as exc:
        app.logger.warning("%s sign-in refused: %s", name, exc)
        return redirect(url_for("login", error=str(exc)))
    auth.log_in_session(user)
    return redirect(url_for("overview"))


@app.route("/login/google/callback")
def login_google_callback():
    return _sign_on_callback("google")


@app.route("/login/microsoft")
def login_microsoft():
    config = auth.get_auth_config()
    if not config["microsoft_sso_enabled"]:
        return redirect(url_for("login", error="Microsoft sign-in is not enabled."))
    if not auth.microsoft_tenant_pinned():      # never every Microsoft account ("common")
        return redirect(url_for("login", error="Microsoft sign-in needs this organisation's own tenant id "
                                               "(BYOD_MICROSOFT_TENANT_ID) -- ask an administrator."))
    redirect_uri = url_for("login_microsoft_callback", _external=True)
    return _oauth.microsoft.authorize_redirect(redirect_uri)


@app.route("/login/microsoft/callback")
def login_microsoft_callback():
    return _sign_on_callback("microsoft")


@app.route("/logout", methods=["POST"])
def logout():
    auth.log_out_session()
    return redirect(url_for("login"))


# sign-in settings are full-version (the open edition has no sign-in)
pass  # (full-version code removed in the open edition)


def _require_tenant_table(table_id: str, tenant_id: str) -> Dict[str, Any]:
    """
    The actual enforcement point: 404s (not a revealing 403) if table_id
    doesn't belong to the active tenant, rather than trusting the caller.
    Every route that takes a table_id in the URL calls this FIRST.
    """
    if not metadata.table_belongs_to_tenant(table_id, tenant_id):
        abort(404)
    return database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})


# UI switches, both OFF by default for now.
#   BYOD_UI_CATALOG_EDITABLE=true -> the Data Catalog's edit controls come back
#   BYOD_UI_EXPLORER=true         -> the Explorer page comes back
# Hiding a control is not enough on its own, so _ui_feature_guard() also
# refuses the matching requests server-side.
CATALOG_EDITABLE = os.environ.get("BYOD_UI_CATALOG_EDITABLE", "false").lower() == "true"
EXPLORER_ENABLED = os.environ.get("BYOD_UI_EXPLORER", "false").lower() == "true"


@app.before_request
def _ui_feature_guard():
    path = request.path or ""
    if not EXPLORER_ENABLED and (path == "/explorer" or path.startswith("/explorer/")):
        abort(404)
    if not CATALOG_EDITABLE and request.method == "POST" and path.startswith("/catalog/"):
        abort(403, description="The Data Catalog is read-only for now (BYOD_UI_CATALOG_EDITABLE).")
    return None


@app.errorhandler(ValueError)
def _file_problem(exc):
    """files.FileError already says what is wrong in one plain sentence -- show it (back on
    the connection's file page, or on Connections when it is not a files connection) instead of a server error. ONLY
    FileError: any other ValueError stays a server error, so real bugs are not hidden."""
    # a NUL byte in a URL id reaches the DB as a ValueError ("A string literal cannot
    # contain NUL ...") -- answer a plain 400, not a 500 (returned directly; abort() here would re-enter handling).
    if "NUL" in str(exc) or "0x00" in str(exc) or "null byte" in str(exc).lower():
        return Response("The request contained an invalid character.", status=400, mimetype="text/plain")
    if type(exc).__name__ != "FileError" or type(exc).__module__ != "files":
        raise exc
    cid = (request.view_args or {}).get("connection_id")
    row = database.fetch_one("SELECT type FROM connection_metadata WHERE connection_id = :c", {"c": cid}) if cid else None
    if row and row.get("type") == "files":
        return redirect(url_for("files_page", connection_id=cid, message=str(exc)))
    return redirect(url_for("connections", message=str(exc)))


@app.errorhandler(PermissionError)
def _refused(exc):
    """connections.NotAdminError (and any PermissionError) -> 403 with one plain sentence
    e.g. an administrator demoted since logging in: the session still says admin, the database does not."""
    return render_template("refused.html", page_title="Not allowed", active=None, reason=str(exc)), 403


@app.before_request
def _first_workspace():
    """a fresh install has no workspace -- every page used to fail (the login included, through the
    template context). Now every page but the login and the "New workspace" page leads to creating the first one."""
    if request.endpoint in auth.PUBLIC_ROUTES or request.endpoint in ("workspace_new", "logout", None):
        return None
    if not metadata.list_tenants():
        return redirect(url_for("workspace_new"))
    return None


@app.context_processor
def inject_tenant_context():
    """Makes the active tenant, full tenant list, and logged-in user available in every template."""
    active = get_active_tenant() if metadata.list_tenants() else None   # none yet on a fresh install
    return {
        "active_tenant": active, "all_tenants": metadata.list_tenants(), "active_actor": get_active_actor(),
        "current_user": auth.current_user(),
        "catalog_editable": CATALOG_EDITABLE, "explorer_enabled": EXPLORER_ENABLED,
        "show_placeholders": show_placeholders(),
        "unanswered_open": _unanswered_open(active),  # the menu badge
        "csrf_token": _csrf_token,
        "is_admin": bool(auth.current_user() and auth.current_user()["role"] == "admin"),
        # the menu offers only pages this edition HAS (the open edition drops the full-version
        # routes), and templates can hide a full-version section with edition_on("<feature>")
        "nav_routes": _nav_routes(), "edition_on": editions.enabled,
    }


_NAV_ROUTES: set = set()


def _nav_routes() -> set:
    """Every page path this app serves (GET, no id) -- read once, after all routes are registered."""
    if not _NAV_ROUTES:
        _NAV_ROUTES.update(r.rule for r in app.url_map.iter_rules() if "GET" in r.methods and not r.arguments)
    return _NAV_ROUTES


def _unanswered_open(tenant) -> int:
    """How many declined questions still need the admin; 0 if it cannot be read (a badge never breaks a page)."""
    try:
        import unanswered
        return unanswered.count_open(tenant["tenant_id"]) if tenant else 0
    except Exception:  # noqa: BLE001
        return 0


@app.route("/set-tenant/<tenant_id>", methods=["POST"])
def set_tenant(tenant_id):
    tenants = {t["tenant_id"] for t in metadata.list_tenants()}
    if tenant_id in tenants:
        session["tenant_id"] = tenant_id
    return redirect(request.referrer or url_for("overview"))


@app.route("/")
def overview():
    """Home = four coverage counts, ONE work queue from every area, metadata gaps, recent runs.
    home_summary reads the metadata database only; a part that cannot be read is named, never breaks the page."""
    import home_summary
    tid = get_active_tenant()["tenant_id"]
    return render_template("overview.html", active="overview", page_title="Home", home=home_summary.summary(tid))


@app.route("/connections")
def connections():
    """built from connections.page_rows() -- no secret ever reaches the page. Everyone sees it;
    only an administrator gets the buttons that change a connection (the server refuses everyone else anyway)."""
    import connections as C
    tid = get_active_tenant()["tenant_id"]
    rows = C.page_rows(tid)
    for r in rows:  # glossary domains assigned to each connection
        r["glossary_pack_ids"] = _connection_packs(r["connection_id"])
    return render_template("connections.html", active="connections", page_title="Connections", connections=rows,
                           glossary_packs=_glossary_packs(), message=request.args.get("message"),
                           error=request.args.get("error"),
                           open_id=request.args.get("open"), ssh_fp=request.args.get("ssh_fp"),
                           login_disabled=auth.sign_in_disabled())


def _glossary_packs() -> list:
    """the pre-built glossary packs, or none in the open edition (reference packs are full-version;
    every page that lists them then shows no packs section)."""
    return reference_glossary.list_packs() if reference_glossary else []


def _connection_packs(connection_id: str) -> list:
    return reference_glossary.connection_packs(connection_id) if reference_glossary else []


pass  # (full-version code removed in the open edition)


def _admin_actor() -> str:
    """The logged-in administrator's user id (routes are already @auth.admin_required; connections.py checks the
    database again -- a demoted admin's old session is refused there)."""
    return auth.current_user()["user_id"]


def _own_connection(connection_id: str) -> str:
    tid = get_active_tenant()["tenant_id"]
    if not database.fetch_one("SELECT 1 FROM connection_metadata WHERE connection_id = :id AND tenant_id = :tid",
                              {"id": connection_id, "tid": tid}):
        abort(404)
    return tid


def _conn_redirect(message: str, error: bool = False):
    """a failure goes to the page's red error box, never the green "done" banner."""
    return redirect(url_for("connections", **({"error": message} if error else {"message": message})))


def _form_credential(method: str) -> dict:
    from engines import registry as R
    lm = R.LOGIN_METHODS.get(method)
    if lm is None:
        raise ValueError(f"Unknown login method '{method}'.")
    return {f.name: request.form.get(f"cred_{f.name}", "") for f in lm.fields if request.form.get(f"cred_{f.name}", "") != ""}


def _int_or_none(raw: str, what: str):
    raw = (raw or "").strip()
    if raw == "":
        return None
    if not raw.isdigit():
        raise ValueError(f"{what} must be blank or a whole number.")
    return int(raw)


# =============================================================================
# files block 2: the file connection pages. Upload / explore / confirm need a LOGGED-IN
# person (named on what they did); create, check, undo and put back are ADMIN ONLY. Every form carries the token.
# =============================================================================
def _person():
    """The logged-in person's email -- or a redirect to the login (also when login is switched off: these pages
    record who did what)."""
    u = auth.current_user()
    if not u:
        abort(redirect(url_for("login")))
    return u["email"]


def _files_redirect(cid: str, message: str):
    return redirect(url_for("files_page", connection_id=cid, message=message))


pass  # (full-version code removed in the open edition)


@app.route("/files/<connection_id>")
def files_page(connection_id):
    import files as F
    tid = _own_connection(connection_id)
    try:
        summary = F.connection_summary(tid, connection_id)
    except F.FileError:
        abort(404)
    return render_template("files.html", active="connections", page_title=summary["connection_name"], s=summary,
                           inbox=F.inbox(tid, connection_id), tables=F.table_views(tid, connection_id),
                           ledger=F.ledger(tid, connection_id, limit=200), types=F.TYPES, modes=F.MODES,
                           on_resend=F.ON_RESEND, max_mb=F.max_upload_bytes() // (1024 * 1024),
                           message=request.args.get("message"), fingerprint=request.args.get("fingerprint"),
                           error=request.args.get("error"))


@app.route("/files/<connection_id>/upload", methods=["POST"])
def files_upload(connection_id):
    import files as F
    _require_csrf()
    who = _person()
    tid = _own_connection(connection_id)
    saved, skipped, errors = [], [], []
    for up in request.files.getlist("file"):
        if not up or not up.filename:
            continue
        try:
            r = F.receive_upload(tid, connection_id, up.filename, up.stream, who)
            saved += r["saved"]
            skipped += r["skipped"]
        except F.FileError as exc:
            errors.append(str(exc))
    msg = (f"Uploaded: {', '.join(saved)}." if saved else "Nothing uploaded.") + \
          (f" Skipped: {', '.join(skipped)}." if skipped else "") + (" " + " ".join(errors) if errors else "")
    return _files_redirect(connection_id, msg)


@app.route("/files/<connection_id>/explore", methods=["POST"])
def files_explore(connection_id):
    import files as F
    _require_csrf()
    _person()
    tid = _own_connection(connection_id)
    r = F.explore(tid, connection_id)
    msg = f"Explored: {len(r['tables'])} table(s) proposed." + \
          (f" Unreadable: {', '.join(u['file'] + ' (' + u['reason'] + ')' for u in r['unreadable'])}." if r["unreadable"] else "")
    return _files_redirect(connection_id, msg)


@app.route("/files/<connection_id>/confirm/<table>", methods=["POST"])
def files_confirm(connection_id, table):
    """The review form -> a layout -> files.confirm_layout(by = the logged-in person)."""
    import files as F
    _require_csrf()
    who = _person()
    tid = _own_connection(connection_id)
    try:
        lay = F.export_layout(tid, connection_id, table)
        lay["table"] = request.form.get("table_name", lay["table"]).strip()
        for i, c in enumerate(lay["columns"]):
            c["name"] = request.form.get(f"col_name_{i}", c["name"]).strip()
            c["type"] = request.form.get(f"col_type_{i}", c["type"])
            c["nullable"] = request.form.get(f"col_nullable_{i}") == "on"
        lay["mode"] = request.form.get("mode", lay["mode"])
        lay["key"] = [k.strip() for k in request.form.get("key", "").split(",") if k.strip()]
        lay["on_resend"] = request.form.get("on_resend", lay["on_resend"])
        for i, q in enumerate(lay.get("questions") or []):
            q["answer"] = request.form.get(f"q_{i}") or None
        r = F.confirm_layout(tid, connection_id, lay, who)
    except (F.FileError, ValueError) as exc:
        return _files_redirect(connection_id, f"Not confirmed: {exc}")
    return _files_redirect(connection_id, f"Confirmed: {r['table']} (version {r['version']}). An administrator can now "
                                          f"check for new files.")


@app.route("/files/<connection_id>/structure/<group>", methods=["POST"])
def files_structure(connection_id, group):
    """a person chooses how each list / object of a JSON group becomes SQL, and which field
    identifies a record -- the proposal is rebuilt from the files."""
    import files as F
    _require_csrf()
    who = _person()
    tid = _own_connection(connection_id)
    choices = {k[len("st_"):]: v for k, v in request.form.items() if k.startswith("st_")}
    try:
        F.set_structure(tid, connection_id, group, choices, request.form.get("record_key") or None, who)
    except (F.FileError, ValueError) as exc:
        return _files_redirect(connection_id, f"Structure not changed: {exc}")
    return _files_redirect(connection_id, f"Structure of '{group}' saved -- the tables below were proposed again.")


@app.route("/files/<connection_id>/layout/<table>.json")
def files_layout_download(connection_id, table):
    import files as F
    tid = _own_connection(connection_id)
    try:
        lay = F.export_layout(tid, connection_id, table)
    except F.FileError:
        abort(404)
    return Response(json.dumps(lay, indent=2, default=str), mimetype="application/json",
                    headers={"Content-Disposition": f"attachment; filename={table}.layout.json"})


@app.route("/files/<connection_id>/layout-upload", methods=["POST"])
def files_layout_upload(connection_id):
    """A layout sent in up front (or edited offline) -> confirmed by the logged-in person."""
    import files as F
    _require_csrf()
    who = _person()
    tid = _own_connection(connection_id)
    up = request.files.get("layout")
    try:
        lay = json.loads((up.read() if up else b"").decode("utf-8"))
        r = F.confirm_layout(tid, connection_id, lay, who)
    except (F.FileError, ValueError, UnicodeDecodeError) as exc:
        return _files_redirect(connection_id, f"Not confirmed: {exc}")
    return _files_redirect(connection_id, f"Confirmed: {r['table']} (version {r['version']}).")


@app.route("/files/<connection_id>/check", methods=["POST"])
@auth.admin_required
def files_check(connection_id):
    import files as F
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        r = F.check(tid, connection_id, _admin_actor())
    except F.FileError as exc:
        return _files_redirect(connection_id, str(exc))
    parts = [f"{x['file']}: {x['status']}" + (f" -> {x.get('table')} ({x['rows_landed']:,} rows)" if x["status"] == "landed"
                                               else f" ({x.get('reason')})") for x in r["results"]]
    if r.get("remote_problem"):   # (.5): never "No new files" when the location was not reached
        return _files_redirect(connection_id, "The location was NOT checked: " + r["remote_problem"]
                               + ((" Also in the inbox: " + "; ".join(parts)) if parts else ""))
    return _files_redirect(connection_id, "Checked. " + ("; ".join(parts) if parts else "No new files."))


@app.route("/files/<connection_id>/test-location", methods=["POST"])
@auth.admin_required
def files_test_location(connection_id):
    import files as F
    _require_csrf()
    tid = _own_connection(connection_id)
    r = F.test_location(tid, connection_id, _admin_actor())
    msg = r["message"] + ((" Files: " + ", ".join(r["files"][:10])) if r["files"] else "")
    if r.get("fingerprint"):
        msg += f" Server key: {r['fingerprint']}"
    outcome = {"message": msg} if r.get("ok") else {"error": msg}   # a failed test in the red box
    return redirect(url_for("files_page", connection_id=connection_id, fingerprint=r.get("fingerprint") or "", **outcome))


@app.route("/files/<connection_id>/accept-host-key", methods=["POST"])
@auth.admin_required
def files_accept_host_key(connection_id):
    import files as F
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        r = F.pin_host_key(tid, connection_id, _admin_actor(), request.form.get("fingerprint", ""))
    except F.FileError as exc:
        return _files_redirect(connection_id, str(exc))
    return _files_redirect(connection_id, f"Host key {r['fingerprint']} accepted -- any other key will be refused.")


@app.route("/files/<connection_id>/undo/<file_id>", methods=["POST"])
@auth.admin_required
def files_undo(connection_id, file_id):
    import files as F
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        r = F.undo(tid, file_id, _admin_actor())
    except F.FileError as exc:
        return _files_redirect(connection_id, str(exc))
    return _files_redirect(connection_id, f"Undone: {r['rows_removed']:,} row(s) removed.")


@app.route("/files/<connection_id>/put-back/<file_id>", methods=["POST"])
@auth.admin_required
def files_put_back(connection_id, file_id):
    import files as F
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        r = F.put_back(tid, file_id, _admin_actor())
    except F.FileError as exc:
        return _files_redirect(connection_id, str(exc))
    return _files_redirect(connection_id, f"'{r['file']}' is back in the inbox -- the next check processes it again.")


# =============================================================================
# API connection pages (SaaS apps: OData, Salesforce, HubSpot). Everything that calls the
# service or changes the connection is ADMIN ONLY (catalog, select, sync); everyone may read the page and the log.
# =============================================================================
def _api_redirect(cid: str, message: str):
    return redirect(url_for("api_page", connection_id=cid, message=message))


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


@app.route("/connections/new", methods=["GET", "POST"])
@auth.admin_required
def connection_new():
    """create a connection -- pick the engine, fill the fields the registry asks for,
    TLS, test (before saving: /connections/test-unsaved), pick the scope the test found, save."""
    import connections as C
    tid = get_active_tenant()["tenant_id"]
    engine_id = request.values.get("engine")
    form = None
    if engine_id:
        try:
            form = C.engine_form(engine_id)
        except Exception:  # noqa: BLE001
            abort(404)
    if request.method == "GET":
        return render_template("connection_new.html", active="connections", page_title="New connection",
                               engines=C.engine_choices(), form=form, values={}, error=None)
    _require_csrf()
    values = {k: request.form.get(k, "") for k in ("name", "role", "host", "port", "database", "schema", "tls",
                                                   "tls_ca_file", "login_method")}
    try:
        r = C.create_connection(
            tid, _admin_actor(), name=values["name"], engine=engine_id, host=values["host"],
            database_name=values["database"], schema=values["schema"] or None, role=values["role"] or "SOURCE",
            port=_int_or_none(values["port"], "The port"), tls=values["tls"] or None,
            tls_ca_file=values["tls_ca_file"] or None, login_method=values["login_method"] or "password",
            credential=_form_credential(values["login_method"] or "password"), test=True,
            extra={f["name"]: request.form.get(f["name"], "") for f in (form or {}).get("fields", [])
                   if not f.get("column", True)})   # e.g. a Snowflake account, a Databricks HTTP path
    except (ValueError, C.NotAdminError) as exc:
        return render_template("connection_new.html", active="connections", page_title="New connection",
                               engines=C.engine_choices(), form=form, values=values, error=str(exc)), 400
    t = r["test"] or {}
    warnings = "".join(f" {w}" for w in (t.get("warnings") or []) + r["warnings"])
    if t and not t.get("ok", True):   # saved, but its test failed -- red, so it is not missed
        return _conn_redirect(f"Connection '{values['name']}' saved, but its test failed: {t.get('message')}{warnings}",
                              error=True)
    return _conn_redirect(f"Connection '{values['name']}' saved. Test: {t.get('message')}{warnings}")


@app.route("/connections/test-unsaved", methods=["POST"])
@auth.admin_required
def connection_test_unsaved():
    """The create screen's "Test" before "Save": JSON in plain words; nothing is stored."""
    import connections as C
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    method = request.form.get("login_method") or "password"
    try:
        res = C.test_unsaved(tid, _admin_actor(), engine=request.form.get("engine", ""), host=request.form.get("host"),
                             extra={k: v for k, v in request.form.items() if k in ("account", "warehouse", "role", "http_path")},
                             database_name=request.form.get("database"), schema=request.form.get("schema") or None,
                             port=_int_or_none(request.form.get("port", ""), "The port"),
                             tls=request.form.get("tls") or None, tls_ca_file=request.form.get("tls_ca_file") or None,
                             login_method=method, credential=_form_credential(method),
                             role=request.form.get("role") or "SOURCE")
    except (ValueError, C.NotAdminError) as exc:
        return jsonify({"ok": False, "problem": "config", "message": str(exc), "warnings": [], "scopes": []}), 400
    return jsonify({k: res[k] for k in ("ok", "problem", "message", "encrypted", "can_write", "write_reason",
                                        "scopes", "warnings")})


@app.route("/connections/<connection_id>/edit", methods=["POST"])
@auth.admin_required
def connection_edit(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    changes = {k: request.form.get(k, "") for k in ("connection_name", "host", "port", "database", "schema", "tls",
                                                     "tls_ca_file") if k in request.form}
    try:
        r = C.update_connection(connection_id, tid, _admin_actor(), **changes)
    except (ValueError, C.NotAdminError) as exc:
        return _conn_redirect(f"Not saved: {exc}")
    if not r["changed"]:
        return _conn_redirect("Nothing changed.")
    return _conn_redirect("Saved: " + ", ".join(sorted(r["changed"])) + "." + "".join(f" {w}" for w in r["warnings"]))


@app.route("/connections/<connection_id>/credential", methods=["POST"])
@auth.admin_required
def connection_credential(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    method = request.form.get("login_method") or "password"
    try:
        C.set_credential(connection_id, tid, _admin_actor(), method, _form_credential(method))
    except (ValueError, C.NotAdminError) as exc:
        return _conn_redirect(f"Credential not replaced: {exc}")
    return _conn_redirect("Credential replaced (stored encrypted). Test the connection to check it.")


@app.route("/connections/<connection_id>/test", methods=["POST"])
@auth.admin_required
def connection_test(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    r = C.test_connection(connection_id, tid, _admin_actor())
    return _conn_redirect(f"Test: {r['message']}" + "".join(f" {w}" for w in r["warnings"]),
                          error=not r.get("ok"))   # a failed test in the red box


# the SSH jump host on the page (was command line only). ADMIN ONLY, every form carries
# the token, the same connections.py functions as the command line (checks, encryption, audit identical). The secret
# is never shown -- only replaced; the key is accepted only as the fingerprint the host presents at that moment.
def _ssh_redirect(connection_id: str, message: str, **extra):
    return redirect(url_for("connections", message=message, open=connection_id, **extra))


@app.route("/connections/<connection_id>/ssh", methods=["POST"])
@auth.admin_required
def connection_ssh_set(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    method = request.form.get("ssh_method") or "password"
    secret = ({"password": request.form.get("ssh_password", "")} if method == "password" else
              {"private_key": request.form.get("ssh_private_key", ""),
               "private_key_passphrase": request.form.get("ssh_passphrase", "")})
    try:
        port = _int_or_none(request.form.get("ssh_port", ""), "The jump host's port") or 22
        r = C.set_ssh_tunnel(connection_id, tid, _admin_actor(), host=request.form.get("ssh_host", ""),
                             username=request.form.get("ssh_user", ""), method=method, secret=secret, port=port)
    except (ValueError, C.NotAdminError) as exc:
        return _ssh_redirect(connection_id, f"Jump host not saved: {exc}")
    return _ssh_redirect(connection_id, "Jump host saved (the secret is stored encrypted)." + (
        "" if r["host_key_accepted"] else " Next: show its key, compare it with what the server's owner says, accept it."))


@app.route("/connections/<connection_id>/ssh/key", methods=["POST"])
@auth.admin_required
def connection_ssh_key(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        k = C.ssh_host_key(connection_id, tid, _admin_actor())
    except (ValueError, C.NotAdminError) as exc:
        return _ssh_redirect(connection_id, f"The jump host's key could not be read: {exc}")
    if k["matches"]:
        return _ssh_redirect(connection_id, f"The jump host presents {k['fingerprint']} -- the key already accepted.")
    return _ssh_redirect(connection_id, f"The jump host presents {k['fingerprint']}." + (
        f" This is NOT the key accepted before ({k['accepted']})." if k["accepted"] else "")
        + " Compare it with what the server's owner says before accepting it.", ssh_fp=k["fingerprint"])


@app.route("/connections/<connection_id>/ssh/accept", methods=["POST"])
@auth.admin_required
def connection_ssh_accept(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        r = C.pin_ssh_host_key(connection_id, tid, _admin_actor(), request.form.get("fingerprint", ""))
    except (ValueError, C.NotAdminError) as exc:
        return _ssh_redirect(connection_id, f"Nothing accepted: {exc}")
    return _ssh_redirect(connection_id, f"Jump host key {r['fingerprint']} accepted. Test the connection to check it.")


@app.route("/connections/<connection_id>/ssh/remove", methods=["POST"])
@auth.admin_required
def connection_ssh_remove(connection_id):
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        r = C.remove_ssh_tunnel(connection_id, tid, _admin_actor())
    except (ValueError, C.NotAdminError) as exc:
        return _ssh_redirect(connection_id, f"Not removed: {exc}")
    return _ssh_redirect(connection_id, "The connection no longer goes through a jump host." if r["changed"]
                         else "This connection did not go through a jump host.")


@app.route("/connections/<connection_id>/toggle-active", methods=["POST"])
@auth.admin_required
def toggle_connection_active(connection_id):
    """toggle: admin only, through connections.set_active (audited). Does not use
    metadata.get_connection() (it filters active_flag = TRUE and would 404 an inactive connection)."""
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    cur = C.describe(connection_id, tid)
    r = C.set_active(connection_id, tid, _admin_actor(), not cur["active"])
    verb = "Reactivated" if r["active"] else "Deactivated"
    return _conn_redirect(f"{verb} connection '{cur['connection_name']}'.")


@app.route("/connections/<connection_id>/cardinality-threshold", methods=["POST"])
@auth.admin_required
def update_connection_cardinality_threshold(connection_id):
    """connection tier of the low_cardinality_threshold cascade; blank clears the
    override.: admin only, through connections.py."""
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        C.set_cardinality_threshold(connection_id, tid, _admin_actor(),
                                    _int_or_none(request.form.get("low_cardinality_threshold", ""),
                                                 "The low-cardinality threshold"))
    except (ValueError, C.NotAdminError) as exc:
        return _conn_redirect(str(exc))
    return _conn_redirect("Cardinality threshold updated.")


@app.route("/connections/<connection_id>/retention", methods=["POST"])
@auth.admin_required
def update_retention(connection_id):
    """retention (SOURCE connections only).: admin only, through connections.py -- retention
    decides when landed data is PURGED."""
    import connections as C
    _require_csrf()
    tid = _own_connection(connection_id)
    try:
        C.set_retention(connection_id, tid, _admin_actor(),
                        _int_or_none(request.form.get("retention_days", ""), "Retention days"))
    except (ValueError, C.NotAdminError) as exc:
        return _conn_redirect(str(exc))
    return _conn_redirect("Retention updated.")


@app.route("/catalog")
def catalog():
    tid = get_active_tenant()["tenant_id"]
    tables = metadata.list_tables(tid)
    for t in tables:
        t["tags"] = json.loads(t["tags"]) if t.get("tags") else []
        t["ai_tags"] = json.loads(t["ai_tags"]) if t.get("ai_tags") else []
    glossary = semantic.get_glossary_terms(tid)
    import catalog_view  # the read-only list (connection names, description / quality status)
    return render_template("catalog.html", active="catalog", page_title="Data Catalog", tables=tables, glossary=glossary,
                           rows=catalog_view.catalog_rows(tid), message=request.args.get("message"))


def _table_context(tid, table_id):
    """the status / linked / next-step panel beside a table's tabs; never breaks the page."""
    import catalog_view
    try:
        return catalog_view.table_context(tid, table_id)
    except Exception:  # noqa: BLE001
        app.logger.info("table context could not be read for %s", table_id, exc_info=True)
        return None


def _built_from(tid, table_id):
    """the layer tables and entities built from this source table."""
    LL = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    if LL is None:
        return None
    try:
        return LL.used_by(tid, table_id)
    except Exception:  # noqa: BLE001
        return None


@app.route("/catalog/<table_id>")
def table_detail(table_id):
    tid = get_active_tenant()["tenant_id"]
    table = _require_tenant_table(table_id, tid)
    tab = request.args.get("tab", "overview")

    semantic_table = semantic.get_semantic_table(table_id) or {}
    semantic_table["ai_tags"] = json.loads(semantic_table["ai_tags"]) if semantic_table.get("ai_tags") else []
    semantic_table["tags"] = json.loads(semantic_table["tags"]) if semantic_table.get("tags") else []
    columns = semantic.get_semantic_columns(table_id)
    if not columns:
        columns = database.fetch_all(
            "SELECT column_name, NULL AS business_name, NULL AS semantic_type, "
            "NULL AS data_role, 'Internal' AS classification, NULL AS sensitivity_category, FALSE AS is_reviewed "
            "FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position",
            {"id": table_id},
        )
    else:
        # Inline editing on the Columns tab (follow-up)
        # needs tags/ai_tags as real lists, not raw JSON text -- same
        # parsing already done for the table-level semantic_table above.
        # ai_business_description/ai_tags are read verbatim (never
        # editable, never frozen -- see). As, this
        # reflects "the latest heuristic" ONLY when ai_description_source
        # is still 'heuristic' -- a source='llm' value is a human's
        # deliberate LLM call and is preserved as-is, not regenerated.
        for c in columns:
            c["tags"] = json.loads(c["tags"]) if c.get("tags") else []
            c["ai_tags"] = json.loads(c["ai_tags"]) if c.get("ai_tags") else []
    table_relationships = relationships.get_relationships_for_table(table_id)
    table_names_by_id = {
        t["table_id"]: t["table_name"] for t in metadata.list_tables(tid)
    }

    # Profile tab / Quality tab data -- real profiling.py results, grouped by column
    profile = None
    profile_rows = profiling.get_latest_profile(table_id)
    if profile_rows:
        profile = {}
        for row in profile_rows:
            profile.setdefault(row["column_name"], {})[row["attribute_name"]] = row["attribute_value"]

    # Lineage tab -- real multi-hop chain via lineage.py, not the old single-hop logic
    lineage_chain = []
    pass  # (full-version code removed in the open edition)

    # Changes tab -- schema_audit_log filtered to this table only
    schema_changes_for_table = database.fetch_all(
        "SELECT * FROM schema_audit_log WHERE table_id = :id ORDER BY detected_on DESC LIMIT 50",
        {"id": table_id},
    )

    # Data preview panel (shown on every tab, same as before)
    connection = database.fetch_one(
        "SELECT * FROM connection_metadata WHERE connection_id = :cid", {"cid": table["connection_id"]}
    )
    preview_role = request.args.get("role", "").strip()
    preview_rows = None
    preview_error = None
    if preview_role:
        try:
            src = source.build_source_connection(connection)
            raw_rows = source.fetch_sample_rows(src, table["table_name"], limit=10)
            preview_rows = security.mask_rows(raw_rows, table_id, preview_role, tenant_id=tid)
        except Exception as exc:
            import public_errors
            preview_error = public_errors.public_message("The sample rows could not be fetched.", exc)

    # Quality tab -- DQ Engine scores/rules for this table, alongside raw profiling completeness above
    dq_scores = data_quality.get_table_quality(table_id)
    dq_rules_for_table = data_quality.list_dq_rules(tid, table_id=table_id)
    for r in dq_rules_for_table:
        r["description"] = data_quality.describe_rule(r["rule_type"], r["column_name"], r["rule_definition"])
        r["latest_execution"] = data_quality.get_latest_execution(r["rule_id"])

    return render_template(
        "table_detail.html", active="catalog", page_title=table["table_name"],
        table_ctx=_table_context(tid, table_id),
        table=table, tab=tab, semantic_table=semantic_table, columns=columns,
        table_relationships=table_relationships, table_names_by_id=table_names_by_id,
        value_proposals=_value_proposals(tid, table_id) if tab == "relationships" else [],
        db_notes=_db_notes(tid, table_id) if tab == "columns" else {},
        profile=profile, lineage_chain=lineage_chain, schema_changes=schema_changes_for_table,
        built_from=_built_from(tid, table_id) if tab == "lineage" else None,
        preview_role=preview_role, preview_rows=preview_rows, preview_error=preview_error,
        dq_scores=dq_scores, dq_rules_for_table=dq_rules_for_table,
        data_layers=metadata.list_data_layers(tid),
        glossary_packs=_glossary_packs(),
        table_pack_ids=reference_glossary.table_packs(table_id) if reference_glossary else [],
        effective_packs=reference_glossary.effective_packs_for_table(tid, table_id) if reference_glossary else [],
        message=request.args.get("message"),
    )


@app.route("/catalog/<table_id>/business-name", methods=["POST"])
def update_business_name(table_id):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    name = request.form.get("business_name")
    description = request.form.get("business_description", "").strip()
    tags_raw = request.form.get("tags")
    fields = {"business_description": description}
    if name is not None:
        fields["business_name"] = name.strip() or None
    if tags_raw is not None:
        tags_list = [t.strip() for t in tags_raw.split(",") if t.strip()]
        fields["tags"] = json.dumps(tags_list)
    semantic.update_semantic_table(table_id, reviewed_by=get_active_actor(), **fields)
    # Redirect target: inline callers (Catalog page) want to stay on
    # Catalog; the table detail page's own Semantics tab form keeps going
    # back there. Distinguish via a hidden "from" field rather than two
    # near-identical routes.
    if request.form.get("from") == "catalog":
        return redirect(url_for("catalog", message="Saved."))
    return redirect(url_for("table_detail", table_id=table_id, tab="semantics", message="Saved."))


@app.route("/catalog/<table_id>/link-term", methods=["POST"])
def link_table_term(table_id):
    """
    Table-level glossary linking (follow-up) -- the same
    governance.link_term_to_asset(column_name=None) the column-level
    link_term() route already uses, just exposed at the table level too
    (get_terms_for_table() already existed in governance.py; nothing here
    was UI-reachable before this route).
    """
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    glossary_id = request.form.get("glossary_id")
    if glossary_id:
        try:
            governance.link_term_to_asset(tid, glossary_id, table_id, column_name=None, actor=get_active_actor())
        except ValueError:
            abort(404)
    if request.form.get("from") == "catalog":
        return redirect(url_for("catalog", message="Term linked."))
    return redirect(url_for("table_detail", table_id=table_id, tab="semantics", message="Term linked."))


@app.route("/catalog/<table_id>/unlink-term", methods=["POST"])
def unlink_table_term(table_id):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    glossary_id = request.form.get("glossary_id")
    if glossary_id:
        governance.unlink_term_from_asset(glossary_id, table_id, column_name=None, actor=get_active_actor())
    if request.form.get("from") == "catalog":
        return redirect(url_for("catalog", message="Term unlinked."))
    return redirect(url_for("table_detail", table_id=table_id, tab="semantics", message="Term unlinked."))


@app.route("/catalog/<table_id>/reprocess", methods=["POST"])
def reprocess_table(table_id):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    semantic.populate_semantic_defaults(table_id)
    return redirect(url_for("table_detail", table_id=table_id, message="Suggestions refreshed."))


@app.route("/catalog/<table_id>/column/<column_name>", methods=["POST"])
def update_column(table_id, column_name):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    classification = request.form.get("classification")
    category = request.form.get("sensitivity_category")
    name = request.form.get("business_name")
    description = request.form.get("business_description")
    tags_raw = request.form.get("tags")
    fields = {}
    if classification:
        if classification.strip() not in security.CLASSIFICATION_LEVELS:   # fail closed at entry
            return redirect(url_for("table_detail", table_id=table_id,
                                    message=f"Not done: '{classification}' is not a classification -- choose Public, "
                                            "Internal, Confidential or Restricted."))
        fields["classification"] = classification.strip()
    if category is not None:
        fields["sensitivity_category"] = category.strip() or None
    if name is not None:
        # follow-up: business_name was previously
        # display-only everywhere in the UI -- no route accepted it at
        # all, even on the full column page. Genuinely missing before,
        # not a scope change; added alongside inline editing since the
        # gap surfaced while building that.
        fields["business_name"] = name.strip() or None
    if description is not None:
        fields["business_description"] = description.strip() or None
    if tags_raw is not None:
        tags_list = [t.strip() for t in tags_raw.split(",") if t.strip()]
        fields["tags"] = json.dumps(tags_list)
    if fields:
        semantic.update_semantic_column(table_id, column_name, reviewed_by=get_active_actor(), **fields)
    return redirect(url_for("table_detail", table_id=table_id, message=f"Updated {column_name}."))


@app.route("/catalog/<table_id>/column/<column_name>/confirm", methods=["POST"])
def confirm_column(table_id, column_name):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    semantic.mark_reviewed(table_id, column_name, reviewed_by=get_active_actor())
    return redirect(url_for("table_detail", table_id=table_id, message=f"Confirmed {column_name} as reviewed."))


@app.route("/catalog/<table_id>/column/<column_name>/view")
def column_detail(table_id, column_name):
    """
    The rich single-column view: Technical / Business Meaning / Governance /
    Quality / Relationships / Lineage / AI Usage all in one place -- pulling
    together semantic.py, governance.py, profiling.py, relationships.py,
    and lineage.py, matching the product vision's own example layout.
    """
    tid = get_active_tenant()["tenant_id"]
    table = _require_tenant_table(table_id, tid)

    column = database.fetch_one(
        "SELECT * FROM column_metadata WHERE table_id = :tid AND column_name = :col",
        {"tid": table_id, "col": column_name},
    )
    if column is None:
        abort(404)

    semantic_col = database.fetch_one(
        "SELECT * FROM semantic_column_metadata WHERE table_id = :tid AND column_name = :col",
        {"tid": table_id, "col": column_name},
    ) or {}
    column["classification"] = semantic_col.get("classification")
    column["sensitivity_category"] = semantic_col.get("sensitivity_category")
    column["business_description"] = semantic_col.get("business_description")
    column["ai_business_description"] = semantic_col.get("ai_business_description")
    column["ai_description_source"] = semantic_col.get("ai_description_source")
    column["ai_tags"] = json.loads(semantic_col["ai_tags"]) if semantic_col.get("ai_tags") else []
    column["tags"] = json.loads(semantic_col["tags"]) if semantic_col.get("tags") else []
    is_reviewed = bool(semantic_col.get("is_reviewed"))

    terms = governance.get_terms_for_column(table_id, column_name)
    all_terms = database.fetch_all(
        "SELECT glossary_id, term FROM business_glossary WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY term",
        {"tid": tid},
    )
    ownership = governance.get_ownership(table_id)
    ai_approval_raw = governance.get_ai_approval(table_id, column_name)
    ai_approval = {
        "analytics": ai_approval_raw["ai_approved_analytics"],
        "nl2sql": ai_approval_raw["ai_approved_nl2sql"],
        "rag": ai_approval_raw["ai_approved_rag"],
        "description_generation": ai_approval_raw["ai_approved_description_generation"],
    }

    completeness_pct = profiling.get_column_completeness(table_id, column_name)
    profile_rows = profiling.get_latest_profile(table_id)
    metrics = {r["attribute_name"]: r["attribute_value"] for r in profile_rows if r["column_name"] == column_name}

    all_relationships = relationships.get_relationships_for_table(table_id)
    relationships_for_column = [
        r for r in all_relationships
        if (r["source_table_id"] == table_id and r["source_column"] == column_name)
        or (r["target_table_id"] == table_id and r["target_column"] == column_name)
    ]
    table_names = {t["table_id"]: t["table_name"] for t in metadata.list_tables(tid)}

    lineage_chain = []
    pass  # (full-version code removed in the open edition)

    return render_template(
        "column_detail.html", active="catalog", page_title=f"{table['table_name']}.{column_name}",
        table=table, column=column, is_reviewed=is_reviewed,
        terms=terms, all_terms=all_terms, ownership=ownership, ai_approval=ai_approval,
        completeness_pct=completeness_pct, metrics=metrics,
        relationships_for_column=relationships_for_column, table_names=table_names,
        lineage_chain=lineage_chain, message=request.args.get("message"),
    )


@app.route("/catalog/<table_id>/column/<column_name>/link-term", methods=["POST"])
def link_term(table_id, column_name):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    glossary_id = request.form.get("glossary_id")
    if glossary_id:
        try:
            governance.link_term_to_asset(tid, glossary_id, table_id, column_name, actor=get_active_actor())
        except ValueError:
            abort(404)
    return redirect(url_for("column_detail", table_id=table_id, column_name=column_name, message="Term linked."))


@app.route("/catalog/<table_id>/column/<column_name>/ai-approval", methods=["POST"])
def set_ai_approval_route(table_id, column_name):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    purpose = request.form.get("purpose")
    value = request.form.get("value") == "true"
    kwargs = {purpose: value}
    governance.set_ai_approval(table_id, column_name, approved_by=get_active_actor(), **kwargs)
    return redirect(url_for("column_detail", table_id=table_id, column_name=column_name, message=f"Updated {purpose} approval."))


@app.route("/catalog/<table_id>/ownership", methods=["POST"])
def set_ownership_route(table_id):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    owner = request.form.get("data_owner", "").strip()
    steward = request.form.get("data_steward", "").strip()
    governance.set_ownership(table_id, data_owner=owner or None, data_steward=steward or None, actor=get_active_actor())
    return redirect(request.referrer or url_for("table_detail", table_id=table_id))


@app.route("/catalog/<table_id>/layer", methods=["POST"])
def set_table_layer_route(table_id):
    """
    Assign/clear a table's data_layer (Phase 3
    _require_tenant_table() already 404s if table_id isn't the
    active tenant's -- metadata.assign_table_layer() is the SECOND,
    independent check (also verifies layer_id belongs to this tenant), not
    just relying on this route having gotten table_id right.
    """
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    layer_id = request.form.get("layer_id", "").strip() or None
    ok = metadata.assign_table_layer(table_id, tid, layer_id)
    if not ok:
        abort(404)
    return redirect(request.referrer or url_for("table_detail", table_id=table_id))


@app.route("/catalog/<table_id>/retention", methods=["POST"])
def set_table_retention_route(table_id):
    """
    the table tier of the retention cascade -- the rare
    per-table exception. Same tenant-boundary pattern as every other
    table-scoped route: _require_tenant_table() 404s first.
    """
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_table(table_id, tid)
    raw = request.form.get("retention_days_override", "").strip()
    if raw == "":
        retention_days_override = None
    elif raw.isdigit():
        retention_days_override = int(raw)
    else:
        return redirect(request.referrer or url_for("table_detail", table_id=table_id))
    database.execute(
        "UPDATE table_metadata SET retention_days_override = :v WHERE table_id = :id",
        {"v": retention_days_override, "id": table_id},
    )
    return redirect(request.referrer or url_for("table_detail", table_id=table_id))


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)
def _layer_joins(tid):
    """The joins for the sign-off: measured as proposed with evidence (confirmed in bulk), and the questions."""
    rows = database.fetch_all(
        "SELECT r.relationship_id, s.table_name AS child, r.source_column, t.table_name AS parent, r.target_column, "
        "r.match_rate, r.measured_cardinality, r.join_tier, r.join_tier_reason, r.is_reviewed FROM "
        "table_relationship_metadata r JOIN table_metadata s ON s.table_id = r.source_table_id JOIN table_metadata t ON "
        "t.table_id = r.target_table_id WHERE r.tenant_id = :t AND r.active_flag = TRUE AND r.join_tier IS NOT NULL "
        "ORDER BY s.table_name, r.source_column", {"t": tid})
    return {"proposed": [r for r in rows if r["join_tier"] == "proposed" and not r["is_reviewed"]],
            "questions": [r for r in rows if r["join_tier"] in ("question", "cross_connection")]}


pass  # (full-version code removed in the open edition)


@app.route("/cost")
def cost_page():
    """this month's run time per layer and schedule, the slowest / largest tables, the model spend."""
    import cost
    tid = get_active_tenant()["tenant_id"]
    import models
    s = cost.summary(tid, request.args.get("month") or None)
    return render_template("cost.html", active="cost", page_title="Cost", s=s, models=models.show(tid),
                           efforts=models.EFFORTS, message=request.args.get("message"))


def _model_action(go):
    import models
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    try:
        msg = go(models, tid)
    except (ValueError, PermissionError) as exc:
        msg = f"Not done: {exc}"
    return redirect(url_for("cost_page", message=msg))


@app.route("/cost/models/<purpose>/set", methods=["POST"])
@auth.admin_required
def model_set(purpose):
    """this workspace's model for one purpose -- with a reason."""
    def go(models, tid):
        r = models.set_choice(tid, purpose, request.form.get("model", ""), request.form.get("effort", ""),
                              request.form.get("max_tokens") or 0, _admin_actor(), request.form.get("reason", ""))
        return "Saved." + "".join(f" {w}" for w in r["warnings"])
    return _model_action(go)


@app.route("/cost/models/<purpose>/test", methods=["POST"])
@auth.admin_required
def model_test(purpose):
    """One tiny call with these settings -- nothing saved."""
    def go(models, tid):
        r = models.test(tid, purpose, request.form.get("model") or None, request.form.get("effort") or None)
        return f"{r['model']}: " + ("accepted by the provider." if r["ok"] else f"NOT accepted -- {r['error']}")
    return _model_action(go)


@app.route("/cost/models/<purpose>/clear", methods=["POST"])
@auth.admin_required
def model_clear(purpose):
    def go(models, tid):
        models.clear_choice(tid, purpose, _admin_actor(), request.form.get("reason", ""))
        return f"{models.PURPOSES[purpose][0]}: Back to the default."
    return _model_action(go)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


def _lq_name(LQ, tid, query_id):
    q = LQ.get(query_id)
    return f"{LQ.layer_schema(tid, LQ.DL._layer(tid, q['layer_id']))}.{q['output_name']}"


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)
pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)
DOCUMENTS_OFFERED = [("SAR-01", "Current-state assessment"), ("SAR-11", "Data architecture and source-to-target mapping"),
                     ("SAR-12", "Data contracts"), ("SAR-13", "Security and privacy architecture"),
                     ("SAR-14", "Data governance framework"),
                     ("DOC-022", "Data dictionary"), ("DOC-023", "Data asset inventory"),
                     ("DOC-027", "Metadata coverage report"),
                     ("DOC-032", "Data lineage inside the database"), ("DOC-035", "Data quality rules catalogue"),
                     ("DOC-036", "Data profiling and quality assessment"), ("DOC-038", "Data quality issue log"), ("DOC-043", "Personal data inventory"),
                     ("DOC-053", "Data classification register"), ("DOC-077", "Master data candidates"),
                     ("DOC-078", "Reference data register"),
                     ("DOC-085", "AI exposure report")]
# the governance pack (DOC-xxx)


WORKSPACE_CID = "workspace"   # the path segment of workspace-wide documents (SAR-08), stored with no connection


def _cid(connection_id: str) -> Optional[str]:
    return None if connection_id == WORKSPACE_CID else connection_id


def _doc_connection(tid: str, connection_id: str) -> Dict[str, Any]:
    if connection_id == WORKSPACE_CID:
        return {"connection_id": WORKSPACE_CID, "connection_name": "The whole workspace"}
    for c in metadata.list_connections(tid):
        if c["connection_id"] == connection_id:
            return c
    abort(404)


@app.route("/documents")
def documents_page():
    import doc_generate
    tid = get_active_tenant()["tenant_id"]
    rows = []
    for c in metadata.list_connections(tid):
        if (c.get("connection_role") or "SOURCE").upper() != "SOURCE":
            continue
        docs = [{"document_id": d, "title": t, "versions": doc_generate.versions(tid, c["connection_id"], d)}
                for d, t in DOCUMENTS_OFFERED]
        rows.append({"connection": c, "documents": docs})
    import question_register
    regs = question_register.entries(tid, include_not_raised=False)
    blocked = [{"document_id": d, "title": doc_generate.BLOCKED_TITLES.get(d, d), "reason": why}
               for d, why in doc_generate.BLOCKED.items()]
    notes = {"SAR-08": "It gathers every document's questions and the risks, assumptions, issues and dependencies "
                       "they point to.",
             "SAR-17": "It judges how ready the whole workspace's data is for AI, by the approved readiness rubric.",
             "DOC-021": "It lists the workspace's business glossary: every term, its definition and the data it is "
                        "linked to, with what a person has reviewed.",
             "DOC-028": "It lists every system the workspace connects to: its kind, role, tables and landing schedule.",
             "DOC-074": "It lists every flow MagnifyData runs: from which source to where, how often and how it last "
                        "went.",
             "DOC-029": "It shows the current data architecture: sources, landing and each data layer with its "
                        "outputs."}
    workspace = [{"document_id": d, "title": doc_generate.WORKSPACE_TITLES.get(d, d), "note": notes.get(d, ""),
                  "versions": doc_generate.versions(tid, None, d)} for d in doc_generate.WORKSPACE]
    return render_template("documents.html", active="documents", page_title="Documents", rows=rows,
                           message=request.args.get("message"), open_questions=len(regs), blocked=blocked,
                           workspace=workspace)


@app.route("/scan-report")
def scan_report_page():
    """the Scan report in the app -- the same page `scan_report.py` writes, from the STORED
    document versions (nothing is generated by opening it); each built document links to its page here."""
    import scan_report
    tid = get_active_tenant()["tenant_id"]
    if not scan_report._connections(tid):
        return redirect(url_for("documents_page", message="The Scan report needs a source connection with tables -- "
                                                          "add a connection and run discovery first."))
    return scan_report.render(tid, lambda c, d: url_for("document_view", connection_id=c or WORKSPACE_CID,
                                                        document_id=d))


# the ONE consolidated question register (Part A, read-only): every document's "What to confirm"
# merged by topic, every origin kept; roles as the templates name them; priority and best guess never invented.
@app.route("/questions")
def questions_page():
    import question_register
    tid = get_active_tenant()["tenant_id"]
    show_all = request.args.get("all") == "1"
    return render_template("questions.html", active="documents", page_title="Questions",
                           entries=question_register.entries(tid, include_not_raised=show_all), show_all=show_all,
                           message=request.args.get("message"), affected=question_register.affected(tid))


# the RAID log (SAR-08's registers): entries from the RAID catalog, linked to the questions;
# a person records owner / dates / ratings and closes or reopens an entry, always with a reason.
# full-version -- absent from the open edition.
pass  # (full-version code removed in the open edition)


# targeted regeneration: generate again exactly the documents whose answers changed.
@app.route("/questions/regenerate", methods=["POST"])
@auth.admin_required
def questions_regenerate():
    import question_register
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    user = auth.current_user() or {}
    done = question_register.regenerate_affected(tid, user.get("email"))
    if not done:
        return redirect(url_for("questions_page", message="No document needed regenerating."))
    parts = [f"{r['document_id']} {r['from_version']} -> {r['version']}" + (" (not stored: the checks found problems)"
                                                                              if r["problems"] else "") for r in done]
    return redirect(url_for("questions_page", message="Generated again: " + "; ".join(parts) + "."))


# answering a question ONCE (Part B): an option, your own words, or "don't know" (stays open).
@app.route("/questions/answer", methods=["POST"])
@auth.admin_required
def questions_answer():
    import question_register
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    ref = request.form.get("question_ref", "")
    kind = request.form.get("kind", "custom")
    user = auth.current_user() or {}
    try:
        r = question_register.answer(tid, ref, kind, user.get("email") or user.get("display_name") or "",
                                     text=request.form.get("text"), option=request.form.get("option"), channel="page")
    except ValueError as exc:
        return redirect(url_for("questions_page", message=f"Not done: {exc}"))
    msg = (f"{r['question_ref']}: \"don't know\" recorded -- the question stays open." if r["kind"] == "dont_know"
           else f"{r['question_ref']}: answer recorded.")
    return redirect(url_for("questions_page", message=msg))


@app.route("/documents/generate", methods=["POST"])
@auth.admin_required
def documents_generate():
    import doc_generate
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    cid, did = request.form.get("connection_id", ""), request.form.get("document_id", "")
    _doc_connection(tid, cid)
    if (cid == WORKSPACE_CID) != (did in doc_generate.WORKSPACE) or \
            (did not in dict(DOCUMENTS_OFFERED) and did not in doc_generate.WORKSPACE):
        abort(404)
    try:
        r = doc_generate.generate(tid, _cid(cid), did, (auth.current_user() or {}).get("email"))
    except ValueError as exc:
        return redirect(url_for("documents_page", message=f"Not done: {exc}"))
    if r["problems"]:
        why = "; ".join(f"{p['where']}: {p['message']}" for p in r["problems"][:5])
        msg = f"Not done: {did} was not stored -- the checks found problems. {why}"
    else:
        state = "new version" if r["created"] else "the evidence has not changed, so this is still the latest version"
        msg = f"{did} version {r['version']}: {state} ({r['readiness']})."
    return redirect(url_for("documents_page", message=msg))


@app.route("/documents/<connection_id>/<document_id>")
def document_view(connection_id, document_id):
    import doc_generate
    import doc_render
    tid = get_active_tenant()["tenant_id"]
    conn = _doc_connection(tid, connection_id)
    doc = doc_generate.load(tid, _cid(connection_id), document_id, request.args.get("version") or None)
    if doc is None:
        abort(404)
    return render_template("document_view.html", active="documents", page_title=f"{doc.document_id} {doc.title}",
                           connection=conn, doc=doc, body=doc_render.render_html(doc),
                           versions=doc_generate.versions(tid, _cid(connection_id), document_id))


@app.route("/documents/<connection_id>/<document_id>/markdown")
def document_markdown(connection_id, document_id):
    import doc_generate
    import doc_render
    tid = get_active_tenant()["tenant_id"]
    _doc_connection(tid, connection_id)
    doc = doc_generate.load(tid, _cid(connection_id), document_id, request.args.get("version") or None)
    if doc is None:
        abort(404)
    return Response(doc_render.render_markdown(doc), mimetype="text/markdown", headers={
        "Content-Disposition": f'attachment; filename="{doc.document_id}_v{doc.version}.md"'})


# PDF and Word as PROPER DOCUMENTS (doc_export.py: cover, contents, numbered sections, labels,
# evidence appendix, page X of Y), built from the same stored document as the page and the Markdown -- not a printout.
_EXPORTS = {"pdf": ("application/pdf", "render_pdf"),
            "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "render_docx"),
            "odcs": ("application/zip", None)}  # SAR-12 only


@app.route("/documents/<connection_id>/<document_id>/<fmt>")
def document_export(connection_id, document_id, fmt):
    import doc_export
    import doc_generate
    if fmt not in _EXPORTS or (fmt == "odcs" and document_id != "SAR-12"):
        abort(404)
    tid = get_active_tenant()["tenant_id"]
    _doc_connection(tid, connection_id)
    doc = doc_generate.load(tid, _cid(connection_id), document_id, request.args.get("version") or None)
    if doc is None:
        abort(404)
    mimetype, fn = _EXPORTS[fmt]
    what = {"docx": "Word download", "odcs": "contract files download"}.get(fmt, "download")
    try:
        if fmt == "odcs":  # the ODCS contract files of a stored SAR-12 version, built from that version
            import doc_odcs
            data, name = doc_odcs.bundle(doc), doc_odcs.zip_name(doc)
        else:
            data, name = getattr(doc_export, fn)(doc), doc_export.file_name(doc, fmt)
    except ImportError:
        app.logger.exception("document export %s: library missing", fmt)
        return redirect(url_for("documents_page", message=f"Not done: the {what} needs the updated app "
                                                          "image. Ask the administrator to update the app."))
    return Response(data, mimetype=mimetype, headers={"Content-Disposition": f'attachment; filename="{name}"'})


pass  # (full-version code removed in the open edition)


@app.route("/personal-data/<table_id>/choose", methods=["POST"])
@auth.admin_required
def personal_data_choose(table_id):
    import pii_encryption as P
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    col, mode = request.form.get("column", ""), request.form.get("mode", "")
    try:
        P.set_column_encryption(tid, table_id, col, mode, _admin_actor(), reason=request.form.get("reason") or None)
        msg = f"{col}: {mode} -- new landings follow it; apply it to the landed rows when you are ready."
    except (ValueError, PermissionError) as exc:
        msg = f"Not done: {exc}"
    return redirect(url_for("personal_data", message=msg))


pass  # (full-version code removed in the open edition)
pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


# =============================================================================================================
# the QUARANTINE page (item 4)
# =============================================================================================================
pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)
def _local(dt, zone):
    from zoneinfo import ZoneInfo
    return dt.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M") if dt else "-"


pass  # (full-version code removed in the open edition)


def _s_action(fn):
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    try:
        msg = fn(tid)
    except (ValueError, PermissionError) as exc:
        msg = f"Not done: {exc}"
    return redirect(url_for("schedules_page", message=msg))


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


@app.route("/your-data-layers/joins/confirm", methods=["POST"])
@auth.admin_required
def lq_joins_confirm():
    import join_measurement as J
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    try:
        r = J.confirm_proposed(tid, request.form.getlist("rel"), _admin_actor())
        msg = f"{r['confirmed']} join(s) confirmed" + (f"; {len(r['skipped'])} skipped" if r["skipped"] else "") + "."
    except (ValueError, PermissionError) as exc:
        msg = f"Not done: {exc}"
    return redirect(url_for("your_data_layers", message=msg))


def _update_layer(layer_id, tid, action):
    if action == "deactivate":
        metadata.update_data_layer(layer_id, tid, active_flag=False)
    elif action == "reactivate":
        metadata.update_data_layer(layer_id, tid, active_flag=True)
    else:
        fields = {}
        for f in ("layer_name", "description", "layer_type", "default_storage_format", "target_connection_id"):
            v = request.form.get(f, "").strip()
            if v:
                fields[f] = v
        sequence_raw = request.form.get("sequence", "").strip()
        if sequence_raw.isdigit():
            fields["sequence"] = int(sequence_raw)
        metadata.update_data_layer(layer_id, tid, **fields)


@app.route("/review-template")
def review_template_page():
    """
    New: review_template.py has been
    CLI-only since it was built -- generate a workbook, edit it, apply it
    back, all via `docker compose exec`. This is the first UI front door
    onto it. Tenant-wide combined mode is the default and only
    option here -- picking a single connection is still possible via the
    CLI directly if that's ever genuinely what's wanted, but the common
    case (review everything for this tenant in one file) is what gets a
    UI button.
    """
    tid = get_active_tenant()["tenant_id"]
    # was `metadata.list_connections(tid)` -- passed
    # to the template but never actually referenced there (dead,
    # left over from before made generation tenant-wide-only).
    # Replaced with the REAL active-connection list, now actually shown,
    # so a person can see up front which connections will be combined.
    active_connections = governance.list_active_connections(tid, role="SOURCE")
    return render_template(
        "review_template.html", active="review_template", page_title="Bulk Review Template",
        active_connections=active_connections, message=request.args.get("message"), error=request.args.get("error"),
        last_result=session.pop("review_template_result", None),
    )


@app.route("/review-template/generate")
def generate_review_template_route():
    """
    GET, not POST -- this is a safe, side-effect-free read (same
    reasoning a download link anywhere else in the app would use), so a
    plain link rather than a form-submit is the right shape. Combined,
    tenant-wide mode always -- connection_id intentionally never
    passed from the UI.
    """
    tid = get_active_tenant()["tenant_id"]
    tmp_dir = tempfile.mkdtemp(prefix="byod_review_")
    out_path = os.path.join(tmp_dir, f"review_template_{tid}.xlsx")
    try:
        review_template.generate_review_template(None, out_path, tenant_id=tid)
    except ValueError as exc:
        return redirect(url_for("review_template_page", error=str(exc)))
    return send_file(out_path, as_attachment=True, download_name=f"review_template_{tid}.xlsx")


def _compact_for_session(result, max_items=8, max_len=220):
    """the apply result is stashed in Flask's default
    SIGNED-COOKIE session for the redirect. Browsers drop cookies over ~4KB
    silently, and per-sheet failure/warning lists (plus the
    pre-existing tables_skipped/columns_skipped lists, already unbounded)
    could exceed that -- the result panel would then just not appear.
    Lists are capped with an explicit "... and N more" entry so nothing is
    hidden without saying so; the full detail is in the server log."""
    def cap(items):
        items = [str(x)[:max_len] for x in items]
        return items if len(items) <= max_items else items[:max_items] + [f"... and {len(items) - max_items} more (see server log)"]
    out = {k: (cap(v) if isinstance(v, list) else v) for k, v in result.items() if k != "llm_sheets"}
    out["llm_sheets"] = {sheet: {k: (cap(v) if isinstance(v, list) else v) for k, v in r.items()}
                         for sheet, r in result.get("llm_sheets", {}).items()}
    return out


@app.route("/review-template/apply", methods=["POST"])
def apply_review_template_route():
    """
    Real tenant isolation enforced here
    expected_tenant_id is always the UI's own active tenant, from the
    session, never a form field a person could tamper with. A row in
    the uploaded file belonging to a different tenant is skipped and
    warned, not applied -- same as the CLI's own --tenant-id flag.
    """
    tid = get_active_tenant()["tenant_id"]
    file = request.files.get("file")
    if not file or not file.filename:
        return redirect(url_for("review_template_page", error="Choose a .xlsx file to upload."))
    if not file.filename.lower().endswith(".xlsx"):
        return redirect(url_for("review_template_page", error="Only .xlsx files are accepted -- upload the file generate produced (edited), not a converted copy."))

    tmp_dir = tempfile.mkdtemp(prefix="byod_review_upload_")
    saved_path = os.path.join(tmp_dir, secure_filename(file.filename))
    file.save(saved_path)
    try:
        result = review_template.apply_review_template(saved_path, actor=session.get("user_email", "ui"), expected_tenant_id=tid)
        session["review_template_result"] = _compact_for_session(result)
        msg = (f"Applied: {result['tables_updated']} table(s), {result['columns_updated']} column(s) updated, "
               f"{result['approvals_applied']} AI approval(s) granted, "
               f"{result.get('ai_descriptions_accepted', 0)} AI description(s) accepted.")
        # LLM-step sheets -- one short clause per sheet that did anything.
        for sheet, r in result.get("llm_sheets", {}).items():
            if r["approved"] or r["rejected"] or r["updated"] or r["failed"]:
                msg += (f" {sheet}: {r['approved']} approved, {r['rejected']} rejected, {r['updated']} edited"
                        + (f", {len(r['failed'])} failed" if r["failed"] else "") + ".")
        return redirect(url_for("review_template_page", message=msg))
    except ValueError as exc:
        return redirect(url_for("review_template_page", error=str(exc)))


@app.route("/ask", methods=["GET"])
def ask_page():
    """
    revamped into a real chat interface (message
    bubbles, no full-page reload per question) that talks to /ask/api
    below. GET only now -- the page itself no longer submits a form;
    JS on the page calls the API and renders the response as a chat
    turn. connection_id is no longer collected from the person at all
    (direct request: "why connect a database from the UI
    the LLM should resolve that part") -- retrieval now searches every
    active connection under the tenant, and Layer 4/5 report back which
    table/connection actually answered, shown as a small caption under
    the answer instead of being asked for up front.
    """
    tid = get_active_tenant()["tenant_id"]
    llm_enabled = governance.llm_call_allowed(tid, requires_samples=False)
    return render_template("ask.html", active="ask", page_title="Ask MagnifyData", llm_enabled=llm_enabled)


@app.route("/ask/api", methods=["POST"])
def ask_api():
    """
    the real endpoint the chat UI calls per message
    -- one question in, one structured JSON result out, same real
    pipeline `layer5_execution.run()` always ran (nothing about the
    pipeline itself changed, only how the person reaches it). No
    connection_id in the request at all -- made it
    optional all the way down to Layer 3's SQL, so `None` here means
    "search every active connection under the tenant," not a narrowed
    default. Returns which table/connection actually answered (when the
    result has one) so the UI can show it as provenance, not ask for it
    as a precondition.
    """
    tid = get_active_tenant()["tenant_id"]
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):   # a non-object JSON body is a plain 400, not a 500
        return Response("The request body must be a JSON object.", status=400, mimetype="text/plain")
    question = (payload.get("question") or "").strip()
    if not question:
        return jsonify({"status": "failure", "error": "Type a question first."}), 400
    if not governance.llm_call_allowed(tid, requires_samples=False):
        return jsonify({"status": "failure", "error": "Magnify Data Consultant mode is DISABLED for this tenant -- enable it on the AI Configuration page first."}), 400
    try:
        # the question runs as the person asking -- their role and who they are
        # the role and the person come from the DATABASE (auth.current_user), never the cookie
        _asker = auth.current_user() or {}
        result = layer5_execution.run(tid, None, question, role=_asker.get("role") or "analyst",
                                      person=_asker.get("email") or _asker.get("user_id"))
    except Exception as exc:  # noqa: BLE001 -- a chat turn must always get a structured reply, never a 500 page
        import public_errors
        result = {"status": "failure", "error": public_errors.public_message(
            "Something went wrong while answering, so there is no answer.", exc)}
    return jsonify(result)


@app.route("/facts")
def facts_page():
    """
    New (per the UI revamp audit this session): the Facts Overview page
    the proposed DISCOVER -> UNDERSTAND -> FACTS -> AI AGENT journey
    needs as its third stage, previously entirely unwired -- no route
    existed anywhere for `intelligence_fact`
    even though Profile Facts are real, live data as of this
    session's live run. Scoped HONESTLY to what actually exists: Profile
    Facts plus Job 3a Analytical Facts with their
    review queue. Metric-Value Facts (Job 2) and Job 3b's cross-table
    materializations are still design-only, nothing to show yet.
    """
    tid = get_active_tenant()["tenant_id"]
    facts = database.fetch_all(
        """
        SELECT f.fact_id, f.fact_type, f.fact_subtype, f.fact_text, f.computed_at,
               s.table_id, s.column_name, t.table_name, c.connection_name
        FROM intelligence_fact f
        JOIN intelligence_fact_source s ON s.fact_id = f.fact_id
        JOIN table_metadata t ON t.table_id = s.table_id
        JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE f.tenant_id = :tid AND f.fact_type = 'profile'
        ORDER BY t.table_name, s.column_name NULLS FIRST, f.fact_subtype
        """,
        {"tid": tid},
    )
    # fact_type = 'profile' added above -- an Analytical
    # Fact's group_aggregate has TWO source rows (grouping_key + measure),
    # so the unfiltered join would have listed every one twice. Analytical
    # Facts get their own query, joined on the grouping_key source only.
    analytical = database.fetch_all(
        """
        SELECT f.fact_id, f.fact_subtype, f.fact_text, f.computed_at, f.is_reviewed, f.active_flag, f.reviewed_by,
               t.table_name, s.column_name AS dimension, c.connection_name,
               (SELECT m.column_name FROM intelligence_fact_source m WHERE m.fact_id = f.fact_id AND m.role = 'measure') AS measure
        FROM intelligence_fact f
        JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'grouping_key'
        JOIN table_metadata t ON t.table_id = s.table_id
        JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE f.tenant_id = :tid AND f.fact_type = 'analytical'
        ORDER BY t.table_name, s.column_name, measure NULLS FIRST
        """,
        {"tid": tid},
    )
    # Job 2 -- current value of each confirmed metric.
    metric_values = database.fetch_all(
        """
        SELECT f.fact_id, f.fact_text, f.computed_at, m.metric_name, t.table_name, c.connection_name
        FROM intelligence_fact f
        JOIN metric_metadata m ON m.metric_id = f.source_metric_id
        LEFT JOIN table_metadata t ON t.table_id = m.base_table_id
        LEFT JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE f.tenant_id = :tid AND f.fact_type = 'metric_value'
        ORDER BY m.metric_name
        """,
        {"tid": tid},
    )
    # flag facts past their workspace freshness limit
    # they are not served to Ask MagnifyData until refreshed.
    cutoffs = facts_layer.staleness_cutoffs(tid)
    for f in facts:
        f["stale"] = facts_layer.is_stale(f["fact_type"], f["computed_at"], cutoffs)
    for f in analytical:
        f["stale"] = facts_layer.is_stale("analytical", f["computed_at"], cutoffs)
    for f in metric_values:
        f["stale"] = facts_layer.is_stale("metric_value", f["computed_at"], cutoffs)
    pending = [f for f in analytical if not f["is_reviewed"]]
    approved = [f for f in analytical if f["is_reviewed"] and f["active_flag"]]
    rejected = [f for f in analytical if f["is_reviewed"] and not f["active_flag"]]
    connections = governance.list_active_connections(tid, role="SOURCE")  # was unfiltered, an inactive connection was fully selectable from this trigger
    return render_template(
        "facts.html", active="facts", page_title="Facts", facts=facts, connections=connections,
        pending_analytical=pending, approved_analytical=approved, rejected_analytical=rejected, metric_values=metric_values,
        sample_consent=governance.sample_data_allowed(tid),
        message=request.args.get("message"),
    )


@app.route("/facts/generate-analytical", methods=["POST"])
def generate_analytical_facts_route():
    """Job 3a -- deterministic GROUP BY queries against
    the live source, no LLM call, so (like /facts/generate) no cost
    confirmation step. Results land UNREVIEWED; nothing is retrievable
    until approved below."""
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    try:
        result = facts_layer.extract_analytical_facts(tid, connection_id)
        if result.get("blocked"):
            msg = f"Analytical Facts not generated: {result['blocked']}"
        else:
            msg = (f"Analytical Facts: {result['facts_created']} created, {result['facts_updated']} updated, "
                   f"{result['facts_unchanged']} unchanged, {result['facts_retired']} retired, "
                   f"{result['facts_skipped_rejected']} previously rejected (skipped). {result['pending_review']} awaiting review.")
            if result["dimensions_failed"] or result["dimensions_over_threshold"]:
                msg += (f" {result['dimensions_failed']} grouping column(s) failed to query, "
                        f"{result['dimensions_over_threshold']} exceeded their cardinality threshold and were not stored.")
    except governance.ConnectionUnavailableError as exc:
        msg = f"Analytical Facts not generated: {exc}"
    except Exception as exc:
        msg = _public_failure("Analytical Facts generation", exc)
    return redirect(url_for("facts_page", message=msg))


@app.route("/facts/generate-metric-values", methods=["POST"])
def generate_metric_values_route():
    """Job 2 -- runs each confirmed metric's expression
    once against the live source (validated exactly like a live answer).
    No LLM call and no review step: the metric definition was already
    human-confirmed."""
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    try:
        r = facts_layer.extract_metric_value_facts(tid, connection_id)
        msg = (f"Metric values: {r['facts_created']} new, {r['facts_updated']} updated, {r['facts_unchanged']} unchanged, "
               f"{r['facts_retired']} retired.")
        if r["failed"]:
            msg += f" {len(r['failed'])} could not be computed: " + "; ".join(r["failed"][:5]) + (" ..." if len(r["failed"]) > 5 else "")
    except governance.ConnectionUnavailableError as exc:
        msg = f"Metric values not computed: {exc}"
    except Exception as exc:
        msg = _public_failure("Metric value computation", exc)
    return redirect(url_for("facts_page", message=msg))


@app.route("/facts/analytical/<fact_id>", methods=["POST"])
def review_analytical_fact_route(fact_id):
    """Approve/reject one Analytical Fact. Tenant ownership and fact_type
    are enforced inside facts_layer._review_analytical_fact() (WHERE
    tenant_id = ... AND fact_type = 'analytical') -- a False return means
    not this tenant's / not analytical, so 404, same as every other
    tenant-scoped POST route here."""
    tid = get_active_tenant()["tenant_id"]
    action = request.form.get("action", "")
    if action == "confirm":
        ok = facts_layer.confirm_analytical_fact(fact_id, tid, reviewed_by=get_active_actor())
    elif action == "reject":
        ok = facts_layer.reject_analytical_fact(fact_id, tid, reviewed_by=get_active_actor())
    else:
        abort(400)
    if not ok:
        abort(404)
    return redirect(url_for("facts_page", message=f"Analytical fact {'approved' if action == 'confirm' else 'rejected'}."))


@app.route("/facts/analytical/confirm-all", methods=["POST"])
def confirm_all_analytical_facts_route():
    tid = get_active_tenant()["tenant_id"]
    n = facts_layer.confirm_all_pending_analytical_facts(tid, reviewed_by=get_active_actor())
    return redirect(url_for("facts_page", message=f"{n} analytical fact(s) approved. Run embeddings (AI Layer) to make them retrievable."))


@app.route("/facts/generate", methods=["POST"])
def generate_facts_route():
    """Triggers facts_layer.extract_profile_facts() -- deterministic
    reshape of already-profiled data, no LLM call,
    no review gate needed, so unlike the three /suggest routes below
    this needs no confirmation step."""
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    connection = metadata.get_connection(connection_id)
    if connection is None or connection.get("tenant_id") != tid:
        abort(404)
    try:
        result = facts_layer.extract_profile_facts(tid, connection_id)
        msg = (f"Facts generated: {result['facts_created']} created, {result['facts_updated']} updated, "
               f"{result['facts_unchanged']} unchanged, {result['facts_skipped']} skipped.")
    except Exception as exc:
        msg = _public_failure("Facts generation", exc)
    return redirect(url_for("facts_page", message=msg))


@app.route("/metrics")
def metrics_page():
    """Phase 10 /. List + create, one page,
    same shape as data_layers() -- metrics are a small, admin-managed
    config object, not large enough to warrant a separate list/detail
    split yet."""
    tid = get_active_tenant()["tenant_id"]
    rows = metrics.list_metrics(tid, include_inactive=True)
    suggested = metrics.list_suggested_metrics(tid)
    tables = metadata.list_tables(tid)
    connections = governance.list_active_connections(tid, role="SOURCE")  # was unfiltered, an inactive connection was fully selectable from this trigger
    return render_template(
        "metrics.html", active="metrics", page_title="Metrics", metrics=rows, suggested_metrics=suggested,
        tables=tables, connections=connections,
        message=request.args.get("message"), error=request.args.get("error"),
    )


@app.route("/metrics/suggest", methods=["POST"])
def suggest_metrics_route():
    """Triggers suggest_metrics.run() -- a real LLM call per eligible
    table, so unlike /facts/generate this follows /ai-layer/run's exact
    pattern: the UI's own submit button IS the confirmation
    (skip_confirm=True), same reasoning that pattern already documents."""
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    connection = metadata.get_connection(connection_id)
    if connection is None or connection.get("tenant_id") != tid:
        abort(404)
    try:
        if not governance.llm_call_allowed(tid, requires_samples=False):
            raise RuntimeError("llm_mode is DISABLED for this tenant -- enable it on the AI Layer page first.")
        created, cost = suggest_metrics.run(tid, connection_id, skip_confirm=True)
        msg = f"{created} metric(s) suggested (${cost:.6f}) -- review them below." if created else "No new metric suggestions (nothing eligible, or all tables already have one)."
    except Exception as exc:
        msg = _public_failure("Metric suggestion", exc)
    return redirect(url_for("metrics_page", message=msg))


@app.route("/metrics", methods=["POST"])
def create_metric_route():
    tid = get_active_tenant()["tenant_id"]
    metric_name = request.form.get("metric_name", "").strip()
    if not metric_name:
        return redirect(url_for("metrics_page"))
    base_table_id = request.form.get("base_table_id", "").strip() or None
    if metrics.metric_name_exists(tid, metric_name):  # a plain message, not a 500
        return redirect(url_for("metrics_page", error=f"A metric named '{metric_name}' already exists in this workspace."))
    try:
        metrics.create_metric(
            tid, metric_name,
            business_description=request.form.get("business_description", "").strip() or None,
            business_definition=request.form.get("business_definition", "").strip() or None,
            sql_expression=request.form.get("sql_expression", "").strip() or None,
            base_table_id=base_table_id,
            aggregation_method=request.form.get("aggregation_method", "").strip() or None,
            unit_of_measure=request.form.get("unit_of_measure", "").strip() or None,
            business_domain=request.form.get("business_domain", "").strip() or None,
            synonyms=request.form.get("synonyms", "").strip() or None,
        )
    except ValueError as exc:
        # base_table_id belonged to another tenant -- metrics.create_metric()'s own
        # cross-object check (mirrors metadata.assign_table_layer()'s pattern).
        return redirect(url_for("metrics_page", error=str(exc)))
    return redirect(url_for("metrics_page", message=f"Created metric '{metric_name}'."))


@app.route("/metrics/<metric_id>", methods=["POST"])
def update_metric_route(metric_id):
    """Deactivate/reactivate, or toggle ai_eligible -- tenant ownership
    enforced both here (404 guard) and again inside metrics.update_metric()
    (WHERE tenant_id = ...), same defense-in-depth pattern as
    update_data_layer_route()."""
    tid = get_active_tenant()["tenant_id"]
    if not metrics.metric_belongs_to_tenant(metric_id, tid):
        abort(404)
    action = request.form.get("action", "")
    if action == "deactivate":
        metrics.set_metric_active(metric_id, tid, False)
    elif action == "reactivate":
        metrics.set_metric_active(metric_id, tid, True)
    elif action == "toggle-ai-eligible":
        current = metrics.get_metric(metric_id)
        metrics.update_metric(metric_id, tid, ai_eligible=not current["ai_eligible"])
    elif action == "confirm":
        # promotes a suggest_metrics.py-proposed metric to
        # ai_eligible=True, is_reviewed=True -- the ONLY way a suggested metric
        # becomes usable for Layer 3's metric bypass.
        metrics.confirm_metric(metric_id, tid, reviewed_by=get_active_actor())
    elif action == "reject":
        metrics.reject_metric(metric_id, tid, reviewed_by=get_active_actor())
    return redirect(url_for("metrics_page"))


def _db_notes(tenant_id, table_id):
    """the database's comments and checked code labels per column, shown beside the descriptions
    (for people; never part of the embedded text). Empty if it fails."""
    try:
        import evidence_drafts
        return evidence_drafts.notes_for_table(tenant_id, table_id)
    except Exception:  # noqa: BLE001
        app.logger.warning("database notes could not be read", exc_info=True)
        return {}


def _value_proposals(tenant_id, table_id):
    """relationships proposed from matching values, waiting for a person (none if it fails)."""
    try:
        import find_value_links
        return find_value_links.proposals(tenant_id, table_id=table_id)
    except Exception:  # noqa: BLE001 -- the page still shows; the reason is in the server log
        app.logger.warning("value-match proposals could not be read", exc_info=True)
        return []


@app.route("/relationships/find", methods=["POST"])
@auth.admin_required
def relationships_find_route():
    """find relationships by matching values for one connection, from the Relationships page
    (find_value_links.find -- counts only, nothing leaves the database). What it finds is used at once."""
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    cid = request.form.get("connection_id", "")
    if not database.fetch_one("SELECT 1 FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                              {"c": cid, "t": tid}):
        abort(404)
    import find_value_links
    try:
        r = find_value_links.find(tid, cid)
        msg = (f"Matching values: {r['tables']} table(s) compared, {r['new']} new relationship(s) found and in use."
               + (" " + " ".join(r["notes"]) if r.get("notes") else ""))
    except Exception as exc:  # noqa: BLE001
        msg = _public_failure("Finding relationships", exc)
    return redirect(url_for("relationships_page", connection_id=cid, message=msg))


@app.route("/relationship/<relationship_id>/confirm", methods=["POST"])
def confirm_relationship_route(relationship_id):
    tid = get_active_tenant()["tenant_id"]
    table_id = request.form.get("table_id")
    _require_tenant_table(table_id, tid)
    relationships.confirm_relationship(relationship_id, reviewed_by=get_active_actor())
    return redirect(url_for("table_detail", table_id=table_id, message="Relationship confirmed."))


@app.route("/relationship/<relationship_id>/reject", methods=["POST"])
def reject_relationship_route(relationship_id):
    tid = get_active_tenant()["tenant_id"]
    table_id = request.form.get("table_id")
    _require_tenant_table(table_id, tid)
    relationships.reject_relationship(relationship_id, reviewed_by=get_active_actor())
    return redirect(url_for("table_detail", table_id=table_id, message="Relationship rejected."))


@app.route("/schema-changes")
def schema_changes():
    tid = get_active_tenant()["tenant_id"]
    drift = metadata.list_schema_changes(tid, limit=100)
    return render_template("schema_changes.html", active="schema", page_title="Schema changes", drift=drift)


# landing runs are full-version -- the Runs pages are absent from the open edition
# (C2): the landing runs pages are open -- the open edition lands to local files and lists its runs
@app.route("/runs")
def runs():
    tid = get_active_tenant()["tenant_id"]
    run_rows = metadata.list_runs(tid)
    for r in run_rows:
        if r.get("start_time") and r.get("end_time"):
            r["duration_seconds"] = (r["end_time"] - r["start_time"]).total_seconds()
        else:
            r["duration_seconds"] = None
    return render_template("runs.html", active="runs", page_title="Runs & monitoring", runs=run_rows)


@app.route("/runs/<run_id>")
def run_detail(run_id):
    tid = get_active_tenant()["tenant_id"]
    run = metadata.get_run(run_id, tid)
    if run is None:
        abort(404)
    if run.get("start_time") and run.get("end_time"):
        run["duration_seconds"] = (run["end_time"] - run["start_time"]).total_seconds()
    else:
        run["duration_seconds"] = None
    logs = metadata.list_etl_logs_for_run(run_id, tid)
    for l in logs:
        if l.get("start_time") and l.get("dateandtime"):
            l["duration_seconds"] = (l["dateandtime"] - l["start_time"]).total_seconds()
        else:
            l["duration_seconds"] = None
    return render_template("run_detail.html", active="runs", page_title=f"Run {run_id[:8]}", run=run, logs=logs)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


pass  # (full-version code removed in the open edition)


@app.route("/reference")
def reference_page():
    """
    a static, system-wide reference for "what do these
    standard checks actually mean" -- separate from any specific table's
    Profile/Quality tab (which shows what's CONFIGURED for that one
    table). Profiling attributes come straight from the real
    profiling_attributes table (the same rows profiling.py reads to know
    what to compute); DQ rule types come from data_quality.py's fixed,
    hardcoded RULE_TYPE_CATALOG, since the 10 V1 types are a deliberately
    controlled set, not tenant-configurable data.
    """
    return render_template(
        "reference.html", active="reference", page_title="Profiling & DQ Reference",
        profiling_attributes=profiling.get_active_attributes(),
        rule_types=data_quality.list_rule_type_catalog(),
    )


@app.route("/asset-building")
def asset_building_page():
    tid = get_active_tenant()["tenant_id"]
    source_connections = governance.list_active_connections(tid, role="SOURCE")  # was unfiltered (SOURCE-only but any active state) -- Manual Run executes immediately
    # the page offers only what this edition can do -- no landing, transformations or TARGET
    # connections in the open edition (the run skipped them silently; the page still offered them)
    can = _manual_run_abilities()
    target_connections = metadata.list_target_connections_for_tenant(tid) if can["transform"] else []
    result = session.pop("asset_building_result", None)
    if result and isinstance(result.get("sweeps"), list):
        result["sweep_table_count"] = sum(len(s.get("tables", [])) for s in result["sweeps"] if isinstance(s, dict))
    if result:
        # count newly auto-suggested+activated standard
        # DQ rules across every table this run touched, regardless of
        # which shape the result took (scope='sources'/'both' -> "sources"
        # list of per-connection dicts each with "tables"; scope=
        # 'transformations' -> "sweeps" list, same shape; a specific
        # connection_id -> "result"."tables" directly).
        def _tables_from(entries):
            out = []
            for e in entries or []:
                if isinstance(e, dict):
                    out.extend(e.get("tables") or [])
            return out

        all_tables = (
            _tables_from(result.get("sources"))
            + _tables_from(result.get("sweeps"))
            + ((result.get("result") or {}).get("tables") or [])
        )
        result["auto_dq_count"] = sum(len(t.get("dq_auto_suggested") or []) for t in all_tables if isinstance(t, dict))
    return render_template(
        "asset_building.html", active="asset_building", page_title="Manual Run",
        source_connections=source_connections, target_connections=target_connections,
        message=request.args.get("message"), result=result, can=can,
    )


def _manual_run_abilities() -> Dict[str, bool]:
    """what Manual Run can do in this edition (feature switches, not an edition check)."""
    # (C2): landing to local files is in both editions; landing into a target database is not
    return {"ingest": True, "targets": editions.enabled("landing_targets"),
            "transform": editions.enabled("transformations"),
            "schedule": editions.enabled("scheduling")}


@app.route("/asset-building/run", methods=["POST"])
@auth.admin_required   # starting a run is for administrators (rule)
def run_asset_building_route():
    tid = get_active_tenant()["tenant_id"]
    can = _manual_run_abilities()
    scope = request.form.get("scope", "both")
    connection_id = request.form.get("connection_id", "").strip() or None
    if not can["transform"]:
        # without transformations "everything" is the sources; asking for transformations, or a
        # TARGET connection (they exist for transformations), is refused in plain words instead of doing nothing
        if scope == "transformations":
            return redirect(url_for("asset_building_page",
                                    message="Not run: transformations are part of the full version."))
        scope = "sources"
    # phase toggles -- checkboxes are absent from
    # request.form entirely when unchecked (standard HTML behavior), so
    # "checked" means run this phase; catalog_only, if checked, overrides
    # the rest regardless of their state (matches flow_controller.run()'s
    # own catalog_only semantics).
    catalog_only = request.form.get("catalog_only") == "on"
    phase_kwargs = dict(
        discover_relationships=request.form.get("discover_relationships") == "on",
        run_ingestion=can["ingest"] and request.form.get("run_ingestion") == "on",
        run_profiling=request.form.get("run_profiling") == "on",
        run_dq=request.form.get("run_dq") == "on",
        catalog_only=catalog_only,
    )
    try:
        if connection_id:
            connection = metadata.get_connection(connection_id)
            if connection is None or connection.get("tenant_id") != tid:
                abort(404)
            if connection.get("role") == "TARGET" and not can["transform"]:
                return redirect(url_for("asset_building_page",
                                        message="Not run: target connections are part of the full version."))
            result = flow_controller.run(connection_id=connection_id, trigger_type="manual", **phase_kwargs)
        else:
            result = flow_controller.run(tenant_id=tid, scope=scope, trigger_type="manual", **phase_kwargs)
        session["asset_building_result"] = result
        msg = "Run complete -- see results below."
    except Exception as exc:
        msg = _public_failure("The run", exc)
    return redirect(url_for("asset_building_page", message=msg))


@app.route("/ai-layer")
def ai_layer_page():
    """
    Real, working page -- NOT one of the /mock/* placeholders (Ask AI,
    SQL Agent, Knowledge) elsewhere in the nav. Settings + a manual
    trigger for update_ai_layer.py's three phases (descriptions ->
    recompile -> embeddings), called directly
    in-process, same pattern as /asset-building/run's own
    flow_controller.run() call -- no subprocess, no background job
    queue (this app has neither).
    """
    tid = get_active_tenant()["tenant_id"]
    tenant_row = database.fetch_one("SELECT llm_mode, sample_data_consent FROM tenant_metadata WHERE tenant_id = :tid", {"tid": tid}) or {}
    llm_mode = tenant_row.get("llm_mode", "DISABLED")
    sample_data_consent = bool(tenant_row.get("sample_data_consent"))

    provider_config = database.fetch_one(
        "SELECT provider, model, dimensions, active_flag, created_at, updated_at FROM embedding_provider_config "
        "WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY created_at LIMIT 1",
        {"tid": tid},
    )  # credential deliberately never selected -- this page must never be able to display it, even encrypted

    connections = governance.list_active_connections(tid, role="SOURCE")  # was unfiltered, an inactive connection was fully selectable from this trigger

    recent_runs = database.fetch_all(
        "SELECT action, actor, details, created_at FROM governance_audit_log "
        "WHERE tenant_id = :tid AND action IN ('embedding_run', 'llm_description_run') "
        "ORDER BY created_at DESC LIMIT 20",
        {"tid": tid},
    )

    return render_template(
        "ai_layer.html", active="ai_layer", page_title="AI Layer",
        llm_mode=llm_mode, sample_data_consent=sample_data_consent, provider_config=provider_config, connections=connections,
        ask_join_policy=__import__("layer4_assembly").ask_join_policy(tid),
        local=_local_models_view(tid),
        hosted=_hosted_models_view(tid),
        classified={"view": __import__("classified_access").model_view(tid),
                    "grants": __import__("classified_access").grants(tid),
                    "views": __import__("classified_access").MODEL_VIEWS},
        recent_runs=recent_runs, last_result=session.pop("ai_layer_result", None),
        message=request.args.get("message"),
    )


def _ai_switch_audit(tid: str, action: str, before: Any, after: Any) -> None:
    """every change of the AI switches recorded -- who, when, from, to."""
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, :a, :u, :d)",
                     {"t": tid, "a": action, "u": (auth.current_user() or {}).get("email") or _admin_actor(),
                      "d": json.dumps({"from": before, "to": after})})


@app.route("/ai-layer/llm-mode", methods=["POST"])
@auth.admin_required
def set_llm_mode_route():
    """administrators only, with the form token -- before, anyone signed in could switch
    the AI on, unrecorded."""
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    mode = request.form.get("llm_mode", "DISABLED")
    if mode not in ("DISABLED", "METADATA_ONLY", "METADATA_AND_SAMPLES"):
        abort(400)
    before = (database.fetch_one("SELECT llm_mode FROM tenant_metadata WHERE tenant_id = :t", {"t": tid}) or {}).get("llm_mode")
    database.execute("UPDATE tenant_metadata SET llm_mode = :mode WHERE tenant_id = :tid", {"mode": mode, "tid": tid})
    _ai_switch_audit(tid, "llm_mode_set", before, mode)
    return redirect(url_for("ai_layer_page", message=f"llm_mode set to {mode}."))


@app.route("/ai-layer/sample-data-consent", methods=["POST"])
@auth.admin_required
def set_sample_data_consent_route():
    """a genuinely separate tenant-level consent flag
    from llm_mode above -- "may real values be extracted at all," not
    "may an LLM be called." Kept as its own route/form rather than
    folded into set_llm_mode_route(), matching the two settings being
    two independent axes, not two options of one control."""
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    consent = request.form.get("sample_data_consent", "false") == "true"
    before = (database.fetch_one("SELECT sample_data_consent FROM tenant_metadata WHERE tenant_id = :t",
                                 {"t": tid}) or {}).get("sample_data_consent")
    database.execute("UPDATE tenant_metadata SET sample_data_consent = :c WHERE tenant_id = :tid", {"c": consent, "tid": tid})
    _ai_switch_audit(tid, "sample_data_consent_set", before, consent)
    return redirect(url_for("ai_layer_page", message=f"Sample data extraction {'ALLOWED' if consent else 'NOT ALLOWED'}."))


@app.route("/ai-layer/ask-join-policy", methods=["POST"])
@auth.admin_required   # administrators only
def set_ask_join_policy_route():
    """which relationships Ask may join tables on; every change audited (who, when, from, to)."""
    import layer4_assembly
    _require_csrf()   # the per-form token, as on the connection forms (this setting changes what Ask may read)
    tid = get_active_tenant()["tenant_id"]
    policy = request.form.get("ask_join_policy", "")
    try:
        layer4_assembly.set_ask_join_policy(tid, policy, actor=session.get("user_email") or "unknown")
    except ValueError:
        return redirect(url_for("ai_layer_page", message="That choice is not one of the offered settings; nothing changed."))
    words = {"confirmed_and_suggested": "confirmed and suggested relationships",
             "confirmed_only": "confirmed relationships only"}[policy]
    return redirect(url_for("ai_layer_page", message=f"Ask now joins tables on {words}."))


def _hosted_models_view(tid: str) -> dict:
    """what the consultant and Ask use now (a broken read never fails the page)."""
    import hosted_models
    try:
        now = hosted_models.current(tid)
    except Exception:  # noqa: BLE001
        now = {r: None for r in hosted_models.ROLES}
    return {"now": now, "roles": hosted_models.ROLES, "words": hosted_models.ROLE_WORDS,
            "efforts": hosted_models.EFFORTS}


def _local_models_view(tid: str) -> Dict[str, Any]:
    """the machine, the choices per job, downloads in progress, and what this workspace uses."""
    import local_models
    try:
        view = local_models.choices(local_models.machine())
    except Exception as exc:  # noqa: BLE001 -- the page must still open
        return {"error": _public_failure("Checking this machine", exc)}
    view["installs"] = local_models.installs()
    view["downloading"] = any(r["status"] == "downloading" for r in view["installs"].values())
    view["in_use"] = {}
    for role, table in (("consultant", "chat_provider_config"), ("answers", "sql_agent_provider_config"),
                        ("search", "embedding_provider_config")):
        r = database.fetch_one(f"SELECT provider, model FROM {table} WHERE tenant_id = :t AND active_flag = TRUE "
                               f"ORDER BY updated_at DESC NULLS LAST LIMIT 1", {"t": tid})
        view["in_use"][role] = f"{r['provider']} / {r['model']}" if r else "not set"
    return view


@app.route("/ai-layer/classified", methods=["POST"])
@auth.admin_required
def classified_access_route():
    """an administrator sets what the model sees of classified columns, approves a user (per level)
    or withdraws an approval -- each change logged."""
    _require_csrf()
    import classified_access as CA
    tid = get_active_tenant()["tenant_id"]
    what = request.form.get("what", "")
    try:
        if what == "setting":
            CA.set_model_view(tid, request.form.get("model_view", ""), _admin_actor())
            msg = "Saved: what the model sees of classified columns."
        elif what == "grant":
            CA.grant(tid, request.form.get("user", "").strip(), request.form.get("level", ""), _admin_actor())
            msg = f"Approved {request.form.get('user', '').strip()} for {request.form.get('level', '')} data."
        elif what == "revoke":
            CA.revoke(tid, request.form.get("user", "").strip(), _admin_actor())
            msg = f"Withdrew {request.form.get('user', '').strip()}'s approval."
        else:
            msg = "Nothing changed."
    except (ValueError, PermissionError) as exc:
        msg = f"Not changed: {exc}"
    return redirect(url_for("ai_layer_page", message=msg))


@app.route("/ai-layer/local-models/install", methods=["POST"])
@auth.admin_required
def local_model_install_route():
    """start downloading a catalogue model (administrators); the page shows the progress."""
    _require_csrf()
    import local_models
    r = local_models.install_in_background(request.form.get("tag", ""), _admin_actor())
    return redirect(url_for("ai_layer_page", message=r["message"]))


@app.route("/ai-layer/local-models/use", methods=["POST"])
@auth.admin_required
def local_model_use_route():
    """choose an installed model for one job in this workspace (administrators)."""
    _require_csrf()
    import local_models
    tid = get_active_tenant()["tenant_id"]
    try:
        r = local_models.use(tid, request.form.get("role", ""), request.form.get("tag", ""), _admin_actor())
        msg = r["message"] + (" " + r["next"] if r["next"] else "")
    except (ValueError, PermissionError) as exc:
        msg = f"Not changed: {exc}"
    return redirect(url_for("ai_layer_page", message=msg))


@app.route("/ai-layer/hosted-model", methods=["POST"])
@auth.admin_required
def hosted_model_route():
    """the consultant's / Ask's hosted model from the page (administrators, the form token); the key
    tested once and the model checked against the key's own list before anything is stored (hosted_models.choose)."""
    _require_csrf()
    import hosted_models
    tid = get_active_tenant()["tenant_id"]
    f = request.form
    try:
        r = hosted_models.choose(tid, f.get("role", ""), f.get("provider", ""), f.get("model", ""), f.get("api_key", ""),
                                 _admin_actor(), endpoint=f.get("endpoint", ""),
                                 reasoning_effort=f.get("reasoning_effort", ""))
        msg = r["message"]
    except (ValueError, PermissionError) as exc:
        msg = f"Not stored: {exc}"
    except Exception as exc:  # noqa: BLE001
        msg = _public_failure("Saving the model", exc)
    return redirect(url_for("ai_layer_page", message=msg))


@app.route("/ai-layer/provider", methods=["POST"])
@auth.admin_required
def set_embedding_provider_route():
    """administrators only, with the form token; the key cleaned, refused when it cannot
    be a key and tested once before it is stored -- the same rule as the setup commands."""
    _require_csrf()
    import ai_keys
    tid = get_active_tenant()["tenant_id"]
    provider = request.form.get("provider", "openai")
    model = request.form.get("model", "").strip() or setup_embedding_provider.DEFAULT_MODEL.get(provider, "")
    dimensions = int(request.form.get("dimensions", 1536))
    raw = request.form.get("api_key", "")
    if not ai_keys.for_sending(raw):
        return redirect(url_for("ai_layer_page", message="No API key entered -- nothing saved."))
    try:
        api_key, said = ai_keys.prepare(raw, "https://api.openai.com/v1/embeddings",
                                        checker=ai_keys.check_gemini if provider == "gemini" else None)
    except ValueError as exc:
        return redirect(url_for("ai_layer_page", message=f"Not stored: {exc}"))
    try:
        setup_embedding_provider.upsert_provider_config(tid, provider, model, dimensions, api_key)
        msg = f"Provider config saved: {provider}/{model}. {said}"
    except Exception as exc:
        msg = _public_failure("Saving the provider configuration", exc)
    return redirect(url_for("ai_layer_page", message=msg))


@app.route("/ai-layer/run", methods=["POST"])
@auth.admin_required   # administrators only
def run_ai_layer_route():
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    dry_run = request.form.get("dry_run") == "on"
    skip_descriptions = request.form.get("skip_descriptions") == "on"

    connection = metadata.get_connection(connection_id)
    if connection is None or connection.get("tenant_id") != tid:
        abort(404)

    result = {"phase1": None, "phase2": None, "phase3": None, "error": None}
    try:
        # phase1_descriptions() no longer takes api_key
        # it resolves its own provider via chat_llm.call_chat(tenant_id, ...)
        # internally now. get_decrypted_api_key() removed from this call site
        # entirely -- it was never needed by Phase 2/3 either.
        if not skip_descriptions:
            if not governance.llm_call_allowed(tid, requires_samples=False):
                raise RuntimeError(f"llm_mode is DISABLED for this tenant -- enable it above first, or check 'skip descriptions'.")
            written, cost1 = update_ai_layer.phase1_descriptions(tid, connection_id, dry_run, skip_confirm=True)
            result["phase1"] = {"written": written, "cost": cost1}
        if not dry_run:
            compiled = update_ai_layer.phase2_recompile(tid, connection_id)
            result["phase2"] = {"compiled": compiled}
        tokens3, cost3 = update_ai_layer.phase3_embeddings(tid, connection_id, dry_run)
        result["phase3"] = {"tokens": tokens3, "cost": cost3}
        msg = "AI layer run complete -- see results below." if not dry_run else "Dry run complete -- nothing was called or written."
    except Exception as exc:
        msg = _public_failure("The AI layer run", exc)
        result["error"] = msg

    session["ai_layer_result"] = result
    return redirect(url_for("ai_layer_page", message=msg))


@app.route("/profiling")
def profiling_page():
    tid = get_active_tenant()["tenant_id"]
    connections = metadata.list_connections(tid)
    selected_connection_id = request.args.get("connection_id") or (connections[0]["connection_id"] if connections else None)

    if selected_connection_id and selected_connection_id not in {c["connection_id"] for c in connections}:
        abort(404)

    tables = []
    if selected_connection_id:
        for t in database.fetch_all(
            "SELECT * FROM table_metadata WHERE connection_id = :cid AND tenant_id = :tid AND active_flag = TRUE",
            {"cid": selected_connection_id, "tid": tid},
        ):
            profile_rows = profiling.get_latest_profile(t["table_id"])
            profile = None
            if profile_rows:
                profile = {}
                for row in profile_rows:
                    profile.setdefault(row["column_name"], {})[row["attribute_name"]] = row["attribute_value"]
            # "not yet run" UI state: a TRANSFORMED
            # table's target asset exists in the catalog before its
            # transformation ever runs, so an empty profile here can mean
            # "genuinely nothing profiled yet" (normal, needs a profiling
            # run) OR "this was never even executed" (a different, more
            # useful message). Only checked when profile is actually empty
            # -- has_successful_run() is a real query, no need to call it
            # for tables that already have profiling data.
            not_yet_run = False
            pass  # (full-version code removed in the open edition)
            tables.append({"table_id": t["table_id"], "table_name": t["table_name"], "profile": profile, "not_yet_run": not_yet_run})

    return render_template(
        "profiling.html", active="profiling", page_title="Profiling",
        connections=connections, selected_connection_id=selected_connection_id, tables=tables,
        message=request.args.get("message"),
    )


@app.route("/profiling/run", methods=["POST"])
@auth.admin_required   # the sibling -- a profiling run against the source
def run_profiling_route():
    connection_id = request.form.get("connection_id")
    tid = get_active_tenant()["tenant_id"]
    connection = metadata.get_connection(connection_id)
    if connection is None or connection.get("tenant_id") != tid:
        abort(404)
    try:
        if connection.get("connection_role") == "TARGET":
            # The synthetic local-landing anchor (and any real TARGET
            # connection) has no live SQL connection to build --
            # profile_connection() assumes one exists (correct for
            # SOURCE, wrong here). Profile each table individually via
            # profile_table_id(), which resolves each table's REAL
            # location through the effective-target cascade instead
            # same fix already applied to the
            # table-detail view, now applied to this button too.
            tables = database.fetch_all(
                "SELECT table_id FROM table_metadata WHERE connection_id = :cid AND tenant_id = :tid AND active_flag = TRUE",
                {"cid": connection_id, "tid": tid},
            )
            for t in tables:
                profiling.profile_table_id(t["table_id"])
            msg = f"Profiling complete for {len(tables)} table(s)."
        else:
            profiling.profile_connection(connection_id)
            msg = "Profiling complete."
    except Exception as exc:
        msg = _public_failure("Profiling", exc)
    return redirect(url_for("profiling_page", connection_id=connection_id, message=msg))


@app.route("/data-quality")
def data_quality_page():
    tid = get_active_tenant()["tenant_id"]
    tables = metadata.list_tables(tid)

    table_rows = []
    total_columns = 0
    columns_with_nulls = 0
    tables_profiled = 0

    for t in tables:
        profile_rows = profiling.get_latest_profile(t["table_id"])
        if not profile_rows:
            continue
        tables_profiled += 1
        by_col = {}
        for row in profile_rows:
            by_col.setdefault(row["column_name"], {})[row["attribute_name"]] = row["attribute_value"]
        col_count = len(by_col)
        nulls = sum(1 for m in by_col.values() if m.get("null_count") and m["null_count"] != "0")
        total_columns += col_count
        columns_with_nulls += nulls
        completeness_pct = round(100 * (1 - (nulls / col_count))) if col_count else 100
        table_rows.append({
            "table_id": t["table_id"], "table_name": t["table_name"],
            "columns_with_nulls": nulls, "total_columns": col_count, "completeness_pct": completeness_pct,
        })

    summary = {"tables_profiled": tables_profiled, "total_columns": total_columns, "columns_with_nulls": columns_with_nulls}

    overview = data_quality.get_quality_overview(tid)
    rules = data_quality.list_dq_rules(tid)
    for r in rules:
        r["description"] = data_quality.describe_rule(r["rule_type"], r["column_name"], r["rule_definition"])
        r["latest_execution"] = data_quality.get_latest_execution(r["rule_id"])
    issues = data_quality.list_issues(tid)

    return render_template(
        "data_quality.html", active="quality", page_title="Data quality",
        summary=summary, table_rows=table_rows, overview=overview, rules=rules, issues=issues,
        tables=tables, message=request.args.get("message"),
    )


@app.route("/data-quality/suggest", methods=["POST"])
def suggest_dq_rules_route():
    tid = get_active_tenant()["tenant_id"]
    table_id = request.form.get("table_id")
    _require_tenant_table(table_id, tid)
    # (extended per direct follow-up): the manual
    # "Re-run suggestions" button now matches the automated sweep exactly
    # -- auto-suggest AND auto-activate the 3 standard types, actor
    # `system:auto_dq_standard`, same as asset_building.py's post-profiling
    # call. Previously this called suggest_rules_from_profile() alone,
    # leaving everything in 'suggested'/'Never run' regardless of what the
    # automated sweep did elsewhere -- a real inconsistency, now closed.
    created = data_quality.suggest_and_activate_standard_rules(table_id, tid)
    msg = (f"Suggested, approved, and activated {len(created)} new standard rule(s) from the latest profile."
           if created else "No new rules to suggest (either no profiling data yet, or everything's already covered).")
    return redirect(url_for("data_quality_page", message=msg))


@app.route("/data-quality/rule", methods=["POST"])
def create_dq_rule_route():
    tid = get_active_tenant()["tenant_id"]
    table_id = request.form.get("table_id")
    _require_tenant_table(table_id, tid)
    rule_name = request.form.get("rule_name", "").strip()
    rule_type = request.form.get("rule_type")
    column_name = request.form.get("column_name", "").strip() or None
    severity = request.form.get("severity", "medium")
    owner = request.form.get("owner", "").strip() or None
    steward = request.form.get("steward", "").strip() or None
    definition_raw = request.form.get("rule_definition", "").strip() or "{}"

    try:
        rule_definition = json.loads(definition_raw)
    except json.JSONDecodeError as exc:
        return redirect(url_for("data_quality_page", message=f"rule_definition must be valid JSON: {exc}"))

    # Optional: where to land after creating the rule. Only used when the
    # form was submitted from somewhere OTHER than the standalone
    # /data-quality page (e.g. the table detail Quality tab's per-column
    # quick-add buttons) -- defaults to the old
    # behavior (always land on /data-quality) when not passed, so the
    # existing manual-create form on /data-quality itself is unaffected.
    # Restricted to a same-site relative path (must start with exactly one
    # "/", never "//...") so this can't be turned into an open redirect.
    next_url = request.form.get("next", "").strip()
    is_safe_next = next_url.startswith("/") and not next_url.startswith("//")

    try:
        data_quality.create_dq_rule(
            tid, table_id, rule_name, rule_type, rule_definition, column_name=column_name,
            severity=severity, owner=owner, steward=steward, status="suggested", actor=get_active_actor(),
        )
        msg = f"Rule '{rule_name}' created (status: suggested)."
    except data_quality.InvalidRuleDefinitionError as exc:
        msg = f"Could not create rule: {exc}"

    if is_safe_next:
        sep = "&" if "?" in next_url else "?"
        return redirect(f"{next_url}{sep}message={_urlquote(msg)}")
    return redirect(url_for("data_quality_page", message=msg))


def _require_tenant_dq_rule(rule_id, tid):
    rule = data_quality.get_dq_rule(rule_id)
    if rule is None or rule["tenant_id"] != tid:
        abort(404)
    return rule


@app.route("/data-quality/rule/<rule_id>/transition", methods=["POST"])
def transition_dq_rule_route(rule_id):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_dq_rule(rule_id, tid)
    new_status = request.form.get("new_status")
    try:
        data_quality.transition_rule_status(rule_id, new_status, actor=get_active_actor())
        msg = f"Rule moved to '{new_status}'."
    except data_quality.InvalidStatusTransitionError as exc:
        msg = str(exc)
    return redirect(url_for("data_quality_page", message=msg))


@app.route("/data-quality/rule/<rule_id>/run", methods=["POST"])
def run_dq_rule_route(rule_id):
    tid = get_active_tenant()["tenant_id"]
    _require_tenant_dq_rule(rule_id, tid)
    result = data_quality.evaluate_dq_rule(rule_id)
    if result["status"] == "success":
        msg = f"Evaluated: {result['passed_records']}/{result['total_records']} passed ({result['pass_percentage']}%)."
    else:
        msg = f"Evaluation failed: {result['error_message']}"
    return redirect(url_for("data_quality_page", message=msg))


@app.route("/data-quality/issue/<issue_id>/acknowledge", methods=["POST"])
def acknowledge_dq_issue_route(issue_id):
    tid = get_active_tenant()["tenant_id"]
    issue = database.fetch_one("SELECT tenant_id FROM dq_issue WHERE issue_id = :id", {"id": issue_id})
    if issue is None or issue["tenant_id"] != tid:
        abort(404)
    data_quality.acknowledge_issue(issue_id, actor=get_active_actor())
    return redirect(url_for("data_quality_page", message="Issue acknowledged."))


@app.route("/data-quality/issue/<issue_id>/resolve", methods=["POST"])
def resolve_dq_issue_route(issue_id):
    tid = get_active_tenant()["tenant_id"]
    issue = database.fetch_one("SELECT tenant_id FROM dq_issue WHERE issue_id = :id", {"id": issue_id})
    if issue is None or issue["tenant_id"] != tid:
        abort(404)
    data_quality.resolve_issue(issue_id, actor=get_active_actor())
    return redirect(url_for("data_quality_page", message="Issue marked resolved."))


@app.route("/data-quality/issue/<issue_id>/remediation", methods=["POST"])
def create_dq_remediation_route(issue_id):
    tid = get_active_tenant()["tenant_id"]
    issue = database.fetch_one("SELECT tenant_id FROM dq_issue WHERE issue_id = :id", {"id": issue_id})
    if issue is None or issue["tenant_id"] != tid:
        abort(404)
    action = request.form.get("action", "").strip()
    assigned_to = request.form.get("assigned_to", "").strip() or None
    if not action:
        return redirect(url_for("data_quality_page", message="Remediation action text is required."))
    data_quality.create_remediation(issue_id, action, assigned_to=assigned_to, actor=get_active_actor())
    return redirect(url_for("data_quality_page", message="Remediation action logged."))


@app.route("/relationships")
def relationships_page():
    tid = get_active_tenant()["tenant_id"]
    connections = metadata.list_connections(tid)
    selected_connection_id = request.args.get("connection_id") or (connections[0]["connection_id"] if connections else None)

    if selected_connection_id and selected_connection_id not in {c["connection_id"] for c in connections}:
        abort(404)

    rels = []
    table_names = {}
    svg_nodes, svg_edges = [], []
    svg_width, svg_height = 760, 220

    if selected_connection_id:
        rels = relationships.get_relationships_for_connection(selected_connection_id)
        conn_tables = database.fetch_all(
            "SELECT table_id, table_name FROM table_metadata WHERE connection_id = :cid", {"cid": selected_connection_id}
        )
        table_names = {t["table_id"]: t["table_name"] for t in conn_tables}

        node_ids = sorted({r["source_table_id"] for r in rels} | {r["target_table_id"] for r in rels})
        positions = {}
        if node_ids:
            spacing = svg_width / (len(node_ids) + 1)
            for i, nid in enumerate(node_ids):
                positions[nid] = (spacing * (i + 1), 60)
            svg_nodes = [{"x": positions[n][0], "y": positions[n][1], "label": table_names.get(n, n)} for n in node_ids]
            svg_edges = [
                {
                    "x1": positions[r["source_table_id"]][0], "y1": positions[r["source_table_id"]][1] + 16,
                    "x2": positions[r["target_table_id"]][0], "y2": positions[r["target_table_id"]][1] - 16,
                    "type": r["relationship_type"],
                }
                for r in rels if r["source_table_id"] in positions and r["target_table_id"] in positions
            ]

    return render_template(
        "relationships.html", active="relationships", page_title="Relationships",
        connections=connections, selected_connection_id=selected_connection_id,
        rels=rels, table_names=table_names, svg_nodes=svg_nodes, svg_edges=svg_edges,
        svg_width=svg_width, svg_height=svg_height, message=request.args.get("message"),
    )


@app.route("/explorer")
def data_explorer_page():
    """
    Data Explorer Milestone 1 (shell) -- deliberately isolated from every
    other route in this file: it doesn't touch semantic.py/governance.py/
    profiling.py, only reads table_metadata for the asset picker. See
    explorer_service.py's module docstring for the current Security
    integration status (Milestone 5 not yet wired in -- unmasked data).

    The asset picker only lists tables explorer_target_resolver.
    list_explorable_tables() confirms are ACTUALLY queryable right now
    (resolved through the full table -> connection -> tenant cascade,
    with real existence checks) -- not every table_metadata row
    regardless of whether querying it would immediately fail. A table
    landing in a configured database target, or configured for Iceberg
    but never actually ingested, simply doesn't appear -- there's nothing
    to click that would only fail after the fact.
    """
    tid = get_active_tenant()["tenant_id"]
    tables = explorer_target_resolver.list_explorable_tables(tid)
    return render_template(
        "data_explorer.html", active="explorer", page_title="Data Explorer",
        explorer_mode=explorer_service.explorer_mode(),   # 'source' or 'landed' -- the page says which
        tables=tables,
    )


@app.route("/explorer/query", methods=["POST"])
def data_explorer_query():
    """
    JSON endpoint -- the SQL workspace calls this via fetch() so results
    render without a full page reload (own query state, per the
    implementation plan's isolation principle). Returns the exact dict
    explorer_service.run_query() produces, including the mandatory
    security_status field the UI must surface.
    """
    tid = get_active_tenant()["tenant_id"]
    table_id = request.form.get("table_id")
    sql = request.form.get("sql", "")
    if not table_id:
        return jsonify({"status": "error", "error": "No asset selected.", "security_status": "unmasked"})
    # the page's row-limit picker -- only these values; anything else is the default (1,000)
    try:
        max_rows = int(request.form.get("max_rows") or 0)
    except ValueError:
        max_rows = 0
    if max_rows not in EXPLORER_ROW_LIMITS:
        max_rows = explorer_service.DEFAULT_MAX_ROWS
    result = explorer_service.run_query(table_id, tid, sql, actor=get_active_actor(), max_rows=max_rows)
    try:   # into this person's private history; a failed recording never breaks the query
        import explorer_history
        explorer_history.record_run(tid, _explorer_person(), table_id, sql, result)
    except Exception:  # noqa: BLE001
        app.logger.warning("Explorer history could not be recorded", exc_info=True)
    return jsonify(result)


EXPLORER_ROW_LIMITS = (100, 500, 1000)   # the picker's choices; 1,000 is the engine's ceiling


def _explorer_person() -> str:
    """whose history / saved queries -- the signed-in person; 'local' when sign-in is switched off."""
    user = auth.current_user()
    return (user or {}).get("user_id") or "local"


@app.route("/explorer/history")
def data_explorer_history():
    """this person's own query history, newest first (JSON)."""
    import explorer_history
    tid = get_active_tenant()["tenant_id"]
    return jsonify({"history": explorer_history.list_history(tid, _explorer_person())})


@app.route("/explorer/history/clear", methods=["POST"])
def data_explorer_history_clear():
    import explorer_history
    tid = get_active_tenant()["tenant_id"]
    return jsonify({"cleared": explorer_history.clear_history(tid, _explorer_person())})


@app.route("/explorer/saved", methods=["GET", "POST"])
def data_explorer_saved():
    """this person's saved queries -- GET lists them; POST saves (the same name replaces)."""
    import explorer_history
    tid = get_active_tenant()["tenant_id"]
    if request.method == "GET":
        return jsonify({"saved": explorer_history.list_saved(tid, _explorer_person())})
    try:
        query_id = explorer_history.save_query(tid, _explorer_person(), request.form.get("name", ""),
                                               request.form.get("sql", ""), request.form.get("table_id") or None)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"query_id": query_id})


@app.route("/explorer/saved/<query_id>/delete", methods=["POST"])
def data_explorer_saved_delete(query_id):
    import explorer_history
    tid = get_active_tenant()["tenant_id"]
    return jsonify({"deleted": explorer_history.delete_saved(tid, _explorer_person(), query_id)})


@app.route("/explorer/tree")
def data_explorer_tree():
    """the workbench navigator -- connection > schema > table for the tables this workspace can
    query in the Explorer (read-only JSON; columns load per table from /explorer/schema)."""
    tid = get_active_tenant()["tenant_id"]
    return jsonify({"connections": explorer_service.explorer_tree(tid)})


@app.route("/explorer/details/<table_id>")
def data_explorer_details(table_id):
    """the workbench's details pane -- what the catalog knows about a table, or one column of it
    (?column=name). Read-only JSON; 404 when the table is not this workspace's or the column does not exist."""
    tid = get_active_tenant()["tenant_id"]
    column = (request.args.get("column") or "").strip() or None
    d = explorer_service.explorer_details(tid, table_id, column)
    if d is None:
        return jsonify({"error": "Not found in this workspace."}), 404
    return jsonify(d)


@app.route("/explorer/schema/<table_id>")
def data_explorer_schema(table_id):
    """Lightweight schema preview for the asset picker -- reads column_metadata only, never touches the physical target file. Tenant-scoped like every other table_id route."""
    tid = get_active_tenant()["tenant_id"]
    table = database.fetch_one("SELECT table_name FROM table_metadata WHERE table_id = :id AND tenant_id = :tid AND active_flag = TRUE", {"id": table_id, "tid": tid})
    if table is None:
        return jsonify({"error": "not found"}), 404
    columns = database.fetch_all(
        "SELECT column_name, data_type, COALESCE(is_primary_key, FALSE) AS is_primary_key "   # key icon in the tree
        "FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position",
        {"id": table_id},
    )
    return jsonify({"table_name": table["table_name"], "columns": columns})


@app.route("/semantics")
def semantics_page():
    tid = get_active_tenant()["tenant_id"]
    glossary = semantic.get_glossary_terms(tid)
    suggested_glossary = semantic.list_suggested_glossary_terms(tid)
    semantic_tables = database.fetch_all(
        """
        SELECT t.table_id, t.table_name, s.business_name, s.business_description
        FROM table_metadata t
        LEFT JOIN semantic_table_metadata s ON s.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.active_flag = TRUE
        ORDER BY t.table_name
        """,
        {"tid": tid},
    )
    tables = metadata.list_tables(tid)
    connections = governance.list_active_connections(tid, role="SOURCE")  # was unfiltered, an inactive connection was fully selectable from this trigger
    rules = business_rules.list_business_rules(tid)
    for r in rules:
        r["conditions_summary"] = business_rules.describe_conditions(r["conditions"])
        r["latest_execution"] = business_rules.get_latest_execution(r["rule_id"])
    suggested_rules = business_rules.list_suggested_rules(tid)
    for r in suggested_rules:
        r["conditions_summary"] = business_rules.describe_conditions(r["conditions"])
    pending_links = semantic.list_glossary_mappings(tid, status="pending")
    return render_template(
        "semantics.html", active="semantics", page_title="Semantics",
        glossary=glossary, suggested_glossary=suggested_glossary, semantic_tables=semantic_tables,
        tables=tables, connections=connections, rules=rules, suggested_rules=suggested_rules,
        pending_links=pending_links, glossary_packs=_glossary_packs(),
        message=request.args.get("message"),
    )


pass  # (full-version code removed in the open edition)


@app.route("/semantics/glossary-link/<mapping_id>/<action>", methods=["POST"])
def review_glossary_link_route(mapping_id, action):
    tid = get_active_tenant()["tenant_id"]
    if action not in ("confirm", "reject"):
        abort(404)
    try:
        (semantic.confirm_glossary_mapping if action == "confirm" else semantic.reject_glossary_mapping)(
            mapping_id, tid, actor=get_active_actor())
    except ValueError:
        abort(404)
    return redirect(url_for("semantics_page", message=f"Link {'confirmed' if action == 'confirm' else 'rejected'}."))


@app.route("/semantics/glossary-term/suggest", methods=["POST"])
def suggest_glossary_terms_route():
    """Same pattern as /metrics/suggest -- real LLM spend, UI submit IS
    the confirmation (skip_confirm=True)."""
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    connection = metadata.get_connection(connection_id)
    if connection is None or connection.get("tenant_id") != tid:
        abort(404)
    try:
        if not governance.llm_call_allowed(tid, requires_samples=False):
            raise RuntimeError("llm_mode is DISABLED for this tenant -- enable it on the AI Layer page first.")
        created, cost = suggest_glossary_terms.run(tid, connection_id, skip_confirm=True)
        msg = f"{created} glossary term(s) suggested (${cost:.6f}) -- review them below." if created else "No new glossary term suggestions."
    except Exception as exc:
        msg = _public_failure("Glossary term suggestion", exc)
    return redirect(url_for("semantics_page", message=msg))


@app.route("/semantics/glossary-term/<glossary_id>/confirm", methods=["POST"])
def confirm_glossary_term_route(glossary_id):
    tid = get_active_tenant()["tenant_id"]
    row = database.fetch_one("SELECT tenant_id, term FROM business_glossary WHERE glossary_id = :id", {"id": glossary_id})
    if row is None or row["tenant_id"] != tid:
        abort(404)
    semantic.confirm_glossary_term(glossary_id, actor=session.get("user_email", "ui"))
    return redirect(url_for("semantics_page", message=f"Confirmed glossary term '{row['term']}'."))


@app.route("/semantics/glossary-term/<glossary_id>/reject", methods=["POST"])
def reject_glossary_term_route(glossary_id):
    tid = get_active_tenant()["tenant_id"]
    row = database.fetch_one("SELECT tenant_id, term FROM business_glossary WHERE glossary_id = :id", {"id": glossary_id})
    if row is None or row["tenant_id"] != tid:
        abort(404)
    semantic.reject_glossary_term(glossary_id, actor=session.get("user_email", "ui"))
    return redirect(url_for("semantics_page", message=f"Rejected glossary term '{row['term']}'."))


@app.route("/semantics/rule/suggest", methods=["POST"])
def suggest_business_rules_route():
    """Same pattern -- real LLM spend, UI submit IS the confirmation.
    Needs at least one CONFIRMED glossary term to have anything to
    propose against (own documented prerequisite)."""
    tid = get_active_tenant()["tenant_id"]
    connection_id = request.form.get("connection_id", "").strip()
    connection = metadata.get_connection(connection_id)
    if connection is None or connection.get("tenant_id") != tid:
        abort(404)
    try:
        if not governance.llm_call_allowed(tid, requires_samples=False):
            raise RuntimeError("llm_mode is DISABLED for this tenant -- enable it on the AI Layer page first.")
        created, cost = suggest_business_rules.run(tid, connection_id, skip_confirm=True)
        msg = f"{created} rule(s) suggested (${cost:.6f}) -- review them below." if created else "No new rule suggestions (confirm a glossary term first if you haven't yet)."
    except Exception as exc:
        msg = _public_failure("Business rule suggestion", exc)
    return redirect(url_for("semantics_page", message=msg))


@app.route("/semantics/rule/<rule_id>/confirm", methods=["POST"])
def confirm_business_rule_route(rule_id):
    tid = get_active_tenant()["tenant_id"]
    row = database.fetch_one("SELECT tenant_id, rule_name FROM business_rule_metadata WHERE rule_id = :id", {"id": rule_id})
    if row is None or row["tenant_id"] != tid:
        abort(404)
    business_rules.confirm_business_rule(rule_id, actor=session.get("user_email", "ui"))
    return redirect(url_for("semantics_page", message=f"Confirmed rule '{row['rule_name']}'."))


@app.route("/semantics/rule/<rule_id>/reject", methods=["POST"])
def reject_business_rule_route(rule_id):
    tid = get_active_tenant()["tenant_id"]
    row = database.fetch_one("SELECT tenant_id, rule_name FROM business_rule_metadata WHERE rule_id = :id", {"id": rule_id})
    if row is None or row["tenant_id"] != tid:
        abort(404)
    business_rules.reject_business_rule(rule_id, actor=session.get("user_email", "ui"))
    return redirect(url_for("semantics_page", message=f"Rejected rule '{row['rule_name']}'."))


@app.route("/semantics/glossary-term", methods=["POST"])
def create_glossary_term_route():
    tid = get_active_tenant()["tenant_id"]
    term = request.form.get("term", "").strip()
    definition = request.form.get("definition", "").strip()
    if not term or not definition:
        return redirect(url_for("semantics_page", message="Term and definition are both required."))
    semantic.add_glossary_term(tid, term, definition, business_domain=request.form.get("business_domain") or None)
    return redirect(url_for("semantics_page", message=f"Added glossary term '{term}'."))


@app.route("/semantics/rule", methods=["POST"])
def create_business_rule_route():
    tid = get_active_tenant()["tenant_id"]
    glossary_id = request.form.get("glossary_id")
    table_id = request.form.get("table_id")
    _require_tenant_table(table_id, tid)
    rule_name = request.form.get("rule_name", "").strip()
    description = request.form.get("description", "").strip() or None
    conditions_raw = request.form.get("conditions", "").strip()

    try:
        conditions = json.loads(conditions_raw)
    except json.JSONDecodeError as exc:
        return redirect(url_for("semantics_page", message=f"Conditions must be valid JSON: {exc}"))

    try:
        business_rules.create_business_rule(
            tid, glossary_id, table_id, rule_name, conditions,
            description=description, actor=get_active_actor(),
        )
        msg = f"Rule '{rule_name}' created."
    except business_rules.InvalidRuleConditionError as exc:
        msg = f"Could not create rule: {exc}"
    return redirect(url_for("semantics_page", message=msg))


@app.route("/semantics/rule/<rule_id>/run", methods=["POST"])
def run_business_rule_route(rule_id):
    tid = get_active_tenant()["tenant_id"]
    rule = business_rules.get_business_rule(rule_id)
    if rule is None or rule["tenant_id"] != tid:
        abort(404)
    result = business_rules.evaluate_business_rule(rule_id)
    if result["status"] == "success":
        msg = f"Rule evaluated: {result['matched_row_count']}/{result['total_row_count']} rows matched ({result['match_pct']}%)."
    else:
        msg = f"Rule evaluation failed: {result['error_message']}"
    return redirect(url_for("semantics_page", message=msg))


@app.route("/semantics/rule/<rule_id>/deactivate", methods=["POST"])
def deactivate_business_rule_route(rule_id):
    tid = get_active_tenant()["tenant_id"]
    rule = business_rules.get_business_rule(rule_id)
    if rule is None or rule["tenant_id"] != tid:
        abort(404)
    business_rules.deactivate_business_rule(rule_id, actor=get_active_actor())
    return redirect(url_for("semantics_page", message="Rule deactivated."))


@app.route("/governance")
def governance_page():
    tid = get_active_tenant()["tenant_id"]
    classified_columns = database.fetch_all(
        """
        SELECT t.table_name, s.column_name, s.classification, s.sensitivity_category
        FROM semantic_column_metadata s
        JOIN table_metadata t ON t.table_id = s.table_id
        WHERE s.tenant_id = :tid AND s.classification IN ('Confidential', 'Restricted')
        ORDER BY s.classification DESC, t.table_name
        """,
        {"tid": tid},
    )
    stats = {
        "restricted": sum(1 for c in classified_columns if c["classification"] == "Restricted"),
        "confidential": sum(1 for c in classified_columns if c["classification"] == "Confidential"),
        "sensitive_tables": len({c["table_name"] for c in classified_columns}),
        "policies": 0,
    }
    policies = []   # access policies (masking) are full-version
    pass  # (full-version code removed in the open edition)
    tables = metadata.list_tables(tid)
    table_names_by_id = {t["table_id"]: t["table_name"] for t in tables}
    return render_template(
        "governance.html", active="governance", page_title="Governance",
        stats=stats, classified_columns=classified_columns, policies=policies,
        tables=tables, table_names_by_id=table_names_by_id, message=request.args.get("message"),
    )


pass  # (full-version code removed in the open edition)


@app.route("/search")
def search():
    tid = get_active_tenant()["tenant_id"]
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return {"results": []}, 200

    like = f"%{q}%"
    results = []

    for t in database.fetch_all(
        "SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :tid AND table_name ILIKE :q LIMIT 5",
        {"tid": tid, "q": like},
    ):
        results.append({"label": t["table_name"], "type": "Table", "url": f"/catalog/{t['table_id']}"})

    for c in database.fetch_all(
        """
        SELECT DISTINCT c.column_name, c.table_id, t.table_name
        FROM column_metadata c JOIN table_metadata t ON t.table_id = c.table_id
        WHERE t.tenant_id = :tid AND c.column_name ILIKE :q LIMIT 5
        """,
        {"tid": tid, "q": like},
    ):
        results.append({"label": f"{c['table_name']}.{c['column_name']}", "type": "Column", "url": f"/catalog/{c['table_id']}?tab=columns"})

    for c in database.fetch_all(
        "SELECT connection_id, connection_name FROM connection_metadata WHERE tenant_id = :tid AND connection_name ILIKE :q LIMIT 5",
        {"tid": tid, "q": like},
    ):
        results.append({"label": c["connection_name"], "type": "Connection", "url": "/connections"})

    for g in database.fetch_all(
        "SELECT term FROM business_glossary WHERE tenant_id = :tid AND term ILIKE :q LIMIT 5",
        {"tid": tid, "q": like},
    ):
        results.append({"label": g["term"], "type": "Term", "url": "/semantics"})

    return results, 200


_DOC_MOCK_TEMPLATES = {
    "Ask AI": "ask_ai_mock.html",
    "SQL Agent": "sql_agent_mock.html",
    "Knowledge": "knowledge_mock.html",
}


# ---------------------------------------------------------------------------
# Implementation runner -- the UI equivalent of
# scripts/run_implementation.ps1: same step sequence, run from a browser
# button instead of a PowerShell console, with the same steps streamed
# live instead of scrolled past in a terminal, and a bounded auto-retry
# on a failed SCRIPT step instead of a human needing to re-invoke -Retry
# by hand. State lives in the database (implementation_runner.py), which
# also means a database reset and a run's state can never independently
# drift apart the way found the .ps1 JSON file and the database could.
# ---------------------------------------------------------------------------
@app.route("/implementation")
def implementation_page():
    tid = get_active_tenant()["tenant_id"]
    import glossary_clarification
    return render_template(
        "implementation.html", active="implementation", page_title="Run Implementation",
        tenant=get_active_tenant(), steps=implementation_runner.get_all_state(tid),
        locked=implementation_runner.is_locked(tid),
        clarifications=glossary_clarification.list_questions(tid, "open"),
    )


@app.route("/implementation/start", methods=["POST"])
@auth.admin_required   # administrators only
def implementation_start_route():
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    actor = get_active_actor() or "ui"
    mode = request.form.get("mode", "llm")
    stop_after = request.form.get("stop_after") or None  # run stage by stage
    if stop_after and stop_after not in [s.step_id for s in implementation_runner.STEPS]:
        return jsonify({"ok": False, "reason": f"Unknown step '{stop_after}'."}), 400
    if implementation_runner.is_locked(tid):
        return jsonify({"ok": False, "reason": "A run is already in progress for this tenant "
                        "(from this page or from run_implementation.ps1)."}), 409
    reason = (request.form.get("reason") or "").strip()[:300] or None
    implementation_runner.start_pipeline_background(tid, actor, mode, _BACKEND_PATH, stop_after=stop_after,
                                                    reason=reason)
    return jsonify({"ok": True})


@app.route("/implementation/state")
def implementation_state_route():
    tid = get_active_tenant()["tenant_id"]
    steps = implementation_runner.get_all_state(tid)
    for st in (steps.values() if isinstance(steps, dict) else steps):
        if isinstance(st, dict) and st.get("last_error"):
            st["last_error"] = public_filter(consultant_label(st["last_error"]))  # display only
    return jsonify({"steps": steps, "locked": implementation_runner.is_locked(tid)})


@app.route("/implementation/stream")
def implementation_stream_route():
    """Server-Sent Events: the browser's EventSource connects here and gets
    every new log line as it's written, plus automatic reconnect (native
    EventSource behavior) if the connection drops -- picking up via
    ?after=<last log_id seen> so nothing is missed or duplicated across a
    reconnect. Polls the database rather than holding an in-process queue,
    so a second browser tab, or the SAME tab after a refresh, sees the
    identical history -- not just whatever one particular Python process
    happened to buffer in memory."""
    tid = get_active_tenant()["tenant_id"]
    after = request.args.get("after", 0, type=int)

    def _events():
        cursor = after
        idle = 0
        while True:
            rows = implementation_runner.tail_log(tid, after_id=cursor)
            for r in rows:
                cursor = r["log_id"]
                payload = json.dumps({"id": r["log_id"], "step_id": r["step_id"], "level": r["level"],
                                      "line": public_filter(consultant_label(r["line"])), "ts": str(r["created_at"])})
                yield f"id: {r['log_id']}\ndata: {payload}\n\n"
                idle = 0
            if not rows:
                idle += 1
                yield ": keepalive\n\n"  # comment line -- keeps intermediary proxies from closing an idle connection
                if idle > 1200:  # ~20 minutes of nothing new -- let the client's own reconnect logic take over fresh
                    return
            time.sleep(1)

    resp = Response(_events(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"  # nginx: don't buffer an SSE response
    return resp


@app.route("/implementation/retry-step", methods=["POST"])
@auth.admin_required   # administrators only
def implementation_retry_step_route():
    """The UI's equivalent of hand-editing implementation_state.<tenant>.json
    to un-stick ONE step (manual unblock), and of a
    fresh -Retry invocation for that step specifically -- resets just that
    step's row, then resumes the pipeline from wherever it now finds the
    first non-success step (which may or may not be this one, if an
    earlier step also regressed)."""
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    actor = get_active_actor() or "ui"
    step_id = request.form.get("step_id", "")
    mode = request.form.get("mode", "llm")
    # the lock is checked BEFORE the reset. It used to be
    # checked after, so pressing Retry during a run answered 409 but had
    # already deleted that step's record -- reproduced through this route.
    # It matters more now that run_implementation.ps1 shares this state: the
    # step being deleted can be the one a PowerShell run is executing.
    if implementation_runner.is_locked(tid):
        return jsonify({"ok": False, "reason": "A run is already in progress for this tenant "
                        "(from this page or from run_implementation.ps1)."}), 409
    try:
        implementation_runner.reset_step(tid, step_id)
    except ValueError:
        return jsonify({"ok": False, "reason": f"unknown step_id: {step_id!r}"}), 400
    implementation_runner.start_pipeline_background(tid, actor, mode, _BACKEND_PATH)
    return jsonify({"ok": True})


@app.route("/implementation/rerun-relationship-steps", methods=["POST"])
@auth.admin_required
def implementation_rerun_relationship_steps_route():
    """re-run the steps that use the relationships (join measurement, facts, the AI layer, search,
    the final check) -- no review, no consultant -- from the page instead of a command. Same guards as Retry."""
    _require_csrf()
    tid = get_active_tenant()["tenant_id"]
    if implementation_runner.is_locked(tid):
        return jsonify({"ok": False, "reason": "A run is already in progress for this workspace."}), 409
    steps = implementation_runner.reset_relationship_steps(tid)
    implementation_runner.start_pipeline_background(tid, get_active_actor() or "ui", request.form.get("mode", "llm"),
                                                    _BACKEND_PATH, reason="re-run with the current relationships")
    return jsonify({"ok": True, "steps": steps})


@app.route("/implementation/download-review")
def implementation_download_review_route():
    """The other half of the human-review pause: the workbook this
    tenant's implementation_run_state row already points to (workbook_path,
    written by run_review_step when it generated the file) -- served as a
    real download, not regenerated, so what the person edits is exactly
    what the run actually produced, tenant-scoped rows and all."""
    tid = get_active_tenant()["tenant_id"]
    step_id = request.args.get("step_id", "")
    state = implementation_runner.get_step_state(tid, step_id)
    path = state.get("workbook_path")
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=os.path.basename(path))


@app.route("/implementation/upload-review", methods=["POST"])
@auth.admin_required   # administrators only
def implementation_upload_review_route():
    """Completes an awaiting_human review step from the UI: the person
    downloads the workbook (served straight from workbook_path, reusing
    the review_template_page's own send_file pattern), edits it locally,
    and uploads it back here -- review_template.py's own tenant-isolation
    check still applies via apply_review_template's
    expected_tenant_id, exactly as /review-template/apply already does."""
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    step_id = request.form.get("step_id", "")
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"ok": False, "reason": "Choose the edited .xlsx file to upload."}), 400
    tmp_dir = tempfile.mkdtemp(prefix="byod_impl_review_")
    saved_path = os.path.join(tmp_dir, secure_filename(file.filename))
    file.save(saved_path)
    if step_id == "vocabulary_signoff":  # returning the sign-off workbook IS the sign-off
        import signoff
        g = signoff.gate_cycle(tid, get_active_actor() or "ui", saved_path)
        r = g.get("applied") or {}
        return jsonify({"ok": True, "reason": (f"Applied: {r.get('confirmed', 0)} confirmed, {r.get('rejected', 0)} rejected, "
                                               f"{len(r.get('failed') or [])} refused. Published: "
                                               f"{', '.join(g.get('published') or []) or 'none yet'}. "
                                               + ("Signed off -- run again to continue." if g["ready"] else
                                                  "Still waiting: " + " ".join(g["lines"])))})
    implementation_runner.mark_reviewed(tid, step_id, saved_path)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# implementation journey -- how this workspace was set up,
# read from the run log, the step records, the clarification Q&A and what
# the pipeline actually produced.
# ---------------------------------------------------------------------------
_JOURNEY_KEY = ("RUN: ", "complete", "started", "Applied", "CLARIFICATION", "applied", "linked ", "none of the offered",
                "skipped", "Waiting for", "FAILED", "Imported", "reset", "Starting implementation run", "No glossary clarification")


@app.route("/implementation/journey")
def implementation_journey_page():
    import glossary_clarification
    tid = get_active_tenant()["tenant_id"]
    runs = database.fetch_all(
        """
        SELECT run_id, MIN(created_at) AS started_at, MAX(created_at) AS last_at, COUNT(*) AS lines,
               BOOL_OR(line LIKE 'Starting implementation run from run_implementation.ps1%') AS from_ps1,
               COUNT(*) FILTER (WHERE level = 'ERROR') AS errors,
               COUNT(DISTINCT step_id) AS steps_touched
        FROM implementation_run_log WHERE tenant_id = :t
        GROUP BY run_id ORDER BY MIN(created_at) DESC LIMIT 50
        """, {"t": tid})
    run_id = request.args.get("run") or (runs[0]["run_id"] if runs else None)
    step_order = [s.step_id for s in implementation_runner.STEPS]
    state = {s["step_id"]: s for s in implementation_runner.get_all_state(tid)}
    timeline = []
    if run_id:
        lines = database.fetch_all(
            "SELECT log_id, step_id, level, line, created_at FROM implementation_run_log "
            "WHERE tenant_id = :t AND run_id = :r ORDER BY log_id", {"t": tid, "r": run_id})
        by_step = {}
        for l in lines:
            by_step.setdefault(l["step_id"] or "(run)", []).append(l)
        for sid in ["(run)"] + step_order + sorted(k for k in by_step if k not in step_order and k != "(run)"):
            ls = by_step.get(sid)
            if not ls:
                continue
            key = [l for l in ls if l["level"] in ("ACTION", "WARN", "ERROR") or any(k in l["line"] for k in _JOURNEY_KEY)]
            timeline.append({"step_id": sid, "first": ls[0]["created_at"], "last": ls[-1]["created_at"],
                             "count": len(ls), "key": key[:60], "all": ls[:2000],
                             "status": (state.get(sid) or {}).get("status")})
    produced = {
        "links": database.fetch_all(
            "SELECT m.source, m.status, COUNT(*) AS n FROM glossary_term_mapping m WHERE m.tenant_id = :t "
            "GROUP BY 1, 2 ORDER BY 1, 2", {"t": tid}),
        "terms": database.fetch_all(
            "SELECT term_source, is_reviewed, active_flag, COUNT(*) AS n FROM business_glossary WHERE tenant_id = :t "
            "GROUP BY 1, 2, 3 ORDER BY 1", {"t": tid}),
        "metrics": database.fetch_all(
            "SELECT metric_source, is_reviewed, active_flag, (COALESCE(sql_expression, '') <> '') AS has_expression, "
            "COUNT(*) AS n FROM metric_metadata WHERE tenant_id = :t GROUP BY 1, 2, 3, 4 ORDER BY 1", {"t": tid}),
        "facts": database.fetch_all(
            "SELECT fact_type, COUNT(*) FILTER (WHERE active_flag) AS active, COUNT(*) AS total "
            "FROM intelligence_fact WHERE tenant_id = :t GROUP BY 1 ORDER BY 1", {"t": tid}),
        "descriptions": database.fetch_all(
            "SELECT COALESCE(sc.ai_description_source, 'none') AS source, COUNT(*) AS n FROM semantic_column_metadata sc "
            "JOIN table_metadata t ON t.table_id = sc.table_id WHERE t.tenant_id = :t GROUP BY 1 ORDER BY 1", {"t": tid}),
        "reviewers": database.fetch_all(
            "SELECT action, actor, COUNT(*) AS n, MAX(created_at) AS last_at FROM governance_audit_log "
            "WHERE tenant_id = :t AND (action LIKE 'glossary_%' OR action LIKE 'metric_%' OR action LIKE '%approv%') "
            "GROUP BY 1, 2 ORDER BY MAX(created_at) DESC LIMIT 40", {"t": tid}),
    }
    return render_template(
        "implementation_journey.html", active="implementation_journey", page_title="Implementation Journey",
        tenant=get_active_tenant(), runs=runs, run_id=run_id, timeline=timeline, produced=produced,
        clarifications=glossary_clarification.list_questions(tid, None), step_order=step_order, state=state,
        journal=_engagement_journal(tid), graph=_journey_graph(tid))


# ---------------------------------------------------------------------------
# the Implementation Journey as a GRAPH -- one row per run (oldest at the top, "Run 1 -> its steps,
# then down to Run 2 ..."), each step a node (status, time, numbers, what the journal says); between two runs, what
# PEOPLE did (answers, sign-offs, edits); a click on a node loads every line of that step in that run. Nothing that
# the old page showed is dropped -- the full journal, what was produced and the clarifications stay below.
# ---------------------------------------------------------------------------
def _stopped_on_request(lines):
    return any(l["line"].startswith("Stopped after '") and "as requested" in l["line"] for l in lines)


def _node_status(lines):
    text = " ".join(l["line"] for l in lines)
    if any(l["level"] == "ERROR" for l in lines) or "FAILED" in text:
        return "failed"
    # a stop the person ASKED for (-StopAfter) is done, not waiting -- only a real pause for people is "paused"
    waiting = [l for l in lines if l["level"] == "ACTION" and not (l["line"].startswith("Stopped after '") and "as requested" in l["line"])]
    if waiting or "NEEDED" in text or "Pausing run" in text:
        return "paused"
    if any(k in text for k in ("already completed", "already success", "skipping", "Skipping")) and len(lines) <= 3:
        return "skipped"
    if any(l["level"] == "WARN" for l in lines):
        return "warn"
    return "done"


def lines_of_run(steps):
    for ls in steps.values():
        yield from ls


def _derived_why(nodes, all_lines):
    """for runs logged before the reason line existed -- read it from what the run did."""
    if not nodes:
        return "no step ran"
    first = nodes[0]
    bits = ["starting from the beginning" if first["step_id"] == "round1_governance_policy"
            else f"continuing at '{first['label']}'"]
    stop = next((l["line"] for l in all_lines if l["line"].startswith("Stopped after '") and "as requested" in l["line"]), None)
    if stop:
        bits.append("asked to stop after '" + stop.split("'")[1].replace("_", " ") + "'")
    return "; ".join(bits) + " (read from its log -- this run is older than the reason line)"


QUESTION_STEPS = {"consultant_understand": "consultant", "consultant_questions": "consultant",
                  "draft_vocabulary": "vocabulary", "vocabulary_signoff": "vocabulary"}


def _questions_for(tid, origin, start, end):
    """the business questions ASKED in a run's window, and those ANSWERED in it -- with the options, the best
    guess, the answer, who and when."""
    rows = database.fetch_all(
        "SELECT q.question_id, q.topic, q.subject, q.question, q.options, q.best_guess, q.status, q.answer, q.answer_text, "
        "q.answered_by, q.created_at, q.answered_at, q.impact, c.connection_name FROM consultant_question q "
        "JOIN connection_metadata c USING (connection_id) WHERE q.tenant_id = :t AND q.origin = :o "
        "AND ((q.created_at BETWEEN :s AND :e) OR (q.answered_at BETWEEN :s AND :e)) ORDER BY q.created_at",
        {"t": tid, "o": origin, "s": start - timedelta(seconds=5), "e": end + timedelta(seconds=5)})
    return [dict(r) for r in rows]


def _journey_graph(tid, limit_runs=40):
    import engagement
    stage_of = engagement.STAGE_OF
    step_order = [s.step_id for s in implementation_runner.STEPS]
    runs = database.fetch_all(
        "SELECT run_id, MIN(created_at) AS started_at, MAX(created_at) AS last_at, COUNT(*) AS lines "
        "FROM implementation_run_log WHERE tenant_id = :t GROUP BY run_id ORDER BY MIN(created_at) DESC LIMIT :n",
        {"t": tid, "n": limit_runs})
    runs = list(reversed(runs))  # oldest at the top
    journal = _engagement_journal(tid)
    lines = database.fetch_all(
        "SELECT run_id, step_id, level, line, created_at FROM implementation_run_log WHERE tenant_id = :t "
        "AND run_id = ANY(:r) ORDER BY log_id", {"t": tid, "r": [r["run_id"] for r in runs] or [""]})
    by_run = {}
    for l in lines:
        by_run.setdefault(l["run_id"], {}).setdefault(l["step_id"] or "(run)", []).append(l)
    used = set()
    out = []
    for n, r in enumerate(runs, 1):
        steps = by_run.get(r["run_id"], {})
        start, end = r["started_at"], r["last_at"]
        # the order things actually happened in (a run of an older pipeline had steps that no longer exist)
        order = sorted((k for k in steps if k != "(run)"), key=lambda k: steps[k][0]["created_at"])
        nodes = []
        for sid in order:
            ls = steps[sid]
            js = [e for e in journal if e.get("step_id") == sid and e.get("happened_at")
                  and (start - timedelta(seconds=5)) <= e["happened_at"] <= (end + timedelta(seconds=5))]
            used.update(id(e) for e in js)
            numbers = next((e["summary"] for e in reversed(js) if e.get("kind") in ("outcome", "problem")), None)
            qn = None
            if sid in QUESTION_STEPS:
                qs = _questions_for(tid, QUESTION_STEPS[sid], ls[0]["created_at"], ls[-1]["created_at"])
                asked = sum(1 for q in qs if ls[0]["created_at"] - timedelta(seconds=5) <= q["created_at"] <= ls[-1]["created_at"] + timedelta(seconds=5))
                qn = {"asked": asked, "answered": sum(1 for q in qs if q["status"] in ("answered", "assumed"))}
            nodes.append({"questions": qn, "step_id": sid, "label": sid.replace("_", " "), "stage": stage_of.get(sid, ""),
                          "status": _node_status(ls), "first": ls[0]["created_at"], "last": ls[-1]["created_at"],
                          "seconds": int((ls[-1]["created_at"] - ls[0]["created_at"]).total_seconds()),
                          "lines": len(ls), "warn": sum(1 for l in ls if l["level"] == "WARN"),
                          "errors": sum(1 for l in ls if l["level"] == "ERROR"), "summary": numbers, "journal": js})
        run_lines = steps.get("(run)", [])
        stopped = bool(nodes) and _stopped_on_request(steps.get(nodes[-1]["step_id"], []))
        outcome = ("failed at " + nodes[-1]["label"] if nodes and nodes[-1]["status"] == "failed" else
                   "stopped after " + nodes[-1]["label"] + " (as asked)" if stopped else
                   "paused at " + nodes[-1]["label"] if nodes and nodes[-1]["status"] == "paused" else
                   "completed" if nodes and nodes[-1]["step_id"] == step_order[-1] and nodes[-1]["status"] == "done" else
                   ("stopped after " + nodes[-1]["label"]) if nodes else "no steps ran")
        started_by = next((l["line"] for l in run_lines if "Starting implementation run" in l["line"]), "")
        why = next((l["line"][len(implementation_runner.WHY_PREFIX):] for l in lines_of_run(steps)
                    if l["line"].startswith(implementation_runner.WHY_PREFIX)), None)
        if not why:  # a run from before: say what its own lines show
            why = _derived_why(nodes, list(lines_of_run(steps)))
        out.append({"n": n, "run_id": r["run_id"], "started_at": start, "last_at": end,
                    "seconds": int((end - start).total_seconds()), "lines": r["lines"], "nodes": nodes,
                    "outcome": outcome, "started_by": started_by, "why": why, "run_lines": run_lines, "between": []})
    # what PEOPLE (and anything outside a run) did -- placed after the run it followed
    for e in journal:
        if id(e) in used or not e.get("happened_at"):
            continue
        slot = None
        for run in out:
            if run["started_at"] - timedelta(seconds=5) <= e["happened_at"]:
                slot = run
        if slot is None and out:
            out[0].setdefault("before", []).append(e)
        elif slot is not None:
            slot["between"].append(e)
    return out


@app.route("/implementation/journey/node")
def implementation_journey_node():
    """every line of one step in one run (public text only), plus its journal entries."""
    tid = get_active_tenant()["tenant_id"]
    run_id, step_id = request.args.get("run", ""), request.args.get("step", "")
    rows = database.fetch_all(
        "SELECT level, line, created_at FROM implementation_run_log WHERE tenant_id = :t AND run_id = :r "
        "AND COALESCE(step_id, '(run)') = :s ORDER BY log_id LIMIT 5000", {"t": tid, "r": run_id, "s": step_id})
    questions = []
    if step_id in QUESTION_STEPS and rows:
        # asked in this run, plus -- for the step that waits for them -- every answer given since, until the next run
        # asked anywhere in THIS run (the consultant asks while understanding), plus those answered while this step
        # ran or before the next run began (a workbook is applied when the waiting step runs again)
        span = database.fetch_one("SELECT MIN(created_at) AS s, MAX(created_at) AS e FROM implementation_run_log "
                                  "WHERE tenant_id = :t AND run_id = :r", {"t": tid, "r": run_id})
        nxt = database.fetch_one("SELECT MIN(created_at) AS n FROM implementation_run_log WHERE tenant_id = :t AND "
                                 "created_at > :e AND run_id <> :r", {"t": tid, "e": span["e"], "r": run_id})
        end = (nxt or {}).get("n") or datetime.now(timezone.utc)
        origin = QUESTION_STEPS[step_id]
        asked = {q["question_id"]: q for q in _questions_for(tid, origin, span["s"], span["e"])
                 if span["s"] - timedelta(seconds=5) <= q["created_at"] <= span["e"] + timedelta(seconds=5)}
        answered = {q["question_id"]: q for q in _questions_for(tid, origin, rows[0]["created_at"], end)
                    if q["answered_at"] and rows[0]["created_at"] - timedelta(seconds=5) <= q["answered_at"] <= end}
        for q in sorted({**asked, **answered}.values(), key=lambda x: x["created_at"]):
            opts = q["options"] if isinstance(q["options"], list) else json.loads(q["options"] or "[]")
            questions.append({"connection": q["connection_name"], "topic": q["topic"], "impact": q["impact"],
                              "question": public_filter(q["question"]), "options": opts, "best_guess": q["best_guess"],
                              "status": q["status"], "answer": consultant_label(q["answer_text"] or q["answer"] or ""),
                              "by": consultant_label(q["answered_by"] or ""),
                              "asked": q["created_at"].strftime("%Y-%m-%d %H:%M") if q["created_at"] else "",
                              "answered": q["answered_at"].strftime("%Y-%m-%d %H:%M") if q["answered_at"] else ""})
    return jsonify({"questions": questions,
                    "lines": [{"level": r["level"], "ts": r["created_at"].strftime("%H:%M:%S"),
                               "line": public_filter(consultant_label(r["line"]))} for r in rows]})


def _engagement_journal(tid):
    """the engagement journal, oldest first, for the Journey page."""
    import engagement
    try:
        engagement.backfill(tid)  # idempotent: anything done before the journal existed appears too
        return list(reversed(engagement.entries(tid, limit=300)))
    except Exception:  # noqa: BLE001 -- the page still shows the run logs
        return []


# ---------------------------------------------------------------------------
# pre-built glossary packs -- what exists, and what this
# workspace uses from each.
# ---------------------------------------------------------------------------
pass  # (full-version code removed in the open edition)


# ---------------------------------------------------------------------------
# LLM Consultant, Phase 1 -- read-only business understanding
# ---------------------------------------------------------------------------
@app.route("/consultant")
def consultant_page():
    import consultant
    tid = get_active_tenant()["tenant_id"]
    items = []
    for c in governance.list_active_source_connections(tid):
        row = consultant.latest(tid, c["connection_id"])
        if row:
            row = dict(row)
            for k in ("dossier", "business_model", "validation"):
                if isinstance(row.get(k), str):
                    row[k] = json.loads(row[k])
            d = row["dossier"]
            row["n_tables"] = len(d["tables"])
            row["n_columns"] = sum(len(t["columns"]) for t in d["tables"])
        # the consultant's questions for the business, and what has been answered
        open_q = []
        for q in consultant.open_questions(tid, c["connection_id"]):
            q = dict(q)
            q["options"] = q["options"] if isinstance(q["options"], list) else json.loads(q["options"] or "[]")
            open_q.append(q)
        items.append({"connection": c, "run": row, "open_questions": open_q,
                      "answers": consultant.settled_answers(tid, c["connection_id"])})
    return render_template("consultant.html", active="consultant", page_title="Business Understanding",
                           tenant=get_active_tenant(), items=items, settings=consultant.settings(),
                           message=request.args.get("message"), error=request.args.get("error"))


@app.route("/consultant/questions/<question_id>", methods=["POST"])
def consultant_answer_route(question_id):
    """answer one of the consultant's questions (option letter, own words, or don't know)."""
    import consultant
    tid = get_active_tenant()["tenant_id"]
    # "Don't know" wins over anything else on the form (the best guess is pre-selected, and must NOT be
    # recorded as confirmed); then own words; then the chosen option.
    if request.form.get("dont_know"):
        answer = "dont_know"
    else:
        answer = (request.form.get("free_text") or "").strip() or request.form.get("choice") or ""
    try:
        r = consultant.answer_question(tid, question_id, answer, get_active_actor())
    except ValueError as exc:
        return redirect(url_for("consultant_page", error=str(exc)) + f"#q-{question_id}")
    left = consultant.open_count(tid)
    note = "Recorded" + (" as an assumption (not confirmed)." if r["status"] == "assumed" else ".")
    note += f" {left} question(s) still open." if left else " All questions answered -- start the run again to continue."
    return redirect(url_for("consultant_page", message=note))


# (Phase 2 Block 4): "Your business vocabulary" -- review the draft, confirm in bulk, edit, reject
# with a reason, publish. Every action goes through signoff.py (the same functions as the workbook and the CLI).
@app.route("/vocabulary")
def vocabulary_page():
    import signoff
    tid = get_active_tenant()["tenant_id"]
    by_conn = {}
    for r in signoff.items(tid):
        by_conn.setdefault(r["connection_id"], []).append(r)
    stats = {s["connection_id"]: s for s in signoff.status(tid)}
    return render_template("vocabulary.html", active="vocabulary", page_title="Your business vocabulary",
                           tenant=get_active_tenant(), by_conn=by_conn, stats=stats,
                           message=request.args.get("message"), error=request.args.get("error"))


@app.route("/vocabulary/<draft_id>", methods=["POST"])
def vocabulary_item_route(draft_id):
    import signoff
    tid = get_active_tenant()["tenant_id"]
    decision = request.form.get("decision")
    if decision == "reject" and not (request.form.get("reason") or "").strip():  # refuse before changing anything
        return redirect(url_for("vocabulary_page", error="a rejection needs a reason -- it is recorded so it is not "
                                                         "proposed again") + f"#v-{draft_id}")
    try:
        changed = signoff.edit(tid, draft_id, get_active_actor(), term=request.form.get("term"),
                               definition=request.form.get("definition"), synonyms=request.form.get("synonyms"))
        if decision:
            signoff.decide(tid, draft_id, decision, get_active_actor(), reason=request.form.get("reason"))
        note = ("Edited and " if changed else "") + ({"confirm": "confirmed.", "reject": "rejected."}.get(decision or "", "saved."))
    except ValueError as exc:
        return redirect(url_for("vocabulary_page", error=str(exc)) + f"#v-{draft_id}")
    return redirect(url_for("vocabulary_page", message=note[:1].upper() + note[1:]) + f"#v-{draft_id}")


@app.route("/vocabulary/connection/<connection_id>/<action>", methods=["POST"])
def vocabulary_connection_route(connection_id, action):
    import signoff
    tid = get_active_tenant()["tenant_id"]
    try:
        if action == "confirm-all":
            r = signoff.confirm_all(tid, connection_id, get_active_actor())
            note = f"{r['confirmed']} confirmed." + (f" {len(r['need_attention'])} still need your attention first."
                                                     if r["need_attention"] else "")
        elif action == "publish":
            r = signoff.publish(tid, connection_id, get_active_actor())
            note = (f"Published: {r['terms_created']} new term(s), {r['terms_linked_existing']} linked to existing terms, "
                    f"{r['metrics']} metric(s), {r['rules']} rule(s)." + (f" {len(r['skipped'])} not published -- see the "
                                                                         f"journal." if r["skipped"] else ""))
        else:
            abort(404)
    except ValueError as exc:
        return redirect(url_for("vocabulary_page", error=str(exc)))
    return redirect(url_for("vocabulary_page", message=note))


# the questions the workspace could not answer, for the admin -- grouped, with why and the
# closest facts; marked handled (e.g. after adding a synonym) or dismissed; a handled one declined again reopens.
@app.route("/unanswered")
def unanswered_page():
    import unanswered
    tid = get_active_tenant()["tenant_id"]
    show_all = request.args.get("all") == "1"
    return render_template("unanswered.html", active="unanswered", page_title="Unanswered questions",
                           items=unanswered.list_unanswered(tid, include_closed=show_all), show_all=show_all,
                           message=request.args.get("message"), error=request.args.get("error"))


@app.route("/unanswered/decide", methods=["POST"])
def unanswered_decide():
    import unanswered
    tid = get_active_tenant()["tenant_id"]
    status = request.form.get("status") or ""
    back = {"all": "1"} if request.form.get("all") == "1" else {}
    try:
        r = unanswered.decide(tid, request.form.get("question") or "", status, get_active_actor() or "",
                              request.form.get("note"))
    except ValueError as exc:
        return redirect(url_for("unanswered_page", error=str(exc), **back))
    word = {"handled": "marked handled", "dismissed": "dismissed", "open": "re-opened"}[r["status"]]
    return redirect(url_for("unanswered_page", message=f"\"{request.form.get('question')}\" {word}.", **back))


# the business edits its OWN glossary while the system runs -- synonyms and definitions of a
# published term, or a new term linked to a column. Answering reads terms at question time, so it works at once.
@app.route("/glossary-editor")
def glossary_editor_page():
    import glossary_edit
    tid = get_active_tenant()["tenant_id"]
    q = (request.args.get("q") or "").strip() or None
    conns = database.fetch_all("SELECT connection_id, connection_name FROM connection_metadata WHERE tenant_id = :t "
                               "AND active_flag = TRUE ORDER BY connection_name", {"t": tid})
    return render_template("glossary_editor.html", active="glossary_editor", page_title="Business glossary",
                           tenant=get_active_tenant(), terms=glossary_edit.list_terms(tid, q), q=q or "",
                           connections=conns, message=request.args.get("message"), error=request.args.get("error"))


@app.route("/glossary-editor/<glossary_id>", methods=["POST"])
def glossary_editor_edit(glossary_id):
    import glossary_edit
    tid = get_active_tenant()["tenant_id"]
    try:
        r = glossary_edit.edit_term(tid, glossary_id, get_active_actor(), definition=request.form.get("definition"),
                                    synonyms=request.form.get("synonyms"))
    except ValueError as exc:
        return redirect(url_for("glossary_editor_page", error=str(exc), q=request.args.get("q") or None))
    return redirect(url_for("glossary_editor_page", q=request.args.get("q") or None,
                            message=(f"Saved '{r['term']}'." if r["changed"] else f"No change to '{r['term']}'.")))


@app.route("/glossary-editor/add", methods=["POST"])
def glossary_editor_add():
    import glossary_edit
    tid = get_active_tenant()["tenant_id"]
    try:
        r = glossary_edit.add_term(tid, get_active_actor(), request.form.get("term"), request.form.get("definition"),
                                   request.form.get("synonyms"), request.form.get("connection_id") or "",
                                   request.form.get("table") or "", request.form.get("column") or None)
    except ValueError as exc:
        return redirect(url_for("glossary_editor_page", error=str(exc)))
    return redirect(url_for("glossary_editor_page", message=f"Added '{r['term']}', linked to {r['link']}.", q=r["term"]))


@app.route("/workspace")
def workspace_page():
    tid = get_active_tenant()["tenant_id"]
    tenant = database.fetch_one("SELECT * FROM tenant_metadata WHERE tenant_id = :tid", {"tid": tid})
    target_connections = governance.list_active_connections(tid, role="TARGET")  # was unfiltered -- a tenant-wide default pointing at an inactive connection would silently break every table that falls through to it
    return render_template(
        "workspace.html", active="workspace", page_title="Workspace",
        tenant=tenant, target_connections=target_connections, all_connections=governance.list_active_connections(tid),  # was unfiltered
        fact_max_ages=facts_layer.get_fact_max_ages(tid), fact_type_labels=facts_layer.FACT_TYPE_LABELS,
        max_age_limit=facts_layer.MAX_AGE_LIMIT_HOURS,
        # facts-first answer policy. No row yet ->
        # deployment default (facts_only, safe by
        # default -- no SQL against source data until a tenant opts in).
        # fact_router is the single source of truth for what "no row" means
        # at answer time; this dict is display-only, for the form's current
        # selection.
        answer_policy_config=database.fetch_one(
            "SELECT answer_policy, fact_bypass_similarity, fact_floor_similarity, direct_bypass_disabled, "
            "calibrated_at FROM fact_routing_config WHERE tenant_id = :tid", {"tid": tid}),
        message=request.args.get("message"),
    )


@app.route("/workspace/fact-freshness", methods=["POST"])
@auth.admin_required   # administrators only
def update_fact_freshness_route():
    """per-tenant answer-time staleness limits, one per
    fact type. Its own small form/route rather than more fields on the big
    /workspace form -- different concern, and a validation error here
    shouldn't block saving ingestion defaults (or vice versa). Per type:
    mode = default | hours | none; validated again in facts_layer."""
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    actor = get_active_actor()
    # Validate EVERY row before writing ANY -- the first draft wrote row by
    # row, so a bad value in a later row left earlier rows already saved
    # while the message said "not saved".
    plan = []
    for ft in facts_layer.DEFAULT_MAX_AGE_HOURS:
        mode = request.form.get(f"{ft}_mode", "default")
        if mode not in ("default", "none", "hours"):
            abort(400)
        hours = None
        if mode == "hours":
            raw = request.form.get(f"{ft}_hours", "").strip()
            if not raw.isdigit() or not 1 <= int(raw) <= facts_layer.MAX_AGE_LIMIT_HOURS:
                return redirect(url_for("workspace_page", message=(
                    f"Fact freshness not saved: {facts_layer.FACT_TYPE_LABELS[ft]} needs a whole number of hours "
                    f"between 1 and {facts_layer.MAX_AGE_LIMIT_HOURS}.")))
            hours = int(raw)
        plan.append((ft, mode, hours))
    for ft, mode, hours in plan:
        if mode == "default":
            facts_layer.reset_fact_max_age(tid, ft, actor)
        else:
            facts_layer.set_fact_max_age(tid, ft, hours, actor)  # hours=None -> no limit; re-validated inside
    return redirect(url_for("workspace_page", message="Fact freshness limits saved."))


@app.route("/workspace/answer-policy", methods=["POST"])
@auth.admin_required   # administrators only
def update_answer_policy_route():
    """facts-first answer policy, own small form/route
    same reasoning as /workspace/fact-freshness above (a different concern
    from the big /workspace form; a bad value here shouldn't block saving
    ingestion defaults or vice versa). Thresholds themselves are NOT edited
    here -- they come from calibrate_facts.py's measured numbers (or the
    fact_router.py defaults with no calibration yet); this form only sets
    the POLICY. Direct answer bypass can be turned off independently
    (calibration may find no safe bypass threshold at all -- F)."""
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    actor = get_active_actor()
    policy = request.form.get("answer_policy", "").strip()
    if policy not in ("facts_first", "facts_only", "sql_first"):
        abort(400)
    disable_direct = request.form.get("direct_bypass_disabled") == "on"
    database.execute(
        """
        INSERT INTO fact_routing_config (tenant_id, answer_policy, direct_bypass_disabled, updated_by)
        VALUES (:tid, :policy, :disabled, :actor)
        ON CONFLICT (tenant_id) DO UPDATE SET
            answer_policy = EXCLUDED.answer_policy, direct_bypass_disabled = EXCLUDED.direct_bypass_disabled,
            updated_by = EXCLUDED.updated_by, updated_at = now()
        """,
        {"tid": tid, "policy": policy, "disabled": disable_direct, "actor": actor},
    )
    return redirect(url_for("workspace_page", message="Answer policy saved."))


@app.route("/workspaces/new", methods=["GET", "POST"])
@auth.admin_required
def workspace_new():
    """an administrator creates a workspace; the person is switched to it."""
    import workspaces
    message, form = None, {"name": "", "time_zone": ""}
    if request.method == "POST":
        _require_csrf()
        form = {"name": request.form.get("name", ""), "time_zone": request.form.get("time_zone", "")}
        try:
            tid = workspaces.create_workspace(form["name"], _admin_actor(), time_zone=form["time_zone"] or None)
        except ValueError as exc:
            message = str(exc)
        else:
            session["tenant_id"] = tid
            return redirect(url_for("workspace_page", message=f"Workspace '{form['name'].strip()}' created. Next: add a "
                                    f"connection (Connections). AI is off until you choose otherwise."))
    return render_template("workspace_new.html", active="workspace", page_title="New workspace", message=message,
                           form=form, first=not metadata.list_tenants())


@app.route("/workspace", methods=["POST"])
@auth.admin_required   # administrators only
def update_workspace_route():
    _require_csrf()   # the form token (the page sends it; a form from another site does not)
    tid = get_active_tenant()["tenant_id"]
    target_connection_id = request.form.get("default_target_connection_id", "").strip() or None
    default_storage_format = request.form.get("default_storage_format", "").strip() or None
    default_transformation_connection_id = request.form.get("default_transformation_connection_id", "").strip() or None
    # a setting this edition does not have is refused in plain words, and never cleared by a save
    if target_connection_id and not editions.enabled("landing_targets"):
        return redirect(url_for("workspace_page", message="Not saved: a default target connection is part of the full "
                                                          "version; this edition lands data to files on this machine."))
    if default_transformation_connection_id and not editions.enabled("transformations"):
        return redirect(url_for("workspace_page", message="Not saved: transformations are part of the full version."))
    retention_raw = request.form.get("default_retention_days", "").strip()
    if retention_raw == "":
        default_retention_days = None
    elif retention_raw.isdigit():
        default_retention_days = int(retention_raw)
    else:
        return redirect(url_for("workspace_page", message="Default retention days must be blank (keep forever) or a whole number (0 = purge immediately)."))

    # tenant tier of the low_cardinality_threshold
    # cascade -- table/column tiers are reachable via the Bulk Review
    # Template workbook, connection tier via the Connections page; this
    # is the last of the four tiers to get a UI. Blank clears the
    # override (defers to profiling.py's module-wide default of 20).
    threshold_raw = request.form.get("default_low_cardinality_threshold", "").strip()
    if threshold_raw == "":
        default_low_cardinality_threshold = None
    elif threshold_raw.isdigit():
        default_low_cardinality_threshold = int(threshold_raw)
    else:
        return redirect(url_for("workspace_page", message="Default low-cardinality threshold must be blank (use the deployment default) or a whole number."))

    # Defense in depth (pattern) for the SOURCE-side
    # field only -- default_target_connection_id still feeds ingestion's
    # cascade, which still checks connection_role at write time. The
    # dropdown only ever lists TARGET connections, but don't rely solely
    # on that -- verify server-side too.
    if target_connection_id:
        conn = metadata.get_connection(target_connection_id)
        if conn is None or conn.get("tenant_id") != tid:
            abort(404)
        if conn.get("connection_role") != "TARGET":
            return redirect(url_for("workspace_page", message=f"'{target_connection_id}' is not a TARGET connection."))

    # default_transformation_connection_id: NO
    # validation of any kind, confirmed explicitly -- "no rules for now."
    # This is the transformation-specific fallback, genuinely separate
    # from default_target_connection_id above (which is SOURCE-only as of
    # transformations never consult it).
    try:
        settings = dict(default_storage_format=default_storage_format, default_retention_days=default_retention_days,
                        default_low_cardinality_threshold=default_low_cardinality_threshold)
        if editions.enabled("landing_targets"):      # only the settings this edition has
            settings["default_target_connection_id"] = target_connection_id
        if editions.enabled("transformations"):
            settings["default_transformation_connection_id"] = default_transformation_connection_id
        metadata.update_tenant(tid, **settings)
    except ValueError as exc:  # 1..MAX_LOW_CARDINALITY_THRESHOLD range check
        return redirect(url_for("workspace_page", message=str(exc)))
    return redirect(url_for("workspace_page", message="Workspace settings updated."))


def show_placeholders() -> bool:
    """placeholder ("not built yet") pages in the menu. BYOD_SHOW_PLACEHOLDERS decides; unset, the
    main app shows them and the open edition hides them (a public release shows no unbuilt screens)."""
    chosen = (os.environ.get("BYOD_SHOW_PLACEHOLDERS") or "").strip().lower()
    if chosen in ("true", "1", "yes", "on"):
        return True
    if chosen in ("false", "0", "no", "off"):
        return False
    return not editions.IS_OPEN


@app.route("/mock/<feature_name>")
def mock_page(feature_name):
    if not show_placeholders():
        abort(404)
    if feature_name in _DOC_MOCK_TEMPLATES:
        return render_template(_DOC_MOCK_TEMPLATES[feature_name], active="", page_title=feature_name)
    description = _MOCK_DESCRIPTIONS.get(feature_name, "This feature isn't built yet.")
    return render_template("mock.html", active="", page_title=feature_name, feature_name=feature_name, description=description)


if __name__ == "__main__":
    # the debugger runs code typed into a browser -- OFF unless BYOD_UI_DEBUG=true (development
    # only, never where anyone but the developer can reach port 5000). Auto-reload stays on: code edits still apply.
    _debug = os.environ.get("BYOD_UI_DEBUG", "false").strip().lower() == "true"
    # the container serves with gunicorn (docker/start_web.sh); this development server runs only
    # with BYOD_UI_DEBUG=true, or by hand. Same port setting as the start script.
    app.run(host="0.0.0.0", port=int(os.environ.get("BYOD_WEB_PORT", "5000")), debug=_debug, use_reloader=True)
