"""
reference_glossary.py -- DECISIONS.md #197. The pre-built, platform-owned
reference glossary (domain packs: HR, Sales, ERP/finance, Oil & Gas, ...)
and which domains apply to which connections and tables.

What this module does NOT do: link anything to a table or column. That is
link_reference_glossary.py's job, and every link it makes lands PENDING
(semantic.propose_glossary_mapping). A pack being loaded or assigned makes
nothing retrievable -- only confirmed links are ever read (#197).

Domain assignment cascade (narrowest wins, like every other cascade here):
  table_glossary_pack rows for the table   -> those packs, and ONLY those
  else connection_glossary_pack rows       -> the connection's packs
  else                                     -> no packs (the linker skips it)

Pack file format (JSON):
{
  "pack_id": "hr", "domain": "Human Resources", "pack_name": "HR Core",
  "version": "1.0", "description": "...", "source_note": "...",
  "terms": [
    {"term": "Employee Pay Rate", "definition": "...",
     "synonyms": ["salary", "pay"], "name_aliases": ["rate", "pay_rate"],
     "data_kind": "numeric", "applies_to": "column"}
  ]
}
DECISIONS.md #203: a loaded term is NOT used until
standardize_reference_glossary.py has brought it to the platform standard
(standard_status = 'standardized'). Reloads compare the file with the term's
authored_content, so reloading an unchanged file never undoes that.

Re-loading a pack is idempotent: terms are upserted by (pack_id, term);
a term missing from the new file is deactivated (active_flag = FALSE),
never deleted -- tenants may already have adopted it.

CLI:
  python reference_glossary.py load --file packs/hr.json
  python reference_glossary.py list
  python reference_glossary.py assign-connection --tenant-id T --connection-id C --pack hr [--pack sales]
  python reference_glossary.py assign-table --tenant-id T --table-id X --pack hr
  python reference_glossary.py unassign-connection|unassign-table ... --pack hr
  python reference_glossary.py show --tenant-id T [--connection-id C]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import audit
import database

DATA_KINDS = ("numeric", "text", "date", "identifier", "boolean", "any")
APPLIES_TO = ("column", "table")
_PACK_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80]


def _as_csv(value: Any) -> Optional[str]:
    """Accept a JSON list or a comma-separated string; store comma-separated."""
    if value is None:
        return None
    items = value if isinstance(value, list) else str(value).split(",")
    cleaned = [str(v).strip() for v in items if str(v).strip()]
    return ", ".join(cleaned) if cleaned else None


# ---------------------------------------------------------------------------
# Packs
# ---------------------------------------------------------------------------
def validate_pack(pack: Dict[str, Any]) -> List[str]:
    """Every problem found, so a pack author sees all of them at once."""
    errors: List[str] = []
    for key in ("pack_id", "domain", "pack_name", "version", "terms"):
        if not pack.get(key):
            errors.append(f"missing '{key}'")
    if pack.get("pack_id") and not _PACK_ID_RE.match(str(pack["pack_id"])):
        errors.append("pack_id must be 1-40 chars of a-z, 0-9, _")
    seen = set()
    for i, t in enumerate(pack.get("terms") or []):
        where = f"terms[{i}] ({t.get('term', '?')})"
        if not t.get("term") or not t.get("definition"):
            errors.append(f"{where}: 'term' and 'definition' are required")
            continue
        if t["term"].strip().lower() in seen:
            errors.append(f"{where}: duplicate term")
        seen.add(t["term"].strip().lower())
        if t.get("data_kind", "any") not in DATA_KINDS:
            errors.append(f"{where}: data_kind must be one of {DATA_KINDS}")
        if t.get("applies_to", "column") not in APPLIES_TO:
            errors.append(f"{where}: applies_to must be one of {APPLIES_TO}")
    return errors


def load_pack(pack: Dict[str, Any], actor: str = "reference_glossary_cli") -> Dict[str, int]:
    errors = validate_pack(pack)
    if errors:
        raise ValueError("invalid pack: " + "; ".join(errors))
    pack_id = pack["pack_id"]
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO reference_glossary_pack (pack_id, domain, pack_name, version, description, source_note,
                                             active_flag, loaded_at, compatible_systems)
        VALUES (:id, :domain, :name, :version, :description, :source_note, TRUE, :now, :systems)
        ON CONFLICT (pack_id) DO UPDATE SET domain = EXCLUDED.domain, pack_name = EXCLUDED.pack_name,
            version = EXCLUDED.version, description = EXCLUDED.description, source_note = EXCLUDED.source_note,
            active_flag = TRUE, loaded_at = EXCLUDED.loaded_at,
            -- DECISIONS.md #210: only overwrite when this load actually supplies a value, so a reload from a
            -- pack format that doesn't carry this field (hr.json/sales.json) never clobbers it back to NULL.
            compatible_systems = COALESCE(EXCLUDED.compatible_systems, reference_glossary_pack.compatible_systems)
        """,
        {"id": pack_id, "domain": pack["domain"], "name": pack["pack_name"], "version": str(pack["version"]),
         "description": pack.get("description"), "source_note": pack.get("source_note"), "now": now,
         "systems": pack.get("compatible_systems")},
    )
    counts = {"created": 0, "updated": 0, "unchanged": 0, "deactivated": 0}
    kept_ids = []
    for t in pack["terms"]:
        ref_term_id = f"{pack_id}:{_slug(t['term'])}"
        kept_ids.append(ref_term_id)
        values = {"id": ref_term_id, "pack": pack_id, "term": t["term"].strip(), "definition": t["definition"].strip(),
                  "synonyms": _as_csv(t.get("synonyms")), "aliases": _as_csv(t.get("name_aliases")),
                  "kind": t.get("data_kind", "any"), "applies": t.get("applies_to", "column"), "now": now}
        # DECISIONS.md #203: compare the file with what was AUTHORED last time,
        # not with the live columns -- the standardizer rewrites those, so
        # comparing with them would report every standardized term as changed
        # and send it back to 'pending' on each reload. Same canonical shape
        # as the standardizer and hand-written SQL (byod_reference_term_authored).
        existing = database.fetch_one(
            "SELECT t.*, (COALESCE(t.authored_content, byod_reference_term_authored(t.term, t.definition, t.synonyms, "
            "t.name_aliases, t.data_kind, t.applies_to)) = byod_reference_term_authored(:term, :definition, :synonyms, "
            ":aliases, :kind, :applies)) AS same_authored FROM reference_glossary_term t WHERE t.ref_term_id = :id",
            values)
        if existing is None:
            database.execute(
                """
                INSERT INTO reference_glossary_term (ref_term_id, pack_id, term, definition, synonyms, name_aliases,
                                                     data_kind, applies_to, active_flag, updated_at, authored_content)
                VALUES (:id, :pack, :term, :definition, :synonyms, :aliases, :kind, :applies, TRUE, :now,
                        byod_reference_term_authored(:term, :definition, :synonyms, :aliases, :kind, :applies))
                """, values)
            counts["created"] += 1
            continue
        if existing["same_authored"] and existing["active_flag"]:
            counts["unchanged"] += 1
            continue
        if existing["same_authored"]:
            # only reactivation: keep the standardized content and its status
            database.execute("UPDATE reference_glossary_term SET active_flag = TRUE, updated_at = :now "
                             "WHERE ref_term_id = :id", values)
            counts["updated"] += 1
            continue
        # New authored content: written to the live columns, which the schema
        # trigger turns back into 'pending' until it is standardized again.
        database.execute(
            """
            UPDATE reference_glossary_term SET term = :term, definition = :definition, synonyms = :synonyms,
                name_aliases = :aliases, data_kind = :kind, applies_to = :applies, active_flag = TRUE, updated_at = :now,
                authored_content = byod_reference_term_authored(:term, :definition, :synonyms, :aliases, :kind, :applies)
            WHERE ref_term_id = :id
            """, values)
        counts["updated"] += 1
    counts["deactivated"] = database.execute(
        "UPDATE reference_glossary_term SET active_flag = FALSE, updated_at = :now "
        "WHERE pack_id = :pack AND active_flag = TRUE AND NOT (ref_term_id = ANY(:kept))",
        {"pack": pack_id, "kept": kept_ids, "now": now}) or 0
    return counts


def load_pack_file(path: str, actor: str = "reference_glossary_cli") -> Dict[str, int]:
    with open(path, encoding="utf-8") as f:
        return load_pack(json.load(f), actor)


def list_packs(active_only: bool = True) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT p.pack_id, p.domain, p.pack_name, p.version, p.description, p.active_flag, p.compatible_systems,
               (SELECT COUNT(*) FROM reference_glossary_term t WHERE t.pack_id = p.pack_id AND t.active_flag) AS term_count,
               (SELECT COUNT(*) FROM reference_glossary_term t WHERE t.pack_id = p.pack_id AND t.active_flag
                  AND t.standard_status = 'standardized') AS standardized_count  -- #203: only these are used
        FROM reference_glossary_pack p
        WHERE (:all OR p.active_flag = TRUE)
        ORDER BY p.domain, p.pack_name
        """, {"all": not active_only})


def active_terms_for_packs(pack_ids: List[str]) -> List[Dict[str, Any]]:
    if not pack_ids:
        return []
    return database.fetch_all(
        """
        SELECT t.*, p.pack_name, p.domain FROM reference_glossary_term t
        JOIN reference_glossary_pack p ON p.pack_id = t.pack_id
        WHERE t.pack_id = ANY(:packs) AND t.active_flag = TRUE AND p.active_flag = TRUE
          AND t.standard_status = 'standardized'  -- DECISIONS.md #203: only terms that meet the platform standard
        ORDER BY t.pack_id, t.term
        """, {"packs": pack_ids})


def unstandardized_term_count(pack_ids: List[str]) -> int:
    """DECISIONS.md #203: active terms in these packs that are NOT used yet
    (pending or needs_attention) -- so a linker run can say why it found
    fewer candidates than the pack has, instead of silently finding none."""
    if not pack_ids:
        return 0
    row = database.fetch_one(
        "SELECT COUNT(*) AS n FROM reference_glossary_term WHERE pack_id = ANY(:packs) AND active_flag = TRUE "
        "AND standard_status <> 'standardized'", {"packs": pack_ids})
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------------------
# Domain assignment (connection + table, narrowest wins)
# ---------------------------------------------------------------------------
def _require_pack(pack_id: str) -> None:
    if not database.fetch_one("SELECT 1 FROM reference_glossary_pack WHERE pack_id = :p AND active_flag = TRUE", {"p": pack_id}):
        raise ValueError(f"reference pack '{pack_id}' not found (or inactive) -- load it first")


def _require_connection(tenant_id: str, connection_id: str) -> None:
    row = database.fetch_one("SELECT tenant_id FROM connection_metadata WHERE connection_id = :c", {"c": connection_id})
    if not row or row["tenant_id"] != tenant_id:
        raise ValueError(f"connection '{connection_id}' not found for tenant '{tenant_id}'")


def _require_table(tenant_id: str, table_id: str) -> None:
    row = database.fetch_one("SELECT tenant_id FROM table_metadata WHERE table_id = :t", {"t": table_id})
    if not row or row["tenant_id"] != tenant_id:
        raise ValueError(f"table '{table_id}' not found for tenant '{tenant_id}'")


def assign_pack_to_connection(tenant_id: str, connection_id: str, pack_id: str, actor: Optional[str] = None) -> bool:
    _require_connection(tenant_id, connection_id)
    _require_pack(pack_id)
    created = database.execute(
        "INSERT INTO connection_glossary_pack (tenant_id, connection_id, pack_id, assigned_by) VALUES (:t, :c, :p, :a) "
        "ON CONFLICT (connection_id, pack_id) DO NOTHING",
        {"t": tenant_id, "c": connection_id, "p": pack_id, "a": actor})
    if created:
        audit.log_event(tenant_id, "glossary_pack_assigned", actor or "unknown", details=f"connection {connection_id} <- {pack_id}")
    return bool(created)


def unassign_pack_from_connection(tenant_id: str, connection_id: str, pack_id: str, actor: Optional[str] = None) -> bool:
    _require_connection(tenant_id, connection_id)
    removed = database.execute(
        "DELETE FROM connection_glossary_pack WHERE connection_id = :c AND pack_id = :p AND tenant_id = :t",
        {"t": tenant_id, "c": connection_id, "p": pack_id})
    if removed:
        audit.log_event(tenant_id, "glossary_pack_unassigned", actor or "unknown", details=f"connection {connection_id} -x {pack_id}")
    return bool(removed)


def assign_pack_to_table(tenant_id: str, table_id: str, pack_id: str, actor: Optional[str] = None) -> bool:
    """A table with ANY table-level pack uses only its own packs, not its
    connection's -- assign every domain the table belongs to."""
    _require_table(tenant_id, table_id)
    _require_pack(pack_id)
    created = database.execute(
        "INSERT INTO table_glossary_pack (tenant_id, table_id, pack_id, assigned_by) VALUES (:t, :x, :p, :a) "
        "ON CONFLICT (table_id, pack_id) DO NOTHING",
        {"t": tenant_id, "x": table_id, "p": pack_id, "a": actor})
    if created:
        audit.log_event(tenant_id, "glossary_pack_assigned", actor or "unknown", table_id=table_id, details=f"table <- {pack_id}")
    return bool(created)


def unassign_pack_from_table(tenant_id: str, table_id: str, pack_id: str, actor: Optional[str] = None) -> bool:
    _require_table(tenant_id, table_id)
    removed = database.execute(
        "DELETE FROM table_glossary_pack WHERE table_id = :x AND pack_id = :p AND tenant_id = :t",
        {"t": tenant_id, "x": table_id, "p": pack_id})
    if removed:
        audit.log_event(tenant_id, "glossary_pack_unassigned", actor or "unknown", table_id=table_id, details=f"table -x {pack_id}")
    return bool(removed)


def connection_packs(connection_id: str) -> List[str]:
    return [r["pack_id"] for r in database.fetch_all(
        "SELECT cp.pack_id FROM connection_glossary_pack cp JOIN reference_glossary_pack p ON p.pack_id = cp.pack_id "
        "WHERE cp.connection_id = :c AND p.active_flag ORDER BY cp.pack_id", {"c": connection_id})]


def table_packs(table_id: str) -> List[str]:
    return [r["pack_id"] for r in database.fetch_all(
        "SELECT tp.pack_id FROM table_glossary_pack tp JOIN reference_glossary_pack p ON p.pack_id = tp.pack_id "
        "WHERE tp.table_id = :x AND p.active_flag ORDER BY tp.pack_id", {"x": table_id})]


def effective_domain_names(pack_ids: List[str]) -> List[str]:
    """DECISIONS.md #199: the display domain names (e.g. 'Human Resources')
    of a set of pack ids -- what semantic.get_workspace_glossary_candidates()
    matches a tenant's own business_glossary.business_domain against."""
    if not pack_ids:
        return []
    return [r["domain"] for r in database.fetch_all(
        "SELECT DISTINCT domain FROM reference_glossary_pack WHERE pack_id = ANY(:p) AND active_flag", {"p": pack_ids})]


def effective_packs_for_table(tenant_id: str, table_id: str) -> Dict[str, Any]:
    """{"pack_ids": [...], "origin": "table" | "connection" | "none"}."""
    row = database.fetch_one("SELECT tenant_id, connection_id FROM table_metadata WHERE table_id = :t", {"t": table_id})
    if not row or row["tenant_id"] != tenant_id:
        raise ValueError(f"table '{table_id}' not found for tenant '{tenant_id}'")
    own = table_packs(table_id)
    if own:
        return {"pack_ids": own, "origin": "table"}
    conn = connection_packs(row["connection_id"])
    return {"pack_ids": conn, "origin": "connection" if conn else "none"}


def domain_overview(tenant_id: str, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every table in scope with its effective packs -- for the CLI/UI."""
    tables = database.fetch_all(
        "SELECT t.table_id, t.table_name, t.connection_id, c.connection_name FROM table_metadata t "
        "JOIN connection_metadata c ON c.connection_id = t.connection_id "
        "WHERE t.tenant_id = :tid AND t.active_flag = TRUE AND (:cid IS NULL OR t.connection_id = :cid) "
        "ORDER BY c.connection_name, t.table_name", {"tid": tenant_id, "cid": connection_id})
    for t in tables:
        t.update(effective_packs_for_table(tenant_id, t["table_id"]))
    return tables


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Reference glossary packs and domain assignment (DECISIONS.md #197).")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("load"); s.add_argument("--file", required=True, action="append")
    sub.add_parser("list")
    for name in ("assign-connection", "unassign-connection"):
        s = sub.add_parser(name); s.add_argument("--tenant-id", required=True); s.add_argument("--connection-id", required=True)
        s.add_argument("--pack", required=True, action="append"); s.add_argument("--actor", default="reference_glossary_cli")
    for name in ("assign-table", "unassign-table"):
        s = sub.add_parser(name); s.add_argument("--tenant-id", required=True); s.add_argument("--table-id", required=True)
        s.add_argument("--pack", required=True, action="append"); s.add_argument("--actor", default="reference_glossary_cli")
    s = sub.add_parser("show"); s.add_argument("--tenant-id", required=True); s.add_argument("--connection-id", default=None)
    s = sub.add_parser("adopted-report"); s.add_argument("--tenant-id", required=True); s.add_argument("--pack", default=None)
    return p.parse_args(argv)


def adopted_terms_report(tenant_id: str, pack_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """DECISIONS.md #222: "which of the pre-built glossary is actually
    bound" for a real tenant -- every reference term this tenant has
    ADOPTED (business_glossary.reference_term_id set, #197), with its
    real link status. Distinct from #218's content_readiness(), which
    asks a PACK-level question ("is this term used by ANY tenant
    anywhere") -- this asks the TENANT-level question a person actually
    wants after a real implementation run: for THIS tenant, what
    happened to each adopted term.

    status is one of:
      'confirmed' -- linked to a real column, reviewed and approved
      'pending'   -- linked, but awaiting Round 2 review
      'adopted, unlinked' -- adopted into this tenant's glossary, but no
        link exists yet (the linker never proposed one, or it was
        rejected) -- the honest "nothing happened here" case.
    """
    return database.fetch_all(
        """
        SELECT g.glossary_id, g.term, g.reference_term_id, rt.pack_id,
               m.table_id, t.table_name, m.column_name, m.status AS link_status,
               m.confidence, m.reviewed_by, m.reviewed_at
        FROM business_glossary g
        JOIN reference_glossary_term rt ON rt.ref_term_id = g.reference_term_id
        LEFT JOIN glossary_term_mapping m ON m.glossary_id = g.glossary_id AND m.status IN ('confirmed', 'pending')
        LEFT JOIN table_metadata t ON t.table_id = m.table_id
        WHERE g.tenant_id = :tid AND g.active_flag = TRUE
          AND (CAST(:pack AS TEXT) IS NULL OR rt.pack_id = :pack)
        ORDER BY rt.pack_id, g.term
        """, {"tid": tenant_id, "pack": pack_id})


def print_adopted_terms_report(tenant_id: str, pack_id: Optional[str] = None) -> None:
    rows = adopted_terms_report(tenant_id, pack_id)
    if not rows:
        print(f"No adopted reference terms for tenant '{tenant_id}'" + (f" in pack '{pack_id}'" if pack_id else "") + ".")
        return
    confirmed = [r for r in rows if r["link_status"] == "confirmed"]
    pending = [r for r in rows if r["link_status"] == "pending"]
    unlinked = [r for r in rows if r["link_status"] is None]
    for r in rows:
        if r["link_status"] == "confirmed":
            where = f"-> {r['table_name']}.{r['column_name']}"
        elif r["link_status"] == "pending":
            where = f"-> {r['table_name']}.{r['column_name']} (pending review)"
        else:
            where = "(adopted, no link yet)"
        print(f"  {r['pack_id']:16s} {r['term']:32s} {where}")
    print(f"\n{len(rows)} adopted term(s): {len(confirmed)} confirmed, {len(pending)} pending review, "
         f"{len(unlinked)} adopted but not yet linked to anything.")


def main(argv=None) -> int:
    a = _parse_args(argv)
    try:
        if a.cmd == "load":
            for path in a.file:
                print(f"{path}: {load_pack_file(path)}")
        elif a.cmd == "list":
            for pk in list_packs():
                systems = f" [{', '.join(pk['compatible_systems'])}]" if pk.get("compatible_systems") else ""
                print(f"{pk['pack_id']:12s} {pk['domain']:24s} {pk['pack_name']} v{pk['version']} ({pk['term_count']} terms, {pk['standardized_count']} standardized){systems}")
        elif a.cmd in ("assign-connection", "unassign-connection"):
            fn = assign_pack_to_connection if a.cmd == "assign-connection" else unassign_pack_from_connection
            for pk in a.pack:
                print(f"{a.cmd} {a.connection_id} {pk}: {'changed' if fn(a.tenant_id, a.connection_id, pk, a.actor) else 'no change'}")
        elif a.cmd in ("assign-table", "unassign-table"):
            fn = assign_pack_to_table if a.cmd == "assign-table" else unassign_pack_from_table
            for pk in a.pack:
                print(f"{a.cmd} {a.table_id} {pk}: {'changed' if fn(a.tenant_id, a.table_id, pk, a.actor) else 'no change'}")
        elif a.cmd == "show":
            for t in domain_overview(a.tenant_id, a.connection_id):
                print(f"{t['connection_name']:20s} {t['table_name']:32s} {','.join(t['pack_ids']) or '-':20s} ({t['origin']})")
        elif a.cmd == "adopted-report":
            print_adopted_terms_report(a.tenant_id, a.pack)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
