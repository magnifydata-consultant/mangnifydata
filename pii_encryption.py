"""
pii_encryption.py -- (step 2, chunk 2 part B): PII ENCRYPTION as designed.

- KEYS PER TENANT, two of them: DETERMINISTIC (AES-SIV) and RANDOMIZED (AES-GCM). Created on first use, stored only
  WRAPPED under the master key (BYOD_CREDENTIAL_KEY, the same as connection secrets) in `tenant_data_key`, and
  re-wrapped by the master key's rotation (credential_security.rotate_key). Never logged, never shown.
- DETERMINISTIC for PII used as a KEY: the same value always gives the same token ("det1:..."), so joins, counts and
  duplicate checks still work on encrypted data (a CNIC linking HR to CRM) -- slightly weaker, equal values look
  equal. RANDOMIZED for every other PII column ("rnd1:..."): strongest, unusable for joins until decrypted.
- WHICH COLUMNS (column_policy): the column's PII category (semantic_column_metadata.pii_category) or a Restricted
  classification -- both reviewed by a person in the existing flow; a KEY = a primary key or a column in a join
  candidate. A person may override per column -- deterministic / randomized / none -- with a reason, audited.
- DECRYPTION only for an administrator (a controlled step later -- entity matching), audited with the purpose,
  never with the value.
Values are encrypted as text: an encrypted column is a text column in Raw.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any, Dict, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, AESSIV

import connections
import credential_security
import security
import database
import editions

DETERMINISTIC, RANDOMIZED, NONE = "deterministic", "randomized", "none"
_PREFIX = {DETERMINISTIC: "det1:", RANDOMIZED: "rnd1:"}
_KEYS: Dict[tuple, bytes] = {}          # (tenant, kind) -> raw key, per process


class PiiError(ValueError):
    """A PII-encryption rule broken -- in plain words."""


def _key(tenant_id: str, kind: str) -> bytes:
    if not editions.enabled("access_control"):   # full-version (access_control)
        raise ValueError("Encrypting personal data is part of the full version.")
    pass  # (full-version code removed in the open edition)


def encrypt(tenant_id: str, value: Any, mode: str) -> Optional[str]:
    """A token for one value (None stays None; any value is encrypted as its text)."""
    if value is None:
        return None
    data = str(value).encode("utf-8")
    if mode == DETERMINISTIC:
        token = AESSIV(_key(tenant_id, DETERMINISTIC)).encrypt(data, None)
    elif mode == RANDOMIZED:
        nonce = os.urandom(12)
        token = nonce + AESGCM(_key(tenant_id, RANDOMIZED)).encrypt(nonce, data, None)
    else:
        raise PiiError(f"'{mode}' is not an encryption mode -- use deterministic or randomized.")
    return _PREFIX[mode] + base64.urlsafe_b64encode(token).decode("ascii")


def is_token(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(tuple(_PREFIX.values()))


def decrypt(tenant_id: str, token: str, actor: str, purpose: Optional[str] = None) -> Optional[str]:
    """ADMIN ONLY. Audited with the purpose -- never with the value."""
    admin = connections.require_admin(actor)
    if token is None:
        return None
    mode = next((m for m, p in _PREFIX.items() if str(token).startswith(p)), None)
    if not mode:
        raise PiiError("That is not an encrypted value.")
    raw = base64.urlsafe_b64decode(token[len(_PREFIX[mode]):].encode("ascii"))
    try:
        if mode == DETERMINISTIC:
            plain = AESSIV(_key(tenant_id, DETERMINISTIC)).decrypt(raw, None)
        else:
            plain = AESGCM(_key(tenant_id, RANDOMIZED)).decrypt(raw[:12], raw[12:], None)
    except InvalidTag:
        raise PiiError("This value was encrypted for another workspace (or it is damaged) -- not decrypted.") from None
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, 'pii_decrypted', "
                     ":u, :d)", {"t": tenant_id, "u": admin["email"],
                                 "d": json.dumps({"mode": mode, "purpose": purpose or "not given"})})
    return plain.decode("utf-8")


def decrypt_for_step(tenant_id: str, tokens, purpose: str, actor: Optional[str] = None) -> Dict[str, str]:
    """decryption inside a CONTROLLED, signed-off step (entity matching on the columns its approved
    version permits) -- not a person reading values. The plaintext stays in the caller's memory; ONE audit row per
    call with the purpose and the count -- never a value. {token: plaintext}; a token of another workspace is skipped."""
    out: Dict[str, str] = {}
    for token in {t for t in tokens if is_token(t)}:
        mode = next(m for m, p in _PREFIX.items() if token.startswith(p))
        raw = base64.urlsafe_b64decode(token[len(_PREFIX[mode]):].encode("ascii"))
        try:
            plain = (AESSIV(_key(tenant_id, DETERMINISTIC)).decrypt(raw, None) if mode == DETERMINISTIC
                     else AESGCM(_key(tenant_id, RANDOMIZED)).decrypt(raw[:12], raw[12:], None))
        except InvalidTag:
            continue
        out[token] = plain.decode("utf-8")
    if out:
        database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                         "'pii_decrypted', :u, :d)", {"t": tenant_id, "u": actor or "pipeline",
                                                      "d": json.dumps({"purpose": purpose, "values": len(out),
                                                                       "mode": "controlled step"})})
    return out


def _own_table(tenant_id: str, table_id: str) -> None:
    if not database.fetch_one("SELECT 1 FROM table_metadata WHERE table_id = :i AND tenant_id = :t",
                              {"i": table_id, "t": tenant_id}):
        raise PiiError(f"No table '{table_id}' in this workspace.")


def column_policy(tenant_id: str, table_id: str) -> Dict[str, str]:
    """{column: deterministic | randomized} for this table's PII columns -- a person's choice first, else derived:
    PII category or Restricted -> encrypted; a primary key or a join column -> deterministic, else randomized."""
    _own_table(tenant_id, table_id)
    sem = database.fetch_all("SELECT column_name, pii_category, classification, pii_encryption FROM "
                             "semantic_column_metadata WHERE table_id = :t", {"t": table_id})
    keys = {r["column_name"] for r in database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :t AND is_primary_key = TRUE", {"t": table_id})}
    keys |= {r["c"] for r in database.fetch_all(
        "SELECT source_column AS c FROM table_relationship_metadata WHERE source_table_id = :t AND active_flag = TRUE "
        "UNION SELECT target_column FROM table_relationship_metadata WHERE target_table_id = :t AND active_flag = TRUE",
        {"t": table_id})}
    out: Dict[str, str] = {}
    for r in sem:
        chosen = r["pii_encryption"]
        if chosen:
            if chosen != NONE:
                out[r["column_name"]] = chosen
            continue
        # an unknown class value fails closed -- encrypted like Restricted
        if r["pii_category"] or security.effective_level(r["classification"]) == "Restricted":
            out[r["column_name"]] = DETERMINISTIC if r["column_name"] in keys else RANDOMIZED
    return out


def set_column_encryption(tenant_id: str, table_id: str, column_name: str, mode: str, actor: str,
                          reason: Optional[str] = None) -> None:
    """ADMIN ONLY: a person's choice for one column (deterministic / randomized / none), with the reason; audited."""
    if mode not in (DETERMINISTIC, RANDOMIZED, NONE):
        raise PiiError(f"'{mode}' -- choose deterministic, randomized or none.")
    admin = connections.require_admin(actor)
    _own_table(tenant_id, table_id)
    n = database.execute("UPDATE semantic_column_metadata SET pii_encryption = :m, pii_encryption_reason = :r "
                         "WHERE table_id = :t AND column_name = :c", {"m": mode, "r": reason, "t": table_id,
                                                                      "c": column_name})
    if not n:
        raise PiiError(f"'{column_name}' has no semantic record in this table yet -- run discovery first.")
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                     "'pii_encryption_set', :u, :d)",
                     {"t": tenant_id, "u": admin["email"],
                      "d": json.dumps({"table_id": table_id, "column": column_name, "mode": mode, "reason": reason})})


def encrypt_row(tenant_id: str, row: Dict[str, Any], policy: Dict[str, str]) -> Dict[str, Any]:
    """The row with every policy column encrypted (the others untouched)."""
    return {k: (encrypt(tenant_id, v, policy[k]) if k in policy else v) for k, v in row.items()}
