"""
credential_security.py
=======================

Phase 1.5 /, tier 1: encrypt-at-rest for
connection_metadata.password. Not a new integration seam -- slots into
the ONE choke point that already existed for this, unused, before this
file: source.py's `_resolve_credential()`, which already checked for
`secret_reference` and had a comment noting "this is the single seam
where that integration will land." This module IS that landing.

Design:
  - Fernet (symmetric, authenticated encryption) via the `cryptography`
    package -- already an installed dependency (transitively, via
    another package), now made a direct one since we depend on it
    ourselves. Simple, well-reviewed, appropriate for "encrypt a short
    credential string," not reaching for anything heavier.
  - The encryption key lives ONLY in an env var (`BYOD_CREDENTIAL_KEY`),
    never in the database -- matches the tier-1 design
    Phase 1.5 exactly: the key itself becomes the new single point of
    failure, and it has to live outside byod_manager.
  - Encrypted values are stored with an explicit `enc::` prefix rather
    than relying on "try to decrypt, fall back to plaintext on failure."
    An explicit marker is unambiguous and auditable (a quick `SELECT`
    shows you exactly which rows are protected); a decrypt-and-catch
    approach could theoretically (if vanishingly rarely) succeed against
    plaintext that happens to look like valid Fernet ciphertext, and is
    harder to reason about at a glance.
  - Backward compatible by design: a `password` with no `enc::` prefix is
    treated as legacy plaintext and returned as-is (with a one-time
    warning per process, not spammed per call) -- so nothing breaks for
    existing connections before migrate_existing_credentials() is run.
    This is a deliberate transition path, not the end state; the goal is
    zero plaintext rows once migration has been run tenant-wide.

Explicitly NOT this module's job: `secret_reference` / a real external
secrets backend (Vault, AWS Secrets Manager, Azure Key Vault) is tier 2 of
the same Phase 1.5 plan, a separate, bigger piece of work requiring new
infrastructure. This module only removes plaintext-in-byod_manager for
the `password` field; `secret_reference` remains checked first (existing
behavior in source.py, untouched by this module) and still does nothing
until tier 2 is built.
"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger("byod.credential_security")

_ENC_PREFIX = "enc::"
_warned_plaintext_fallback = False  # module-level, so the warning logs once per process, not once per row per call


def _get_key() -> bytes:
    import config  # local import, matches this module's style of not
                    # requiring a live import chain just to call generate_key()
    key = config.load_config().BYOD_CREDENTIAL_KEY
    if not key:
        raise RuntimeError(
            "BYOD_CREDENTIAL_KEY is not set -- cannot encrypt or decrypt credentials. "
            "Generate one with `python credential_security.py generate-key` and set it "
            "as an environment variable (never commit it, never store it in the DB)."
        )
    return key.encode("utf-8")


def _previous_key() -> Optional[bytes]:
    import config
    key = config.load_config().BYOD_CREDENTIAL_KEY_PREVIOUS
    return key.encode("utf-8") if key else None


def _fernet():
    """encrypt with BYOD_CREDENTIAL_KEY; decrypt with it OR, during a rotation,
    BYOD_CREDENTIAL_KEY_PREVIOUS -- so there is no moment where stored credentials cannot be read."""
    current = Fernet(_get_key())
    prev = _previous_key()
    return MultiFernet([current, Fernet(prev)]) if prev else current


def generate_key() -> str:
    """Generate a new Fernet key, base64-encoded, ready to put in an env var."""
    return Fernet.generate_key().decode("utf-8")


def encrypt_credential(plaintext: str) -> str:
    """
    Encrypt a plaintext credential for storage in connection_metadata.password.
    Returns a string with the `enc::` prefix -- store this verbatim.
    """
    if not plaintext:
        return plaintext
    f = Fernet(_get_key())  # always the CURRENT key
    token = f.encrypt(plaintext.encode("utf-8"))
    return _ENC_PREFIX + base64.urlsafe_b64encode(token).decode("ascii")


def decrypt_credential(value: Optional[str]) -> Optional[str]:
    """
    The single place every connection-building code path should call to
    get a real, usable password -- transparently handles both encrypted
    (`enc::` prefix) and legacy plaintext (no prefix) values, so callers
    never need to know which kind a given row currently has.
    """
    global _warned_plaintext_fallback
    if not value:
        return value
    if not value.startswith(_ENC_PREFIX):
        if not _warned_plaintext_fallback:
            logger.warning(
                "At least one connection_metadata.password value is still plaintext "
                "(no 'enc::' prefix) -- run credential_security.migrate_existing_credentials() "
                "to encrypt it. This connection will keep working either way; this is a "
                "one-time-per-process warning, not per-row."
            )
            _warned_plaintext_fallback = True
        return value
    f = _fernet()  # the current key, or the previous one during a rotation
    raw_token = base64.urlsafe_b64decode(value[len(_ENC_PREFIX):].encode("ascii"))
    try:
        return f.decrypt(raw_token).decode("utf-8")
    except InvalidToken as exc:
        # Wrong key, or corrupted value -- fail loudly rather than silently
        # returning garbage that would then be used as a real DB password
        # (which would surface as a confusing auth failure two layers away
        # instead of a clear error here).
        raise RuntimeError(
            "Failed to decrypt a connection_metadata.password value -- BYOD_CREDENTIAL_KEY "
            "may be wrong, or the stored value is corrupted."
        ) from exc


def encrypt_secret_fields(fields: Dict[str, Any]) -> str:
    """the secret fields of a login method (key-pair key + passphrase, a service principal's
    client secret, a token) as ONE encrypted value for `connection_metadata.credential_secret`. Same key and
    format as passwords (`enc::` + Fernet). Never stored unencrypted: without BYOD_CREDENTIAL_KEY this raises."""
    return encrypt_credential(json.dumps(fields, sort_keys=True))


def decrypt_secret_fields(value: Optional[str]) -> Dict[str, Any]:
    """The inverse of encrypt_secret_fields. Unlike a legacy password, a plaintext value here is refused --
    `credential_secret` was never written unencrypted."""
    if not value:
        return {}
    if not value.startswith(_ENC_PREFIX):
        raise ValueError("connection_metadata.credential_secret is not encrypted -- refusing to use it")
    return json.loads(decrypt_credential(value))


def is_encrypted(value: Optional[str]) -> bool:
    return bool(value) and value.startswith(_ENC_PREFIX)


def _which_key(value: str) -> str:
    """'current' / 'previous' / 'unreadable' for one enc:: value."""
    raw = base64.urlsafe_b64decode(value[len(_ENC_PREFIX):].encode("ascii"))
    try:
        Fernet(_get_key()).decrypt(raw)
        return "current"
    except InvalidToken:
        pass
    prev = _previous_key()
    if prev:
        try:
            Fernet(prev).decrypt(raw)
            return "previous"
        except InvalidToken:
            pass
    return "unreadable"


def key_status() -> Dict[str, Any]:
    """READ-ONLY. For every stored credential (passwords and credential_secret, all workspaces): which key
    can read it -- the current one, the previous one, neither -- or whether it is still plaintext. Use it before
    removing BYOD_CREDENTIAL_KEY_PREVIOUS: that is safe only when nothing is on 'previous'."""
    import database
    out: Dict[str, Any] = {"current": 0, "previous": 0, "unreadable": [], "plaintext": []}
    for r in database.fetch_all("SELECT connection_id, password, credential_secret FROM connection_metadata "
                                "ORDER BY connection_id"):
        for col in ("password", "credential_secret"):
            v = r[col]
            if not v:
                continue
            if not v.startswith(_ENC_PREFIX):
                out["plaintext"].append(f"{r['connection_id']}.{col}")
                continue
            k = _which_key(v)
            if k == "unreadable":
                out["unreadable"].append(f"{r['connection_id']}.{col}")
            else:
                out[k] += 1
    return out


def rotate_key() -> Dict[str, Any]:
    """re-encrypt EVERY stored credential (passwords and credential_secret, all workspaces)
    under the current BYOD_CREDENTIAL_KEY, reading each with the current or the previous key. ONE transaction:
    if any value cannot be read, or does not read back under the new key, nothing is changed and the connection
    is named. Plaintext passwords are left for `migrate` (reported). Run it with BOTH keys set:
    BYOD_CREDENTIAL_KEY = the new key, BYOD_CREDENTIAL_KEY_PREVIOUS = the old one."""
    import database
    from sqlalchemy import text as _text
    current = Fernet(_get_key())
    reader = _fernet()
    rewritten, already, plaintext = 0, 0, []
    engine = database.get_engine()
    with engine.begin() as conn:  # all or nothing
        rows = conn.execute(_text("SELECT connection_id, password, credential_secret FROM connection_metadata "
                                  "ORDER BY connection_id FOR UPDATE")).mappings().all()
        for r in rows:
            for col in ("password", "credential_secret"):
                v = r[col]
                if not v:
                    continue
                if not v.startswith(_ENC_PREFIX):
                    plaintext.append(f"{r['connection_id']}.{col}")
                    continue
                raw = base64.urlsafe_b64decode(v[len(_ENC_PREFIX):].encode("ascii"))
                try:
                    current.decrypt(raw)
                    already += 1
                    continue
                except InvalidToken:
                    pass
                try:
                    plain = reader.decrypt(raw)
                except InvalidToken:
                    raise RuntimeError(f"The {col} of connection '{r['connection_id']}' cannot be read with the "
                                       f"current or the previous key -- nothing was changed.") from None
                new = _ENC_PREFIX + base64.urlsafe_b64encode(current.encrypt(plain)).decode("ascii")
                if current.decrypt(base64.urlsafe_b64decode(new[len(_ENC_PREFIX):])) != plain:
                    raise RuntimeError(f"Re-encrypting connection '{r['connection_id']}' did not read back -- "
                                       f"nothing was changed.")
                conn.execute(_text(f"UPDATE connection_metadata SET {col} = :v WHERE connection_id = :c"),
                             {"v": new, "c": r["connection_id"]})
                rewritten += 1
        # the tenants' DATA keys (PII encryption) are wrapped under the same master key -- re-wrapped
        # in the same all-or-nothing transaction, or a rotation would leave every encrypted value unreadable
        keys_rewritten = 0
        pass  # (full-version code removed in the open edition)
    return {"rewritten": rewritten, "already_current": already, "plaintext": plaintext,
            "data_keys_rewritten": keys_rewritten}


def migrate_existing_credentials(tenant_id: Optional[str] = None) -> int:
    """
    One-time (or periodic, if new plaintext rows show up via direct SQL --
    see the module docstring's note that there's still no connection-
    creation UI, so direct SQL inserts remain the only write path today)
    remediation pass: find every connection_metadata row with a plaintext
    password and re-write it encrypted, in place.

    Returns the number of rows migrated. Idempotent -- rows already
    `enc::`-prefixed are skipped, so running this repeatedly is safe.
    """
    import database  # local import: keeps this module importable (e.g. for
                      # `generate-key`) without needing a live DB connection

    where_tenant = "AND tenant_id = :tid" if tenant_id else ""
    params = {"tid": tenant_id} if tenant_id else {}
    rows = database.fetch_all(
        f"SELECT connection_id, password FROM connection_metadata "
        f"WHERE password IS NOT NULL AND password != '' {where_tenant}",
        params,
    )
    migrated = 0
    for row in rows:
        if row["password"].startswith(_ENC_PREFIX):
            continue  # already migrated
        encrypted = encrypt_credential(row["password"])
        database.execute(
            "UPDATE connection_metadata SET password = :pw, updated_at = now() WHERE connection_id = :cid",
            {"pw": encrypted, "cid": row["connection_id"]},
        )
        migrated += 1
        logger.info("Encrypted password for connection_id=%s", row["connection_id"])
    return migrated


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python credential_security.py generate-key | encrypt <plaintext> | migrate [tenant_id] | "
              "key-status | rotate-key")
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == "generate-key":
        print(generate_key())
    elif cmd == "encrypt":
        if len(sys.argv) < 3:
            print("Usage: python credential_security.py encrypt <plaintext>")
            sys.exit(1)
        print(encrypt_credential(sys.argv[2]))
    elif cmd == "migrate":
        tid = sys.argv[2] if len(sys.argv) > 2 else None
        count = migrate_existing_credentials(tid)
        print(f"Migrated {count} connection(s) from plaintext to encrypted password storage.")
    elif cmd == "key-status":
        st = key_status()
        print(f"Readable with the current key: {st['current']}; only with the previous key: {st['previous']}; "
              f"unreadable: {len(st['unreadable'])}; still plaintext: {len(st['plaintext'])}")
        for x in st["unreadable"]:
            print(f"  UNREADABLE: {x}")
        for x in st["plaintext"]:
            print(f"  plaintext: {x} (run: migrate)")
        if st["previous"]:
            print("Not finished: run rotate-key before removing BYOD_CREDENTIAL_KEY_PREVIOUS.")
        elif not st["unreadable"]:
            print("Everything is on the current key -- BYOD_CREDENTIAL_KEY_PREVIOUS can be removed.")
        sys.exit(1 if st["previous"] or st["unreadable"] else 0)
    elif cmd == "rotate-key":
        try:
            r = rotate_key()
        except RuntimeError as exc:
            print(f"NOT ROTATED: {exc}")
            sys.exit(1)
        print(f"Re-encrypted {r['rewritten']} credential(s) under the current key; {r['already_current']} were "
              f"already on it." + (f" Still plaintext (run migrate): {', '.join(r['plaintext'])}." if r['plaintext'] else ""))
        print("Next: remove BYOD_CREDENTIAL_KEY_PREVIOUS from BOTH .env files and run `docker compose up -d` in "
              "both folders.")
    else:
        print(f"Unknown command '{cmd}'.")
        sys.exit(1)
