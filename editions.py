"""the ONE source of truth for the open-source / full-version split.

The open-source edition must ship NO full-version feature code. This is enforced two ways:
  A (markers): full-version code in the main app is wrapped in `# >>> FULLVER START: <feature>` / `# <<< FULLVER END`
    blocks, and each whole full-version file begins with `# FULLVER-FILE: <feature>`. The release script
    (make_open_source.py) DROPS marked files and STRIPS marked blocks.
  B (gates): each full-version block is also guarded by `if editions.enabled("<feature>"):` so the app runs whether or
    not the module is present -- in the open edition the gate is off and nothing is imported or wired.

Together: the open edition cannot CONTAIN a full-version module (A removes it) and cannot RUN one (B gates it off).
`tests/test_editions_guards.py` checks the main app against the lists below on every build.

NOTE: Iceberg is OPEN -- iceberg_target is the LOCAL-LANDING format used when no target connection is
given (a local SqlCatalog + local disk), so iceberg_target / switch_to_iceberg / verify_iceberg / reset_iceberg_tables
are NOT full-version.
"""
import os

EDITION = os.environ.get("BYOD_EDITION", "full").strip().lower()
IS_OPEN = EDITION == "open"

# 1. Full-version FEATURES (the gate keys).
FULLVER_FEATURES = frozenset({
    "transformations",   # transformation, data_layers, incremental, layer_lineage, lineage, history
    # (C2): landing to LOCAL files (ingestion, check_ingestion_log, run_metadata / etl_run_logs) is
    # OPEN; what stays full-version is landing into a target database, the Raw layer and encryption on landing:
    "landing_targets",   # raw_landing, landing_encryption, ingestion's target-database paths
    "remote_sources",    # files_remote
    "ssh",               # ssh_tunnel
    "saas",              # saas_odata
    "merging",           # entity_matching
    "scheduling",        # scheduler, alerts
    "reference_packs",   # reference_templates, prebuilt, export/import reference packs
    "deletion",          # erasure
    "quarantine",        # quarantine
    # (groups 2, 5, 7, 1b)
    "sign_in",           # auth_config: sign-in settings (the open edition has no sign-in)
    "access_control",    # masking policies, grants to others, per-workspace keys (migrate_classification)
    "raid",              # the RAID log (raid)
    "dq_remediation",    # assigning and tracking data-quality fixes (team workflow)
})

# 2. The whole full-version MODULES the release drops (32; 34 at). Iceberg modules are OPEN and NOT here.
FULLVER_MODULES = frozenset({
    "transformation", "data_layers", "incremental", "layer_lineage", "lineage", "history",
    "layer_generation", "layer_queries",
    "raw_landing", "landing_encryption",   # ingestion + check_ingestion_log are open (C2)
    "files_remote", "ssh_tunnel", "saas_odata", "entity_matching",
    "scheduler", "alerts",
    "reference_templates", "prebuilt", "export_reference_packs", "import_reference_pack_xlsx",
    "erasure", "quarantine",
    # missed by the module cut
    "reference_glossary", "reference_metric_pack", "suggest_reference_metrics", "suggest_reference_analyses",
    "bind_reference_metrics", "bind_reference_analyses", "standardize_reference_glossary", "link_reference_glossary",
    "raid", "migrate_classification",
})

MODULE_FEATURE = {
    "transformation": "transformations", "data_layers": "transformations", "incremental": "transformations",
    "layer_lineage": "transformations", "lineage": "transformations", "history": "transformations",
    "layer_generation": "transformations", "layer_queries": "transformations",
    "raw_landing": "landing_targets", "landing_encryption": "landing_targets",
    "files_remote": "remote_sources", "ssh_tunnel": "ssh", "saas_odata": "saas", "entity_matching": "merging",
    "scheduler": "scheduling", "alerts": "scheduling",
    "reference_templates": "reference_packs", "prebuilt": "reference_packs",
    "export_reference_packs": "reference_packs", "import_reference_pack_xlsx": "reference_packs",
    "erasure": "deletion", "quarantine": "quarantine",
    "reference_glossary": "reference_packs", "reference_metric_pack": "reference_packs",
    "suggest_reference_metrics": "reference_packs", "suggest_reference_analyses": "reference_packs",
    "bind_reference_metrics": "reference_packs", "bind_reference_analyses": "reference_packs",
    "standardize_reference_glossary": "reference_packs", "link_reference_glossary": "reference_packs",
    "raid": "raid", "migrate_classification": "access_control",
}

# features that are full-version code PATHS in shared files, with no module of their own
FEATURES_WITHOUT_MODULE = frozenset({"sign_in", "dq_remediation"})

# 3.: the full-version TABLES -- not in the open edition's database. The open code may not read or
# write them outside a FULLVER block (tests/test_612_open_edition_tables.py); the release's table_editions.json must
# list exactly these as "Enterprise" (make_open_source.py refuses a release when the two disagree). dq_issue moved to
# the open edition (rules run by hand write their issues there).
FULLVER_TABLES = frozenset({
    # sign-in (the open edition has none)
    "auth_config",
    # data layers, transformations, merging
    "data_layer", "layer_query", "layer_query_comment", "layer_query_version", "layer_run_log",
    "transformation_metadata", "transformation_ddl", "transformation_run", "datamart_metadata",
    "table_datamart_mapping", "merge_review", "merge_entity", "merge_entity_version", "merge_master_retired",
    # reference packs
    "reference_glossary_pack", "reference_glossary_term", "reference_metric", "reference_analysis",
    "reference_pack_instructions", "reference_standardization_log", "reference_term_embedding",
    "connection_glossary_pack", "table_glossary_pack",
    # security: masking policies, grants to others, per-workspace keys, deletion, quarantine
    "data_access_policy", "classified_access_grant", "tenant_data_key", "erasure_request", "quarantine_decision",
    # landing runs, schedules, alerts, remote sources, SaaS
    "schedule",   # run_metadata / etl_run_logs (landing runs) are open since C2
    "sched_run", "ingestion_schedule", "alert", "file_remote_seen",
    "api_sync_log",
    # team workflow: remediation tracking, the RAID log
    "dq_remediation", "raid_entry", "raid_event", "raid_question_link",
})

# 4.: the ONLY places where code behaves differently in the open edition (beyond switching full-version
# features off with enabled()). Rule: a feature comes to the main app first, then the open
# edition -- so each open-only DEFAULT must have a main-app setting that gives the same behaviour.
# tests/test_621_editions_parity.py fails on a new read of IS_OPEN that is not listed here.
OPEN_DEFAULTS = {
    "auth.local_admin_mode": "the person at this machine is the administrator when sign-in is off -- main app: "
                             "BYOD_LOCAL_ADMIN=true (with BYOD_AUTH_DISABLED=true)",
    "explorer_service.explorer_mode": "the Data Explorer reads the source database live -- main app: "
                                      "BYOD_EXPLORER_MODE=source",
    "app.show_placeholders": "placeholder (not built yet) pages are hidden from the menu (DECISIONS.md #632) -- main "
                             "app: BYOD_SHOW_PLACEHOLDERS=false",
}

MARKER_START = "# >>> FULLVER START:"
MARKER_END = "# <<< FULLVER END"
FILE_MARKER = "# FULLVER-FILE:"


def enabled(feature: str) -> bool:
    """True when `feature` is available in THIS edition -- always in the full edition, never in the open edition.
    An unknown key is treated as not full-version (always on) so a typo fails loud in tests."""
    if feature not in FULLVER_FEATURES:
        return True
    return not IS_OPEN
