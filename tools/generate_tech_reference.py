"""
tools/generate_tech_reference.py. Regenerates the technical reference PDF from the CURRENT
code: the two flows (flow controller, implementation run), every Python module in sequence with its purpose and the
tables it writes/reads, the database schema table by table and column by column (which module sets each column and
why), and the technical concepts used, with where.

Everything structural is READ from the code each time -- schema.sql (tables, columns, comments), every SQL statement
in every .py (who inserts/updates/deletes which table and column; who reads it), the modules' docstrings, and the
implementation runner's step list -- so the PDF never drifts from what is deployed. The hand-written parts (step
purposes, the discovery flow, the concepts, purposes for newer tables and key columns) live below; update them when a
decision changes them.

Usage (from the backend folder):
    docker compose exec app python tools/generate_tech_reference.py
    docker compose exec app python tools/generate_tech_reference.py --output /app/review_workbooks/tech_reference.pdf
    python tools/generate_tech_reference.py --ui-path <another copy's ui folder>   (rarely needed)
The UI's modules (ui/app.py, ui/auth.py -- inside this folder since) are always included;
"""
from __future__ import annotations

import argparse
import ast
import datetime
import glob
import html
import json
import os
import re
import sys

from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (BaseDocTemplate, PageTemplate, Frame, Paragraph, Spacer, Table, TableStyle, PageBreak,
                                KeepTogether, CondPageBreak)
from reportlab.platypus.tableofcontents import TableOfContents

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

_UNICODE = True


def _fonts():
    """DejaVu when the system has it (full Unicode); otherwise the built-in Helvetica (Latin-1 only, see _safe)."""
    global _UNICODE
    for d in ("/usr/share/fonts/truetype/dejavu/", "C:/Windows/Fonts/"):
        if os.path.exists(os.path.join(d, "DejaVuSans.ttf")):
            pdfmetrics.registerFont(TTFont("DV", d + "DejaVuSans.ttf")); pdfmetrics.registerFont(TTFont("DVB", d + "DejaVuSans-Bold.ttf"))
            cond = os.path.join(d, "DejaVuSansCondensed.ttf")
            if os.path.exists(cond):
                pdfmetrics.registerFont(TTFont("DVC", cond)); pdfmetrics.registerFont(TTFont("DVCB", d + "DejaVuSansCondensed-Bold.ttf"))
            else:
                pdfmetrics.registerFont(TTFont("DVC", d + "DejaVuSans.ttf")); pdfmetrics.registerFont(TTFont("DVCB", d + "DejaVuSans-Bold.ttf"))
            from reportlab.lib.fonts import addMapping
            addMapping("DV", 0, 0, "DV"); addMapping("DV", 1, 0, "DVB"); addMapping("DVC", 0, 0, "DVC"); addMapping("DVC", 1, 0, "DVCB")
            return "DV", "DVB", "DVC", "DVCB"
    _UNICODE = False
    return "Helvetica", "Helvetica-Bold", "Helvetica", "Helvetica-Bold"


def _safe(t: str) -> str:
    if _UNICODE:
        return t
    for a, b in (("\u2013", "-"), ("\u2014", "--"), ("\u2192", "->"), ("\u2190", "<-"), ("\u2026", "..."), ("\u2018", "'"),
                 ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2264", "<="), ("\u2265", ">="), ("\u00d7", "x")):
        t = t.replace(a, b)
    return t.encode("latin-1", "replace").decode("latin-1")


MD_TABLES = {'ai_feedback': ('RAG / knowledge / feedback', '**UNUSED** (no document RAG or feedback loop exists yet).'),
 'ai_prompt_log': ('Governed Context & AI (Layers 1–5)',
                   'the exact prompt sent on every opted-in LLM call, plus a structured `context_manifest` of which '
                   'governed evidence was included.'),
 'ai_query_log': ('Governed Context & AI (Layers 1–5)',
                  'every Ask MagnifyData attempt (question, generated and executed SQL, status, timing).'),
 'app_user': ('Tenant, connection & auth', 'real authentication (local password + Google/Microsoft SSO), PR-1.'),
 'auth_config': ('Tenant, connection & auth', 'real authentication (local password + Google/Microsoft SSO), PR-1.'),
 'business_glossary': ('Semantic layer & governance',
                       'terms; `term_source` (`human`|`llm`), `is_reviewed` (LLM suggestions start FALSE and '
                       'inactive).'),
 'byod_table_catalog': ('Source & schema (discovery)',
                        'raw "what discovery saw" inventory (deliberately NOT the in-scope decision — see '
                        '`table_metadata.onboarded_flag`).'),
 'column_metadata': ('Source & schema (discovery)',
                     'PK `(table_id, column_name)`; `data_type`, `is_primary_key`, `nullable`.'),
 'column_metadata_snapshot': ('Source & schema (discovery)', 'schema-drift history.'),
 'connection_metadata': ('Tenant, connection & auth',
                         'one row per source/target connection. `connection_role` (`SOURCE`|`TARGET`), `active_flag` '
                         '(checked everywhere via `governance.require_active_connection()`), `target_connection_id` '
                         '(self-FK), `storage_format`, `low_cardinality_threshold`. Credentials encrypted (Fernet, '
                         '`enc::` prefix).'),
 'consultant_business_model': ('Semantic layer & governance',
                               'one row per consultant run on one connection: `dossier` (JSONB, the compact schema '
                               'description the model read), `dossier_hash` (SHA-256 of its rendered text), '
                               '`dossier_tokens`, `status` ok | failed | dossier_only, `business_model` (JSONB, '
                               'validated: domain, summary, entities, relationships, key measures/dimensions, headline '
                               'questions, uncertainties, data notes), `validation` (what code dropped and why), '
                               '`model`, `reasoning_effort`, `tokens`, `cost_usd`, `error` (for a failure: cause and '
                               'what to fix), `created_by/_at`. History kept; newest per connection is current. '
                               'Read-only for the rest of the system (Phase 1).'),
 'data_access_policy': ('Semantic layer & governance', 'role-based masking policies.'),
 'data_layer': ('Data organization',
                'tenant-defined layers (Bronze/Silver/Gold or any name), with per-layer default storage '
                'format/target/retention.'),
 'datamart_metadata': ('Data organization', '**UNUSED.**'),
 'document_chunk_metadata': ('RAG / knowledge / feedback', '**UNUSED** (no document RAG or feedback loop exists yet).'),
 'document_metadata': ('RAG / knowledge / feedback', '**UNUSED** (no document RAG or feedback loop exists yet).'),
 'etl_run_logs': ('Ingestion & runs', 'ingestion runs.'),
 'fact_answer_log': ('Facts Layer',
                     'one row per routed question: `answer_policy`, `route_action` (CHECK: `direct_metric` | '
                     '`direct_fact` | `adjudicate` | `sql` | `decline` — must match `fact_router.Route.action`, #188), '
                     '`mode`, `match_kind` (`direct` | `adjudicated`), `chosen_ids`, `candidates` (JSONB top-k with '
                     'similarities), `check_reason`, `is_fact_miss` (partial index — the list of questions no fact '
                     'answered, i.e. the evidence for which Job 3b facts to build).'),
 'fact_freshness_config': ('Facts Layer',
                           'per-tenant, per-fact-type answer-time age limit (#175). PK `(tenant_id, fact_type)`; no '
                           'row = deployment default, a number = hours (1..8784), NULL = no limit. '
                           '`intelligence_fact.computed_at` means "last verified against the data" (profiling time for '
                           'profile facts).'),
 'fact_routing_config': ('Facts Layer',
                         'per-tenant facts-first answer routing (#186–#188, #190, #193). PK `tenant_id`; **no row = '
                         "deployment defaults** (`fact_router.DEFAULT_POLICY = 'facts_only'`, placeholder thresholds "
                         '0.85 bypass / 0.45 floor). `answer_policy` ∈ `facts_only` | `facts_first` | `sql_first` — '
                         "column DEFAULT `'facts_only'`, matching the code (#193; it was `'facts_first'` before). "
                         '`fact_bypass_similarity`/`fact_floor_similarity` (NULL = default; floor ≤ bypass enforced), '
                         '`direct_bypass_disabled` (TRUE = never answer on similarity alone), `calibrated_at` + '
                         '`calibration_report` (JSONB, written by `calibrate_facts.py --apply`, which writes '
                         'thresholds only and never changes the policy — #193). A row always overrides the code '
                         'default: written by the Workspace "Answer policy" panel and by calibration.'),
 'glossary_clarification': ('Semantic layer & governance',
                            'a question the reference-glossary linker asks a PERSON instead of guessing a link: the '
                            'LLM answered `clarify`, or picked a term below 60 % confidence. `table_id` (+ '
                            '`column_name`, NULL = table level), '
                            '`proposed_cand_id`/`proposed_term`/`proposed_confidence`, `options` (JSONB list of `{key '
                            'A..E, cand_id, kind reference|workspace, term, definition, ref_term_id | glossary_id}` — '
                            'the ONLY terms an answer may pick), `reason`, `question`, `answer_format`, `status` open '
                            '| applied | dismissed, `answer` (option key, `none` or `skip`), `answer_note`, '
                            '`applied_result`, `source` llm | low_confidence | deterministic, `asked_by`, '
                            '`answered_by/_at`. Partial unique index: at most ONE open question per (table, column). A '
                            'picked option writes a CONFIRMED `glossary_term_mapping` row (source `human`, the '
                            'answerer as reviewer); `none`/`skip` write nothing, and the linker treats the offered '
                            'terms as rejected for that column. The implementation run pauses on open rows (step '
                            '`glossary_clarifications`).'),
 'glossary_term_embedding': ('Semantic layer & governance',
                             "per-TENANT embedding cache for the workspace's own terms (FK → `business_glossary`), "
                             'separate from the platform-wide `reference_term_embedding` (different FK target, so they '
                             "cannot share a table). rejected (column DEFAULT `'pending'`; pre-#197 rows were "
                             'backfilled `confirmed`), `source` human | llm | deterministic, `confidence` (0–1), '
                             '`reason`, `reviewed_by/_at`. **Every reader that feeds answers, compiled context, fact '
                             "descriptors or suggestions filters `status = 'confirmed'`.** Unlinking marks `rejected` "
                             "(remembered) rather than deleting. tenant); `term_source` now allows `'reference'` "
                             '(constraint `ck_business_glossary_term_source`).'),
 'glossary_term_mapping': ('Semantic layer & governance',
                           '**the canonical** term↔table/column link (supersedes '
                           '`business_glossary.related_table_id`). Unique on `(glossary_id, table_id, '
                           "COALESCE(column_name, ''))`. `is_reviewed`), `business_rule_execution` (append-only "
                           'history).'),
 'governance_audit_log': ('Semantic layer & governance',
                          'append-only provenance for every review, approval, confirm/reject and governance change.'),
 'governed_context_column': ('Governed Context & AI (Layers 1–5)',
                             "Layer 1's compiled, retrievable view of each table/column: `searchable_text`, "
                             '`trust_score` (tables), **`ai_eligible`** (the hard gate everything downstream '
                             "re-checks), `source_hash`, and Layer 2's `embedding_*` columns."),
 'governed_context_table': ('Governed Context & AI (Layers 1–5)',
                            "Layer 1's compiled, retrievable view of each table/column: `searchable_text`, "
                            '`trust_score` (tables), **`ai_eligible`** (the hard gate everything downstream '
                            "re-checks), `source_hash`, and Layer 2's `embedding_*` columns."),
 'implementation_run_lock': ('Implementation runner (#192)',
                             'one active run per tenant; a heartbeat every 30 s; a lock older than 120 s is treated as '
                             'stale.'),
 'implementation_run_log': ('Implementation runner (#192)',
                            'one row per output line (`run_id` groups one invocation; `level` INFO/WARN/ERROR/ACTION). '
                            'Streamed to the page over SSE.'),
 'implementation_run_state': ('Implementation runner (#192)',
                              'PK `(tenant_id, step_id)`; one row per step of `implementation_runner.STEPS` (same ids '
                              'as `run_implementation.ps1`). `status` ∈ `pending` | `in_progress` | `awaiting_human` | '
                              '`success` | `failed`; `phase` (review steps), `attempt_count`, `last_error`, '
                              "`workbook_path`. Kept in the database (not a file) so a metadata reset and the run's "
                              '"already done" state can\'t drift apart (#191).'),
 'ingestion_schedule': ('Ingestion & runs', '**UNUSED** (no scheduler exists; only the reset script touches it).'),
 'intelligence_fact': ('Facts Layer',
                       'precomputed, directly answerable facts. `fact_type`: `profile` (Job 1, from profiling), '
                       '`analytical` (Job 3a, single-table group-by results, need review), `metric_value` (Job 2, a '
                       "confirmed metric's current value; `source_metric_id` set, ON DELETE CASCADE). `fact_subtype` "
                       'discriminates within a type; `fact_key` is the stable identity for analytical '
                       '(`analytical:<table_id>:<dim>:<measure|*>`) and metric-value (`metric_value:<metric_id>`) '
                       'facts, partial-unique per tenant. `fact_value` is JSON; `result_storage_path`/`result_format` '
                       'are reserved for Job 3b (unused today). `is_reviewed` defaults TRUE (Job 3a inserts FALSE). '
                       'Embedded like other retrievable objects — except `metric_value` facts, which are never '
                       'embedded (the metric itself is). What gets embedded is `searchable_text`, a short '
                       '**descriptor** of what the fact is about (business names, reviewed glossary synonyms — built '
                       'by `fact_descriptor.py`), NOT `fact_text` (the answer payload). Pending re-embed is detected '
                       "by `md5(searchable_text)` vs `embedding_source_hash`, so a value refresh doesn't re-embed but "
                       'a new synonym does (#188).'),
 'intelligence_fact_source': ('Facts Layer',
                              'which connection/table/column each fact depends on, with a `role`: `profile_source`, '
                              '`grouping_key`, `measure`, `metric_base_table`, `metric_input`. A fact is only served '
                              'if EVERY source still passes its eligibility check.'),
 'metric_metadata': ('Semantic layer & governance',
                     'metrics. `sql_expression` is a bare aggregate (`SUM(amount)`); `ai_eligible` + `is_reviewed` '
                     'gate AI use (LLM suggestions start both FALSE). Also compiled/embedded for retrieval '
                     '(`searchable_text`, `trust_score`, `embedding_*`).'),
 'reference_glossary_pack': ('Semantic layer & governance',
                             'platform-wide domain pack (`pack_id`, `domain`, `pack_name`, `version`, `source_note`). '
                             'Loaded from JSON by `reference_glossary.py`; not tenant-scoped.'),
 'reference_glossary_term': ('Semantic layer & governance',
                             '`ref_term_id` = `<pack>:<slug>`; `term`, `definition`, `synonyms`, `name_aliases` '
                             '(physical names for the exact-match pass), `data_kind` numeric | text | date | '
                             'identifier | boolean | any, `applies_to` column | table, `active_flag` (FALSE = dropped '
                             'from the latest pack version, never deleted). **#203:** `standard_status` pending | '
                             'standardized | needs_attention (DEFAULT pending; only `standardized` is used by '
                             'linking/adoption), `standard_version`, `standardized_at`, `standardized_by`, '
                             '`standard_issues` (JSONB), `authored_content` (JSONB, shape from '
                             '`byod_reference_term_authored()`). Trigger `trg_reference_term_restandardize` resets any '
                             'content change to pending unless the same UPDATE sets a new `standardized_at`.'),
 'reference_pack_instructions': ('Semantic layer & governance',
                                 "a pack's stated intent for generating its metrics/analyses (`kind` metric | "
                                 "analysis, free-text `instructions`, `version`). Read by Part 2's generator (#206), "
                                 'not yet built. analysis TEMPLATES, over `{ref_term_id}` placeholders, not real '
                                 'columns. Same standard-status/authored_content/trigger shape as '
                                 '`reference_glossary_term`. Written by `suggest_reference_metrics.py` / '
                                 '`suggest_reference_analyses.py`, bound by `bind_reference_metrics.py` / '
                                 '`bind_reference_analyses.py` (#207). log table now also covers metric/analysis '
                                 'standardization runs; exactly one of `ref_term_id`/`ref_metric_id`/`ref_analysis_id` '
                                 'is set per row. `bind_reference_metrics.py` on a reference-bound metric (#207); '
                                 "every other metric keeps `metric_source = 'human'`. named commercial system(s) a "
                                 "pack's vocabulary was authored against (#210). Descriptive only; does not affect "
                                 'linker matching. `bind_reference_analyses.py` when an existing Job 3a fact matches a '
                                 "standardized reference analysis (#207). Tagging never changes the fact's own "
                                 '`is_reviewed`/`active_flag`. a metric spanning exactly one CONFIRMED '
                                 '`table_relationship_metadata` join. Both nullable; NULL means the ordinary '
                                 "single-table metric this schema has always supported. A joined metric's "
                                 '`ai_eligible` is forced `FALSE` by both writers (`create_metric()`, '
                                 "`confirm_metric()`) -- execution isn't built yet, only the definition/binding half "
                                 "is. row-less state) | `'llm'` | `'template'`. Controls whether a direct fact match "
                                 'is narrated (via the same checked `adjudicate_fact_answer()` used for the '
                                 'adjudicated band) or returned as its plain stored `fact_text`. Narrowest wins: a '
                                 'table with ANY table-level rows uses only those.'),
 'reference_standardization_log': ('Semantic layer & governance',
                                   'one row per term per standardizer run: before/after content, changes, open issues, '
                                   'method, tokens, cost. Platform-wide (no tenant).'),
 'reference_term_embedding': ('Semantic layer & governance',
                              'cached term vectors per (provider, model, dimensions), with a text hash; '
                              'platform-wide.'),
 'run_metadata': ('Ingestion & runs', 'ingestion runs.'),
 'schema_audit_log': ('Source & schema (discovery)', 'schema-drift history.'),
 'semantic_column_metadata': ('Semantic layer & governance',
                              'business meaning. Human fields (`business_description`, `tags`, …) are frozen once '
                              '`is_reviewed`; system fields (`ai_business_description`, `ai_tags`, with '
                              '`ai_description_source`/`ai_tags_source` = `heuristic`|`llm`) are never frozen. Columns '
                              'also carry `classification` (the enforced access ceiling), `sensitivity_category` '
                              '(informational), `pii_category`, the four independent per-purpose AI approvals '
                              '(`ai_approved_analytics` / `_nl2sql` / `_rag` / `_description_generation`, each with '
                              '`_by`/`_at`), and `low_cardinality_threshold`.'),
 'semantic_table_metadata': ('Semantic layer & governance',
                             'business meaning. Human fields (`business_description`, `tags`, …) are frozen once '
                             '`is_reviewed`; system fields (`ai_business_description`, `ai_tags`, with '
                             '`ai_description_source`/`ai_tags_source` = `heuristic`|`llm`) are never frozen. Columns '
                             'also carry `classification` (the enforced access ceiling), `sensitivity_category` '
                             '(informational), `pii_category`, the four independent per-purpose AI approvals '
                             '(`ai_approved_analytics` / `_nl2sql` / `_rag` / `_description_generation`, each with '
                             '`_by`/`_at`), and `low_cardinality_threshold`.'),
 'table_datamart_mapping': ('Data organization', '**UNUSED.**'),
 'table_metadata': ('Source & schema (discovery)',
                    'one row per table. `table_id = {connection_id}_{table_name}`. Added over time: `layer_id`, '
                    '`classification`, `storage_format`, `target_connection_id`, `asset_type` '
                    '(`SOURCE`|`TRANSFORMED`), `schema_source`, `last_landed_at`, `data_purged_at`, '
                    '`retention_days_override`, `low_cardinality_threshold`, `onboarded_flag` (the human "in scope" '
                    'decision, set via the review template).'),
 'table_relationship_metadata': ('Semantic layer & governance',
                                 'discovered/confirmed joins, keyed by `relationship_key`.'),
 'tenant_metadata': ('Tenant, connection & auth',
                     'the tenant, plus tenant-level defaults and governance switches: `default_target_connection_id`, '
                     '`default_storage_format`, `default_transformation_connection_id`, `default_retention_days`, '
                     '`default_low_cardinality_threshold`, **`llm_mode`** (whether a cloud LLM may be called at all), '
                     '**`sample_data_consent`** (whether real VALUES may be extracted from live data at all — gates '
                     'distinct-value profiling and Analytical Facts), `sql_agent_requires_landed_copy` (Layer 5 runs '
                     'against a landed copy instead of the live source).'),
 'trust_score_config': ('Governed Context & AI (Layers 1–5)',
                        'per-tenant weights for the trust score. `sql_agent_provider_config` — per-tenant '
                        'provider/model/credential for embeddings, suggestion/description LLM calls, and SQL '
                        'generation.')}


# ===================== hand-written content (update when a decision changes it) =====================
# Hand-written content for the technical PDF -- checked against the code and.

STEP_PURPOSE = {
 "round1_governance_policy": ("Stage 1", "Round 1 review: decides which tables are in scope and which columns AI may use (classification, PII, approvals). In LLM mode the approval policy is applied automatically; in human mode a person reviews the workbook."),
 "compile_governed_context": ("Stage 1", "Fuses governance + semantics into the governed context: per table and column, whether AI may use it and for what. Every later AI step reads this, never the raw approvals."),
 "profiling": ("Stage 1", "Profiles every in-scope column (counts, nulls, distinct values, patterns, low-cardinality value lists when sample consent allows)."),
 "measure_joins": ("Stage 1", "Measures every join candidate with plain SQL counts (DECISIONS.md #363): the share of rows that find a match, the cardinality seen in the data, nulls, whether the database enforces it -- then sorts each into confirmed by the database, proposed with evidence, or a question; a confirmed join whose match rate falls is flagged."),
 "consultant_understand": ("Stage 2", "First reads what each source database says about itself (views, comments, constraints, enum values) into source_evidence, then the Magnify Data Consultant forms its business understanding per connection (entities, relationships, key measures, key dimensions) and drafts its questions."),
 "consultant_questions": ("Stage 2", "PAUSES for the business to answer the consultant's questions (page or workbook, with the Query History sheet). On return the answers are applied and the consultant re-reads each connection with them (refine)."),
 "describe_schema": ("Stage 3", "Writes business descriptions and tags for every table and column -- one model call per table, briefed by the journal; failures retried once, then per item."),
 "draft_vocabulary": ("Stage 4", "Drafts the business vocabulary from the consultant's own measures and dimensions (terms, definitions, synonyms, filters, latest-row rules, business conditions), test-runs every formula on the source, then the question rules raise only the real questions."),
 "generate_layers": ("Stage 4", "With data layers (DECISIONS.md #368): the consultant writes the next ready layer's tables from a brief -- the layer's definition, the earlier layers' tables, the signed-off vocabulary and rules, the measured safe joins; each table is checked by code, traced and proved, and runs only after a person approves it on Your Data Layers. Without data layers it does nothing."),
 "vocabulary_signoff": ("Stage 4", "PAUSES until the business signs the vocabulary off (page, workbook or CLI); publishing creates the glossary terms, links, metrics and business rules through the existing functions."),
 "analytical_facts": ("Stage 5", "Computes analytical facts (business breakdowns: counts/sums by a dimension) from the data, checked by a post-check."),
 "round2_glossary_metrics_facts": ("Stage 5", "Round 2 review of what is still pending -- chiefly the analytical facts (the auto-reviewer, briefed, in LLM mode)."),
 "synonym_backfill": ("Stage 6", "Adds everyday synonyms to approved glossary terms that lack them."),
 "facts_deterministic": ("Stage 6", "Computes profile facts and metric-value facts (every confirmed, AI-eligible metric, incl. latest-row-per-key) -- verified numbers for answering."),
 "ai_layer_full": ("Stage 7", "Completes the AI layer: any description still missing, recompiles the governed context, embeddings."),
 "round4_ai_descriptions": ("Stage 7", "Round 4 review of AI-written descriptions (the auto-reviewer, briefed, in LLM mode)."),
 "re_embed": ("Stage 7", "Re-embeds what changed (tables, columns, metrics, glossary) for retrieval."),
 "smoke_test": ("Stage 7", "Asks each connection's own headline questions end to end (retrieval -> context -> answer) and reports answered / declined / failed."),
}

DISCOVERY_FLOW = [
 ("flow_controller.py", "run(tenant, scope='sources')", "Entry point: for every active SOURCE connection of the workspace (scope 'both' also runs transformations and the target sweep).", []),
 ("asset_building.py", "build_source_connection(connection)", "Role-aware front door for one connection: discovery, ingestion, then per table: governed context, profiling, data quality.", []),
 ("metadata_populate.py", "populate_metadata(connection)", "Discovery run for one connection (a run id; then the steps below).", []),
 ("source.py", "read_catalog / discover_tables / discover_columns", "Reads the source catalogue through the engine's query pack (engines/, query_packs/: pre-written read-only SQL per engine, one query per kind for the whole scope, #345): tables, views, columns, type labels, keys. Engines without a pack yet use SQLAlchemy's inspector. open_engine() is the ONE way any module opens a source or target connection -- TLS, login method and timeout applied there (#346); test_connection() answers in plain words.", []),
 ("connections.py", "create_connection / set_credential / test_connection / set_active", "Creates and changes connections -- ADMIN ONLY, enforced in code; secrets encrypted (password / credential_secret), never returned; every action in governance_audit_log and the journal (#346).", []),
 ("metadata.py", "save_table_catalog / save_table_metadata", "What discovery saw (byod_table_catalog) and one row per table (table_metadata; table_id = <connection>_<table>).", ["byod_table_catalog", "table_metadata"]),
 ("metadata.py", "save_column_snapshot / compare_schema / save_schema_audit / apply_schema_changes", "Columns (column_metadata) and schema drift: a snapshot, the comparison with what was known, the audit of every change.", ["column_metadata", "column_metadata_snapshot", "schema_audit_log"]),
 ("semantic.py", "populate_semantic_defaults", "Creates the semantic rows for every table and column with heuristic placeholder descriptions and classifications (replaced later by the consultant's descriptions).", ["semantic_table_metadata", "semantic_column_metadata"]),
 ("relationships.py", "populate_relationships_for_connection", "Discovers relationships (declared foreign keys and inferred joins).", ["table_relationship_metadata"]),
 ("ingestion.py", "run_ingestion (+ purge per retention)", "Lands data into the target layer when the connection is set up for it; purges landed data past its retention.", ["etl_run_logs", "run_metadata"]),
 ("governed_context.py", "compile_table_context / compile_metrics_for_table", "Compiles the governed context per table (AI eligibility of the table and each column) and its metrics.", ["governed_context_table", "governed_context_column"]),
 ("profiling.py", "profile_table_id", "Profiles every column of the table (profiling_attributes say which measures).", ["profiling_results"]),
 ("data_quality.py", "suggest_and_activate_standard_rules / evaluate_dq_rule", "Standard data-quality rules per column and their evaluation.", ["dq_rule", "dq_rule_execution", "dq_result", "dq_issue"]),
]

CONCEPTS = [  # the data and AI terms worth knowing -- what each means, and where this project uses it
 # ---- AI / LLM ----
 ("Large language model (LLM)", "AI", "A model trained on large amounts of text that writes text in response to a prompt. It predicts; it does not know -- so its output is checked.", "The Magnify Data Consultant (understanding, questions), descriptions, the vocabulary draft, reviewers, answering. Configured per workspace (chat_provider_config)."),
 ("Prompt / system prompt", "AI", "The instructions and context sent to the model. The system prompt sets its role and rules; the user prompt carries the task and data.", "Every model call; e.g. the consultant's rules, the describer's role, the briefing at the top of each prompt."),
 ("Token", "AI", "The unit models read and write (roughly 3/4 of a word). Cost and limits are counted in tokens.", "Logged per call in ai_prompt_log; costs reported per stage."),
 ("Context window", "AI", "The maximum number of tokens a model can take in one call (prompt + answer).", "Why the consultant gets a bounded 'dossier' and wide tables are described in chunks of 40 columns."),
 ("Temperature / reasoning effort", "AI", "Temperature controls randomness (0 = most repeatable). Reasoning effort controls how much the model 'thinks' before answering.", "Temperature 0 for consultant/vocabulary calls; reasoning effort set per workspace."),
 ("Structured output (JSON)", "AI", "Asking the model to answer in a fixed machine-readable format instead of free text.", "Every model answer in this project is JSON, parsed and validated by code."),
 ("Hallucination", "AI", "The model stating something plausible but false -- e.g. a column that does not exist.", "Guarded against everywhere: code validates every table/column the model names; formulas are test-run."),
 ("Grounding", "AI", "Giving the model real evidence (data, documentation) so its answer is based on facts, not memory.", "The dossier, source evidence, the business's answers, profiles and the journal briefing."),
 ("Embedding", "AI", "A list of numbers representing the meaning of a text; similar meanings get similar numbers.", "Tables, columns, metrics and glossary terms are embedded (update_ai_layer, run_embeddings)."),
 ("Vector database / vector search (pgvector)", "AI", "Storing embeddings and finding the closest ones to a question (by cosine similarity).", "PostgreSQL with pgvector; Layer 3 retrieval finds the relevant context for a question."),
 ("RAG -- retrieval-augmented generation", "AI", "Answering by first RETRIEVING relevant information, then giving it to the model to GENERATE the answer.", "Ask MagnifyData: Layer 3 retrieves, Layer 4 assembles, Layer 5 answers."),
 ("Text-to-SQL / NL2SQL", "AI", "Turning a natural-language question into a SQL query.", "Layer 5's SQL agent (when the policy allows querying data); its SQL is validated before it runs."),
 ("AI agent", "AI", "A model that takes steps (e.g. writes SQL, runs it, reads the result) towards a goal, with tools.", "The SQL agent in Layer 5; the consultant is a single-step 'analyst' rather than a free agent."),
 ("LLM-as-judge", "AI", "Using a model to review/approve another output, with stated reasons.", "The auto-reviewer of glossary links, facts and descriptions (auto_review_template.py)."),
 ("Human-in-the-loop", "AI", "People confirm, correct or reject what AI proposes before it is used.", "Review rounds, the consultant's questions, the vocabulary sign-off -- the run pauses for people."),
 ("Evaluation set / golden questions", "AI", "Questions with known correct answers used to measure an AI system objectively.", "golden_questions.json; the baseline after the clean re-run (Block 6)."),
 ("Prompt injection", "AI", "Text inside data that tries to give the model new instructions.", "Data and evidence are passed as data, never as instructions; outputs are validated by code."),
 # ---- data management ----
 ("Metadata", "Data", "Data about data: table and column names, types, keys, descriptions, owners.", "The whole metadata store (table_metadata, column_metadata, semantic_*)."),
 ("Data catalog", "Data", "An inventory of the data assets with their metadata, searchable by people.", "The Data Catalog pages in the UI."),
 ("Schema / schema drift", "Data", "The structure of a database; drift = it changed (columns added, removed, retyped).", "Discovery snapshots and compares the schema each run (schema_audit_log)."),
 ("Primary key / foreign key / relationship", "Data", "A primary key identifies a row; a foreign key points to another table's key -- that is how tables join.", "Discovered relationships (table_relationship_metadata); lookup tables recognised from them."),
 ("Data profiling", "Data", "Measuring each column: counts, nulls, distinct values, patterns, ranges.", "profiling.py (profiling_results); feeds descriptions, facts and checks."),
 ("Cardinality", "Data", "How many distinct values a column has (low = good for grouping, e.g. status; high = identifiers).", "Profiling; the 'not a grouping' check; low-cardinality value lists."),
 ("Data quality (DQ) rules", "Data", "Checks a column must pass (not null, in a list, in a range).", "data_quality.py (dq_rule, dq_result)."),
 ("Data governance", "Data", "The rules on who may use which data for what, and how it is protected.", "Round 1 review, AI approvals per column, governance.py."),
 ("PII -- personally identifiable information", "Data", "Data that identifies a person (name, email, phone, ID numbers).", "Classified per column; refused for AI use unless approved (e.g. the 3 refused 'Records' metrics)."),
 ("Data classification", "Data", "Labelling data by sensitivity (public, internal, sensitive, PII).", "semantic_column_metadata / table_metadata classification."),
 ("Consent / least privilege", "Data", "Use only the data you are allowed to, for the purpose allowed.", "llm_mode and sample_data_consent per workspace; per-column AI approvals."),
 ("Encryption at rest", "Data", "Stored secrets are encrypted so a database copy does not reveal them.", "Connection passwords (Fernet, 'enc::' prefix)."),
 ("Data lineage", "Data", "Where data came from and how it was transformed on the way.", "Transformations and layers (source -> landed -> transformed)."),
 ("ETL / ELT / ingestion", "Data", "Extract, transform, load -- moving data from sources into a store (ELT loads first, transforms inside).", "ingestion.py, transformation.py, flow_controller.py."),
 ("Medallion architecture (bronze / silver / gold)", "Data", "Layers of increasingly refined data: raw, cleaned, business-ready.", "data_layer (tenant-defined layers)."),
 ("Data lakehouse / Apache Iceberg", "Data", "Analytical storage on files with table features (schemas, versions); Iceberg is an open table format.", "Landing format option (switch_to_iceberg.py, storage_format)."),
 # ---- semantic / analytics ----
 ("Semantic layer", "Analytics", "A business-friendly layer over the raw tables: names, meanings, measures and how to compute them.", "semantic_* tables, the signed-off vocabulary, metrics."),
 ("Business glossary", "Analytics", "The agreed business terms with definitions and synonyms.", "business_glossary; the vocabulary sign-off publishes it."),
 ("Ontology / taxonomy", "Analytics", "A structured map of business concepts and how they relate (entities, relationships).", "The consultant's understanding: entities and relationships per connection."),
 ("Measure / dimension / fact (dimensional modelling)", "Analytics", "A measure is a number to aggregate (revenue); a dimension slices it (by region); a fact is a recorded event or value.", "The vocabulary's measures and dimensions; the facts layer."),
 ("Metric (KPI)", "Analytics", "A named, governed measure with an exact definition and formula (e.g. Active Employee Count).", "metric_metadata, published from the vocabulary; computed as metric facts."),
 ("Aggregation", "Analytics", "Combining rows into one number: SUM, AVG, COUNT, COUNT DISTINCT, MIN, MAX.", "Every measure's aggregation; the metric formulas."),
 ("Lookup / master data", "Analytics", "Reference tables listing the members of something (products, stores, countries) that others point to.", "Recognised from relationships -- a lookup's one-value-per-row is a grouping (#285)."),
 ("History table / slowly changing data", "Analytics", "Tables keeping every version over time (pay history, department assignments).", "'Latest row per key' measures (window functions) for the current value."),
 ("Window function", "Analytics", "SQL that computes over related rows without collapsing them, e.g. ROW_NUMBER() per employee by date.", "Latest-per-key metrics (vocabulary.py, facts_layer.py)."),
 ("Pre-computed facts vs live queries", "Analytics", "Answer from verified, pre-computed numbers (fast, safe, consistent) or query the data live (flexible).", "facts_only / facts_first answer policy; the facts layer."),
 # ---- engineering terms you will meet ----
 ("SQL injection / parameter binding", "Engineering", "Malicious text altering a query; prevented by passing values separately from the SQL ('bound parameters').", "Every test-run and metric query binds values; identifiers quoted."),
 ("Abstract syntax tree (AST) for SQL", "Engineering", "Building or checking SQL as a parsed structure instead of joining strings.", "facts_layer.py (sqlglot) and the shared SQL validator."),
 ("Idempotency", "Engineering", "Running something twice has the same effect as once -- safe to re-run.", "Every pipeline step; backfills; the journal; 'never ask twice'."),
 ("Hashing for change detection", "Engineering", "A fingerprint of content; if it changes, redo the work, else reuse.", "Consultant dossier hash, embedding source hash, question fingerprints."),
 ("Audit trail / append-only log", "Engineering", "A record that is only ever added to, never edited -- who did what, when.", "engagement_journal (append-only), governance_audit_log, ai_prompt_log."),
 ("Pipeline / orchestration / checkpoint", "Engineering", "A sequence of steps run in order, with saved progress so it can stop and resume.", "run_implementation.ps1 / implementation_runner.py; -StopAfter, -ResetStep."),
]

AREA_ORDER = ["Tenant, connection & auth", "Source & schema (discovery)", "Data organization", "Ingestion & runs",
              "Profiling & data quality", "Semantic layer & governance", "Governed Context & AI (Layers 1–5)", "Facts Layer",
              "Transformation", "Implementation runner (#192)", "RAG / knowledge / feedback"]
EXTRA_AREA = {  # tables lists under a heading this parser does not catch, or added after it
 "profiling_attributes": "Profiling & data quality", "profiling_results": "Profiling & data quality", "dq_rule": "Profiling & data quality",
 "dq_rule_execution": "Profiling & data quality", "dq_result": "Profiling & data quality", "dq_issue": "Profiling & data quality",
 "dq_remediation": "Profiling & data quality",
 "embedding_provider_config": "Governed Context & AI (Layers 1–5)", "chat_provider_config": "Governed Context & AI (Layers 1–5)",
 "sql_agent_provider_config": "Governed Context & AI (Layers 1–5)",
 "business_rule_metadata": "Semantic layer & governance", "business_rule_execution": "Semantic layer & governance",
 "connection_glossary_pack": "Semantic layer & governance", "table_glossary_pack": "Semantic layer & governance",
 "reference_metric": "Semantic layer & governance", "reference_analysis": "Semantic layer & governance",
 "transformation_metadata": "Transformation", "transformation_ddl": "Transformation", "transformation_run": "Transformation",
 "consultant_business_model": "Consultant, evidence & vocabulary (Phase 2)", "consultant_question": "Consultant, evidence & vocabulary (Phase 2)",
 "source_evidence": "Consultant, evidence & vocabulary (Phase 2)", "vocabulary_draft": "Consultant, evidence & vocabulary (Phase 2)",
 "engagement_journal": "Consultant, evidence & vocabulary (Phase 2)",
}
EXTRA_PURPOSE = {
 "profiling_results": "One row per profiled column and measure (counts, nulls, distinct values, patterns, value lists) for each profiling run.",
 "dq_rule": "Data-quality rules per table/column (standard rules suggested and activated by data_quality.py, or defined by people).",
 "dq_rule_execution": "Each evaluation run of a data-quality rule.",
 "dq_result": "The outcome of a rule evaluation (pass/fail, counts).",
 "dq_issue": "A data-quality problem found by a rule, tracked until resolved.",
 "dq_remediation": "Actions taken to resolve a data-quality issue.",
 "embedding_provider_config": "The workspace's embedding model and credentials (encrypted).",
 "chat_provider_config": "The workspace's chat model (e.g. gpt-6-luna), endpoint, credentials (encrypted) and settings.",
 "sql_agent_provider_config": "The model and settings used by Layer 5's SQL agent.",
 "business_rule_metadata": "Business rules / conditions on a table (structured conditions), e.g. 'Active Employee' -- published by the vocabulary sign-off.",
 "business_rule_execution": "Each evaluation of a business rule against the data.",
 "connection_glossary_pack": "Which pre-built reference packs apply to a connection.",
 "table_glossary_pack": "Which pre-built reference packs apply to a table.",
 "reference_metric": "Pre-built metrics of the reference packs (dictionary).",
 "reference_analysis": "Pre-built analyses of the reference packs (dictionary).",
 "transformation_metadata": "Defined transformations (source -> target layer).",
 "transformation_ddl": "The DDL generated for a transformation's target.",
 "transformation_run": "Each run of a transformation.",
 "consultant_business_model": "Each run of the Magnify Data Consultant per connection: the business understanding (entities, relationships, key measures and dimensions, headline questions, uncertainties), its pass (understand / second look / refine), the dossier hash, the answers it used, validation results, tokens and cost.",
 "consultant_question": "Every question for the business -- the consultant's and the vocabulary's: topic, subject, options, best guess, impact, rank, evidence fingerprint, status (open / answered / assumed / dismissed), the answer, who and when.",
 "source_evidence": "What the source databases say about themselves (view definitions, comments, constraints, enum values) and the query history the business provided (provided_by set) -- evidence for the consultant.",
 "vocabulary_draft": "The business vocabulary draft per connection: each measure, dimension and business condition with term, definition, synonyms, filters, latest-row rule, pack term, test-run result, flags, the business's decision and what it was published as.",
 "engagement_journal": "The implementation's permanent, append-only diary: outcomes with numbers, decisions, answers, rejections with reasons, problems, resets -- read back as briefings.",
 "profiling_attributes": "The catalogue of profiling measures (seeded by sql/schema.sql) that profiling.py computes.",
}
DYNAMIC_WRITERS = {
 "reference_term_embedding": {"link_reference_glossary.py": {"ops": ["insert"], "cols": []}},
 "glossary_term_embedding": {"link_reference_glossary.py": {"ops": ["insert"], "cols": []}},
 "profiling_attributes": {"sql/schema.sql (seed rows)": {"ops": ["insert"], "cols": []}},
}

KNOWN_COLUMNS = {
 "answer_policy": "How questions are answered: facts_only (only verified facts) or facts_first (facts, else query the data).",
 "sample_data_consent": "Whether real values may leave the database (gates value profiling, analytical facts, samples to models).",
 "llm_mode": "Whether a cloud model may be called at all for this workspace.",
 "sql_agent_requires_landed_copy": "Layer 5 runs its SQL against a landed copy instead of the live source.",
 "connection_role": "SOURCE (read from) or TARGET (landed into).",
 "aggregation": "How the measure aggregates: sum, avg, count, count_distinct, min, max.",
 "authored_content": "Content written for the reference pack (definitions, phrasings).",
 "standard_issues": "Issues found while standardizing the reference content.",
 "secret_reference": "Reference to a secret held outside the database.",
 "source_schema": "The schema of the table in the source database.",
 "primary_key_columns": "The table's primary-key columns.",
 "watermark_column": "Column used for incremental loads (newer than the last watermark).",
 "partition_column": "Column used to partition landed data.",
 "load_frequency": "How often the table is landed.",
 "latest_per": "Only the latest row per key counts: {key, order_by} (window function).",
 "evidence_key": "Fingerprint of the issue and its evidence -- never ask the same question twice.",
 "impact": "high = pauses the run; low = proceeds on the best guess as assumed.",
 "best_guess": "The pre-selected option.",
 "provided_by": "Who provided it (NULL = read from the source database).",
 "draft_ref": "The vocabulary item (or 'answer:<question>') the question is about.",
 "published_ref": "What the item was published as: glossary_id, mapping_id, metric_id, rule_id.",
 "original_text": "The term/definition/synonyms before the business edited them.",
 "check_sql": "The SQL that test-ran the item on the source.",
 "check_result": "The test-run's result (value, rows used).",
 "flags": "Warnings for the business (definition_mismatch, not_a_grouping, single_value).",
 "onboarded_flag": "The human 'in scope' decision for the table.",
 "dossier_hash": "Hash of the consultant's input -- an unchanged dossier reuses the understanding.",
 "answers_used": "The business answers this understanding took into account.",
 "business_model": "The consultant's structured understanding (JSON).",
 "validation": "What validation dropped or repaired in the model's answer.",
 "pass": "understand / second_look / refine.",
}


def column_purpose(col, typ):
    c = col.lower()
    if c in KNOWN_COLUMNS:
        return KNOWN_COLUMNS[c]
    h = c.replace("_", " ")
    def ends(*x): return any(c.endswith(e) for e in x)
    rules = [
        (c == "tenant_id", "The workspace (tenant) the row belongs to."),
        (c == "connection_id", "The connection the row belongs to."),
        (c == "table_id", "The table (table_metadata.table_id = <connection>_<table>)."),
        (c == "column_name", "The column within the table."),
        (c == "run_id", "The run that produced the row."),
        (ends("_id"), f"Identifier ({c[:-3].replace('_', ' ')})."),
        (c in ("created_at", "recorded_at"), "When the row was created."),
        (c in ("updated_at", "modified_at", "last_updated"), "When the row was last changed."),
        (ends("_at"), f"Timestamp: {c[:-3].replace('_', ' ')}."),
        (c in ("active_flag", "is_active"), "Whether the row is active (inactive rows are kept but not used)."),
        (c == "is_reviewed", "Whether a person (or the auto-reviewer) has reviewed it."),
        (ends("_by"), f"Who {c[:-3].replace('_', ' ')} it."),
        (c.startswith("is_") or ends("_flag"), f"Flag: {h.replace('is ', '').replace(' flag', '')}."),
        (ends("_enabled", "_allowed"), f"Setting: whether {h} is on."),
        (c in ("tokens", "total_tokens"), "Model tokens used."),
        (c in ("cost_usd", "cost"), "Model cost in USD."),
        (ends("_count") or c.startswith("n_"), f"Count: {h.replace(' count', '').replace('n ', '', 1)}."),
        (c == "status" or ends("_status"), f"Lifecycle status: {h}."),
        (c in ("details", "context_manifest", "metadata", "config", "options", "payload", "result", "filters") or ends("_json", "_config"), f"Structured value (JSON): {h}."),
        (ends("_hash"), "Hash used to detect change (redo only what changed)."),
        (c.startswith("embedding_"), f"Embedding: {h.replace('embedding ', '')} (pgvector / provider details)."),
        (c == "embedding", "The vector embedding (pgvector)."),
        (c in ("name", "term", "metric_name", "rule_name", "table_name", "label") or ends("_name"), f"Name ({h})."),
        (c in ("description", "definition", "business_description", "ai_business_description") or ends("_description", "_definition"), f"Description / definition ({h})."),
        (c in ("synonyms", "tags", "ai_tags") or ends("_tags", "_synonyms"), f"Synonyms / tags ({h})."),
        (ends("_type") or c in ("type", "kind", "data_kind"), f"Kind / type ({h})."),
        (ends("_date", "_time") or c == "dateandtime", f"Date / time ({h})."),
        (ends("_text") or c in ("summary", "reason", "notes", "comment", "comments", "message", "line", "question", "answer", "why", "error", "error_message", "source_comment"), f"Text ({h})."),
        (ends("_sql") or c in ("sql", "sql_expression", "expression"), "SQL text / expression."),
        (ends("_path", "_url"), f"Location ({h})."),
        (c in ("priority", "rank", "score", "confidence", "weight", "sequence", "ordinal_position"), f"Number for ordering or trust ({h})."),
        (ends("_days", "_seconds", "_hours", "_threshold", "_limit"), f"Numeric setting ({h})."),
        (c == "level", "Severity level of the line (INFO, WARN, ERROR, ACTION)."),
        (c in ("value", "value_text", "raw_value", "default_value"), f"Stored value ({h})."),
        (c in ("version",) or ends("_version"), f"Version ({h})."),
        (c in ("model", "provider", "endpoint", "reasoning_effort"), f"Model setting ({h})."),
        (c in ("host", "port", "database", "username", "password", "schema", "driver", "warehouse", "account", "target_db"), f"Connection setting ({h})."),
        (c in ("email",), "E-mail address."),
        (c in ("nullable",), "Whether the column accepts NULL."),
        (c in ("classification",), "Data classification (e.g. PII, sensitive, public)."),
        (ends("storage_format"), "Storage format for landed data."),
        (c in ("business_domain", "owner", "data_owner", "data_steward"), f"Ownership / domain ({h})."),
        (c in ("source", "unit_of_measure", "applies_to"), f"{h.capitalize()}."),
    ]
    for cond, text in rules:
        if cond:
            return text + " (by naming convention)"
    return ""


REVIEW_STEP_WRITES = {  # what applying each pause/review step changes (through semantic/metrics/facts/signoff functions)
 "round1_governance_policy": ["table_metadata", "semantic_column_metadata", "semantic_table_metadata", "governance_audit_log"],
 "consultant_questions": ["consultant_question", "consultant_business_model", "source_evidence"],
 "vocabulary_signoff": ["vocabulary_draft", "business_glossary", "glossary_term_mapping", "metric_metadata", "business_rule_metadata"],
 "round2_glossary_metrics_facts": ["intelligence_fact", "business_glossary", "glossary_term_mapping", "metric_metadata", "business_rule_metadata"],
 "round4_ai_descriptions": ["semantic_table_metadata", "semantic_column_metadata"],
}


C = sys.modules[__name__]

# ===================== extraction =====================
def extract(PROJ, UI):
    """Read the CURRENT code: schema.sql, every .py (and the UI, if found), the runner's step list."""

    # ---------- schema ----------
    schema = open(f"{PROJ}/sql/schema.sql", encoding="utf-8").read()
    tables = {}
    order = []
    lines = schema.split("\n")
    i = 0
    pending_comment = []
    while i < len(lines):
        l = lines[i]
        m = re.match(r"\s*CREATE TABLE IF NOT EXISTS (\w+)\s*\(", l)
        if m:
            t = m.group(1); order.append(t)
            tables[t] = {"name": t, "comment": " ".join(c.strip("- ").strip() for c in pending_comment).strip(), "columns": {}, "col_order": []}
            pending_comment = []
            i += 1
            while i < len(lines) and not re.match(r"^\s*\)\s*;", lines[i]):
                cl = lines[i]
                cm = re.match(r"\s{2,}(\w+)\s+([A-Z][A-Z0-9_ ()\[\],]*?)(?:\s|,|$)(.*)", cl)
                if cm and cm.group(1).upper() not in ("PRIMARY", "UNIQUE", "CONSTRAINT", "FOREIGN", "CHECK", "EXCLUDE"):
                    col = cm.group(1)
                    typ = cm.group(2).strip().rstrip(",")
                    comment = cl.split("--", 1)[1].strip() if "--" in cl else ""
                    # a comment may continue on following comment-only lines
                    j = i + 1
                    while comment and j < len(lines) and re.match(r"^\s+--", lines[j]):
                        comment += " " + lines[j].strip()[2:].strip(); j += 1
                    tables[t]["columns"][col] = {"type": typ.split(" ")[0], "comment": comment}
                    tables[t]["col_order"].append(col)
                i += 1
            continue
        if l.strip().startswith("--"):
            pending_comment.append(l.strip())
        elif l.strip() == "":
            pass
        else:
            pending_comment = []
        am = re.match(r"\s*ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)\s+([A-Za-z0-9_()\[\], ]+?)(?:\s+(?:NOT NULL|DEFAULT|REFERENCES|CHECK|UNIQUE)[^;]*)?;\s*(?:--\s*(.*))?$", l)
        if am and am.group(1) in tables:
            t, col = am.group(1), am.group(2)
            if col not in tables[t]["columns"]:
                tables[t]["columns"][col] = {"type": am.group(3).strip().split(" ")[0], "comment": (am.group(4) or "").strip()}
                tables[t]["col_order"].append(col)
            elif am.group(4) and not tables[t]["columns"][col]["comment"]:
                tables[t]["columns"][col]["comment"] = am.group(4).strip()
        i += 1

    # ---------- table areas and purposes (a snapshot, so this tool does not depend on that file)
    md_area = {t: v[0] for t, v in MD_TABLES.items()}
    md_purpose = {t: v[1] for t, v in MD_TABLES.items()}

    # ---------- python modules ----------
    def module_files():
        fs = sorted(glob.glob(f"{PROJ}/*.py"))
        if UI:
            fs += [f for f in (f"{UI}/app.py", f"{UI}/auth.py") if os.path.exists(f)]
        return [f for f in fs if not os.path.basename(f).startswith("_t")]

    def strings_of(tree):
        out = []
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                out.append((n.lineno, n.value))
            elif isinstance(n, ast.JoinedStr):
                out.append((n.lineno, "".join(v.value if isinstance(v, ast.Constant) else " {x} " for v in n.values)))
        return out

    writes = {}   # table -> {file: {"ops": set, "cols": set}}
    reads = {}    # table -> set(files)
    mods = {}
    known = set(tables)
    for f in module_files():
        name = ("ui/" if UI and f.startswith(UI) else "") + os.path.basename(f)
        src = open(f, encoding="utf-8").read()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        doc = ast.get_docstring(tree) or ""
        mods[name] = {"doc": doc, "lines": src.count("\n")}
        for ln, sv in strings_of(tree):
            s1 = " ".join(sv.split())
            for m in re.finditer(r"INSERT INTO (\w+)\s*\(([^)]*)\)", s1, re.I):
                t = m.group(1)
                if t in known:
                    w = writes.setdefault(t, {}).setdefault(name, {"ops": set(), "cols": set()})
                    w["ops"].add("insert"); w["cols"].update(c.strip() for c in m.group(2).split(",") if re.match(r"^\w+$", c.strip()))
            for m in re.finditer(r"UPDATE (\w+)\s+SET\s+(.*?)(?:\s+WHERE\b|\s+FROM\b|\s+RETURNING\b|$)", s1, re.I):
                t = m.group(1)
                if t in known:
                    w = writes.setdefault(t, {}).setdefault(name, {"ops": set(), "cols": set()})
                    w["ops"].add("update"); w["cols"].update(re.findall(r"(?:^|,)\s*(\w+)\s*=", m.group(2)))
            for m in re.finditer(r"DO UPDATE SET\s+(.*?)(?:\s+WHERE\b|\s+RETURNING\b|$)", s1, re.I):
                tm = re.search(r"INSERT INTO (\w+)", s1, re.I)
                if tm and tm.group(1) in known:
                    w = writes.setdefault(tm.group(1), {}).setdefault(name, {"ops": set(), "cols": set()})
                    w["cols"].update(re.findall(r"(?:^|,)\s*(\w+)\s*=", m.group(1)))
            for m in re.finditer(r"DELETE FROM (\w+)", s1, re.I):
                if m.group(1) in known:
                    writes.setdefault(m.group(1), {}).setdefault(name, {"ops": set(), "cols": set()})["ops"].add("delete")
            for m in re.finditer(r"\b(?:FROM|JOIN)\s+(\w+)", s1, re.I):
                if m.group(1) in known and re.search(r"\bSELECT\b", s1, re.I):
                    reads.setdefault(m.group(1), set()).add(name)

    # ---------- the implementation runner's steps ----------
    import implementation_runner as ir
    steps = []
    for s in ir.STEPS:
        if isinstance(s, ir.ScriptStep):
            steps.append({"id": s.step_id, "kind": "script", "commands": [c[0] for c in s.commands],
                          "args": [" ".join(c[1:]).replace("{tenant_id}", "<tenant>") for c in s.commands],
                          "post_check": s.post_check[0] if getattr(s, "post_check", None) else None})
        else:
            steps.append({"id": s.step_id, "kind": "review", "workbook": s.workbook_name,
                          "flags": [k for k in ("clarifications", "consultant_questions", "vocabulary_signoff") if getattr(s, k, False)]})

    return {"tables": tables, "order": order, "md_purpose": md_purpose, "md_area": md_area,
            "writes": {t: {f: {"ops": sorted(v["ops"]), "cols": sorted(v["cols"])} for f, v in fs.items()} for t, fs in writes.items()},
            "reads": {t: sorted(v) for t, v in reads.items()}, "mods": mods, "steps": steps}


# ===================== the PDF =====================
def build(F, OUT):
    """Write the PDF from the extracted facts and the curated content."""
    FN, FB, FC, FCB = _fonts()
    NAVY = colors.HexColor("#1f3a5f"); LIGHT = colors.HexColor("#eef3f8"); GRID = colors.HexColor("#c5d0dc"); ACC = colors.HexColor("#2b6cb0")

    S = {
     "title": ParagraphStyle("title", fontName=FB, fontSize=26, leading=32, textColor=NAVY, spaceAfter=10),
     "sub": ParagraphStyle("sub", fontName=FN, fontSize=12, leading=17, textColor=colors.HexColor("#4a5568")),
     "h1": ParagraphStyle("h1", fontName=FB, fontSize=17, leading=22, textColor=NAVY, spaceBefore=6, spaceAfter=8),
     "h2": ParagraphStyle("h2", fontName=FB, fontSize=12.5, leading=16, textColor=NAVY, spaceBefore=10, spaceAfter=4),
     "h3": ParagraphStyle("h3", fontName=FB, fontSize=10.5, leading=14, textColor=ACC, spaceBefore=8, spaceAfter=2),
     "body": ParagraphStyle("body", fontName=FN, fontSize=9, leading=12.5, spaceAfter=4),
     "small": ParagraphStyle("small", fontName=FN, fontSize=8, leading=10.5, textColor=colors.HexColor("#4a5568")),
     "cell": ParagraphStyle("cell", fontName=FC, fontSize=7.4, leading=9.2),
     "cellb": ParagraphStyle("cellb", fontName=FCB, fontSize=7.4, leading=9.2),
     "head": ParagraphStyle("head", fontName=FCB, fontSize=7.6, leading=9.4, textColor=colors.white),
     "toc1": ParagraphStyle("toc1", fontName=FB, fontSize=10, leading=14, leftIndent=0),
     "toc2": ParagraphStyle("toc2", fontName=FN, fontSize=8.5, leading=11, leftIndent=14),
    }

    def e(t): return html.escape(_safe(str(t if t is not None else "")))
    def P(t, st="cell"): return Paragraph(t, S[st])
    def code(t): return f'<font name="{FC}" color="#1a365d">{e(t)}</font>'

    class Doc(BaseDocTemplate):
        def afterFlowable(self, f):
            if isinstance(f, Paragraph) and f.style.name in ("h1", "h2"):
                lvl = 0 if f.style.name == "h1" else 1
                key = "k%d" % id(f)
                self.canv.bookmarkPage(key)
                self.canv.addOutlineEntry(f.getPlainText(), key, lvl, closed=lvl > 0)
                self.notify("TOCEntry", (lvl, f.getPlainText(), self.page, key))

    def deco(canv, doc):
        canv.saveState(); w, h = landscape(A4)
        canv.setFont(FN, 7.5); canv.setFillColor(colors.HexColor("#718096"))
        canv.drawString(15 * mm, 8 * mm, "MagnifyData BYOD -- technical reference: flows, modules, schema, concepts")
        canv.drawRightString(w - 15 * mm, 8 * mm, f"Page {doc.page}")
        canv.restoreState()

    def table(rows, widths, head=True, zebra=True):
        t = Table(rows, colWidths=widths, repeatRows=1 if head else 0)
        st = [("GRID", (0, 0), (-1, -1), 0.4, GRID), ("VALIGN", (0, 0), (-1, -1), "TOP"),
              ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
              ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]
        if head:
            st.append(("BACKGROUND", (0, 0), (-1, 0), NAVY))
        if zebra:
            for r in range(1, len(rows)):
                if r % 2 == 0:
                    st.append(("BACKGROUND", (0, r), (-1, r), LIGHT))
        t.setStyle(TableStyle(st)); return t

    def first_par(doc, n=520):
        d = re.sub(r"^[\w./-]+\.py\s*\n=+\s*\n", "", doc.strip())
        d = re.sub(r"^\s*[\w./-]+\.py\s*(--|-|:)\s*", "", d)
        p = d.split("\n\n")[0] if d else ""
        p = " ".join(p.split()).replace("**", "").replace("`", "")
        return (p[:n] + " ...") if len(p) > n else p

    W, H = landscape(A4)
    doc = Doc(OUT, pagesize=landscape(A4),
              leftMargin=14 * mm, rightMargin=14 * mm, topMargin=12 * mm, bottomMargin=14 * mm,
              title="MagnifyData BYOD -- Technical Reference", author="MagnifyData")
    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="f")
    doc.addPageTemplates([PageTemplate(id="p", frames=[frame], onPage=deco)])
    TW = doc.width
    story = []

    # ---------------- title + contents ----------------
    story += [Spacer(1, 30 * mm), Paragraph("MagnifyData BYOD", S["title"]),
              Paragraph("Technical reference -- the two flows, every Python module in sequence, the database schema table by table "
                        "and column by column (which module writes it and why), and the technical concepts used, with where.", S["sub"]),
              Spacer(1, 8 * mm),
              Paragraph(f"Generated from the current source on {datetime.date.today().isoformat()}: "
                        f"{len(F['tables'])} tables, {sum(len(t['columns']) for t in F['tables'].values())} columns, "
                        f"{len(F['mods'])} Python modules, {len(F['steps'])} implementation steps. "
                        "Writers and readers are found by reading every SQL statement in the code; purposes come from the schema's "
                        "own comments, DATABASE.md, the modules' docstrings and DECISIONS.md. A column purpose marked "
                        "'(by naming convention)' is inferred from its name.", S["body"]),
              PageBreak()]
    toc = TableOfContents(); toc.levelStyles = [S["toc1"], S["toc2"]]
    story += [Paragraph("Contents", ParagraphStyle("ct", parent=S["h1"])), toc, PageBreak()]

    # ---------------- 1. overview ----------------
    story.append(Paragraph("1. How the platform fits together", S["h1"]))
    story.append(Paragraph(
        "An implementation for a workspace runs in two flows. <b>Flow A -- the flow controller</b> (<i>flow_controller.py</i>) "
        "discovers each source database: tables, columns, relationships, schema drift, landing, the governed context, profiling and "
        "data quality. It makes no model calls. <b>Flow B -- the implementation run</b> (<i>run_implementation.ps1</i> in PowerShell, "
        "or the Run Implementation page through <i>implementation_runner.py</i>; both run the SAME step list) builds the "
        "understanding on top: governance, the Magnify Data Consultant, descriptions, the business vocabulary and its sign-off, "
        "facts, the AI layer and a smoke test -- pausing where people must decide. Answering (Ask) then uses Layers 3-5 over the "
        "governed context, the signed-off vocabulary and the facts.", S["body"]))
    flow_rows = [[P("#", "head"), P("Stage", "head"), P("What happens", "head"), P("Main modules", "head")]]
    for i, (st, what, mods) in enumerate([
        ("Flow A", "Discovery & asset building per source connection", "flow_controller.py -> asset_building.py -> metadata_populate.py, source.py, metadata.py, semantic.py, relationships.py, ingestion.py, governed_context.py, profiling.py, data_quality.py"),
        ("Stage 1", "Governance (Round 1), governed context, profiling", "review_template.py / auto_review_template.py, apply_governance_policy.py, update_ai_layer.py --compile-only, profiling.py"),
        ("Stage 2", "Evidence + consultant understanding + business questions", "source_evidence.py, consultant.py, question workbook"),
        ("Stage 3", "Descriptions for every table and column", "update_ai_layer.py, table_describer.py, description_generation.py"),
        ("Stage 4", "Business vocabulary: draft, questions, sign-off, publish", "vocabulary.py, question_rules.py, signoff.py"),
        ("Stage 5-6", "Facts (analytical, profile, metric values) and reviews", "facts_layer.py, check_facts_produced.py, review rounds, backfill_glossary_synonyms.py"),
        ("Stage 7", "AI layer, embeddings, smoke test", "update_ai_layer.py, smoke_test.py, layer3/4/5"),
        ("Ask", "Answering a business question", "layer3_retrieval.py -> layer4_assembly.py -> layer5_execution.py (facts first or validated SQL)"),
    ], 1):
        flow_rows.append([P(str(i)), P(f"<b>{st}</b>"), P(e(what)), P(e(mods))])
    story.append(table(flow_rows, [10 * mm, 22 * mm, 95 * mm, TW - 127 * mm]))
    story.append(PageBreak())

    # ---------------- 2. Flow A ----------------
    story.append(Paragraph("2. Flow A -- the flow controller (discovery & asset building)", S["h1"]))
    story.append(Paragraph("Command: " + code("docker compose exec app python flow_controller.py --tenant-id <tenant> --scope sources") +
                           ". Failures are logged and the run continues with the next connection/table (never aborts the whole run). "
                           "In sequence:", S["body"]))
    rows = [[P("#", "head"), P("Module", "head"), P("Function", "head"), P("Purpose", "head"), P("Tables written", "head")]]
    for i, (m, fn, p, ts) in enumerate(C.DISCOVERY_FLOW, 1):
        rows.append([P(str(i)), P(f"<b>{e(m)}</b>"), P(code(fn)), P(e(p)), P(", ".join(code(t) for t in ts) or "--")])
    story.append(table(rows, [8 * mm, 38 * mm, 62 * mm, TW - 168 * mm, 60 * mm]))
    story.append(Paragraph("scope 'both' (the default) also runs every active transformation (<i>transformation.py</i>) and the target "
                           "sweep (<i>asset_building.build_target_connection</i>: profiling and data quality over transformed tables).",
                           S["small"]))
    story.append(PageBreak())

    # ---------------- 3. Flow B ----------------
    story.append(Paragraph("3. Flow B -- the implementation run (step by step)", S["h1"]))
    story.append(Paragraph("Command: " + code(".\\scripts\\run_implementation.ps1 -TenantId <tenant> -Actor '<you>' [-StopAfter <step>] [-ResetStep <step>] [-Reason \"...\"]") +
                           " from the backend folder, or the Run Implementation page. Both runners execute the same step list "
                           "(implementation_runner.STEPS; a test fails if they differ). Each step's state is recorded; a run resumes "
                           "where it stopped; a review step pauses for people.", S["body"]))
    writers_by_mod = {}
    for t, ws in F["writes"].items():
        for m in ws:
            writers_by_mod.setdefault(m, set()).add(t)
    rows = [[P("#", "head"), P("Step", "head"), P("Stage", "head"), P("Kind", "head"), P("Runs (in order)", "head"),
             P("Purpose", "head"), P("Tables it writes", "head")]]
    for i, s in enumerate(F["steps"], 1):
        stage, purpose = C.STEP_PURPOSE.get(s["id"], ("", ""))
        if s["kind"] == "script":
            runs = "<br/>".join(f"{code(c)} {e(a)}" for c, a in zip(s["commands"], s["args"]))
            if s.get("post_check"):
                runs += f"<br/><i>post-check:</i> {code(s['post_check'])}"
            ts = sorted(set().union(*[writers_by_mod.get(c, set()) for c in s["commands"]]))
        else:
            runs = "pause for people" + (f" -- workbook {code(s['workbook'])}" if s.get("workbook") else "") + \
                   (" (" + ", ".join(s["flags"]) + ")" if s.get("flags") else "")
            mod = {"vocabulary_signoff": "signoff.py", "consultant_questions": "consultant.py"}.get(s["id"], "review_template.py")
            ts = sorted(C.REVIEW_STEP_WRITES.get(s["id"], writers_by_mod.get(mod, set())))
            runs += f"<br/>applied by {code(mod)}"
        rows.append([P(str(i)), P(f"<b>{e(s['id'])}</b>"), P(e(stage)), P(s["kind"]), P(runs), P(e(purpose)),
                     P(", ".join(code(t) for t in ts) or "--")])
    story.append(table(rows, [7 * mm, 34 * mm, 14 * mm, 12 * mm, 70 * mm, TW - 207 * mm, 70 * mm]))
    story.append(Paragraph("Every step also writes the run log (implementation_run_log), its state (implementation_run_state) and, "
                           "through engagement.py, the engagement journal (engagement_journal) -- what it did, with numbers; model "
                           "calls are logged in ai_prompt_log by chat_llm.py.", S["small"]))
    story.append(PageBreak())

    # ---------------- 4. modules ----------------
    story.append(Paragraph("4. Python modules -- purpose, in flow order", S["h1"]))
    seq = []
    for m, *_ in C.DISCOVERY_FLOW:
        if m not in seq: seq.append(m)
    for s in F["steps"]:
        for c in s.get("commands", []) + ([s["post_check"]] if s.get("post_check") else []):
            if c and c not in seq: seq.append(c)
    for m in ("signoff.py", "review_template.py", "auto_review_template.py", "layer3_retrieval.py", "layer4_assembly.py",
              "layer5_execution.py", "engagement.py", "governance.py", "chat_llm.py", "database.py", "config.py",
              "implementation_runner.py", "implementation_state_cli.py", "restart_implementation.py", "reset_metadata.py"):
        if m in F["mods"] and m not in seq: seq.append(m)
    rest = sorted(m for m in F["mods"] if m not in seq)
    reads_by_mod = {}
    for t, fs in F["reads"].items():
        for m in fs: reads_by_mod.setdefault(m, set()).add(t)
    for title, group in (("4.1 Modules in the flows (in the order they run)", seq), ("4.2 Supporting and other modules (alphabetical)", rest)):
        story.append(Paragraph(title, S["h2"]))
        rows = [[P("#", "head"), P("Module", "head"), P("Purpose (from its own docstring)", "head"), P("Writes", "head"), P("Reads", "head")]]
        for i, m in enumerate(group, 1):
            info = F["mods"].get(m, {"doc": ""})
            rows.append([P(str(i)), P(f"<b>{e(m)}</b>"), P(e(first_par(info["doc"])) or "--"),
                         P(", ".join(code(t) for t in sorted(writers_by_mod.get(m, []))) or "--"),
                         P(", ".join(code(t) for t in sorted(reads_by_mod.get(m, []))[:18]) + (" ..." if len(reads_by_mod.get(m, [])) > 18 else "") or "--")])
        story.append(table(rows, [8 * mm, 42 * mm, TW - 180 * mm, 65 * mm, 65 * mm]))
    story.append(PageBreak())

    # ---------------- 5. schema ----------------
    story.append(Paragraph("5. Database schema -- table by table, column by column", S["h1"]))
    story.append(Paragraph("For every table: its purpose, the modules that write it (insert / update / delete) and read it, then every "
                           "column with its type, purpose and the modules that set it. Grouped by functional area.", S["body"]))
    area_of = {}
    for t in F["order"]:
        area_of[t] = C.EXTRA_AREA.get(t) or F["md_area"].get(t) or "Other"
    areas = C.AREA_ORDER + ["Consultant, evidence & vocabulary (Phase 2)", "Other"]
    for a in areas:
        ts = [t for t in F["order"] if area_of[t] == a]
        if not ts:
            continue
        story.append(Paragraph(f"5.{areas.index(a) + 1} {a}", S["h2"]))
        for t in ts:
            info = F["tables"][t]
            purpose = C.EXTRA_PURPOSE.get(t) or F["md_purpose"].get(t) or info["comment"] or "--"
            purpose = re.sub(r"`([^`]*)`", r"\1", purpose).replace("**", "")
            ws = dict(F["writes"].get(t, {})); ws.update(C.DYNAMIC_WRITERS.get(t, {}))
            wtxt = "; ".join(f"{code(m)} ({'/'.join(v['ops'])})" for m, v in sorted(ws.items())) or \
                   "no code writes it yet (reserved)"
            rtxt = ", ".join(code(m) for m in F["reads"].get(t, [])[:14]) + (" ..." if len(F["reads"].get(t, [])) > 14 else "") or "--"
            head = [Paragraph(f"{code(t)}", S["h3"]),
                    Paragraph(f"<b>Purpose:</b> {e(purpose)}", S["body"]),
                    Paragraph(f"<b>Written by:</b> {wtxt} &nbsp;&nbsp; <b>Read by:</b> {rtxt}", S["small"])]
            rows = [[P("Column", "head"), P("Type", "head"), P("Purpose", "head"), P("Set by", "head")]]
            for col in info["col_order"]:
                c = info["columns"][col]
                purpose_c = c["comment"] or C.column_purpose(col, c["type"]) or "--"
                setters = sorted(m for m, v in ws.items() if col in v.get("cols", []))
                rows.append([P(f"<b>{e(col)}</b>"), P(e(c["type"])), P(e(purpose_c)), P(", ".join(e(m) for m in setters) or "--")])
            story.append(KeepTogether(head + [table(rows, [48 * mm, 26 * mm, TW - 144 * mm, 70 * mm])]) if len(rows) < 14
                         else KeepTogether(head))
            if len(rows) >= 14:
                story.append(table(rows, [48 * mm, 26 * mm, TW - 144 * mm, 70 * mm]))
            story.append(Spacer(1, 3 * mm))
    story.append(PageBreak())

    # ---------------- 6. concepts ----------------
    story.append(Paragraph("6. Data and AI terms used in this project -- what they mean, and where", S["h1"]))
    story.append(Paragraph("The vocabulary of data management and AI that this platform is built on -- the terms to know when "
                           "talking about it with engineers, customers or vendors.", S["body"]))
    for cat, title in (("AI", "6.1 AI and large language models"), ("Data", "6.2 Data management and governance"),
                       ("Analytics", "6.3 Semantic layer and analytics"), ("Engineering", "6.4 Engineering terms you will meet")):
        rows = [[P("Term", "head"), P("What it means", "head"), P("Where this project uses it", "head")]]
        for c, k, m, w in C.CONCEPTS:
            if k == cat:
                rows.append([P(f"<b>{e(c)}</b>"), P(e(m)), P(e(w))])
        story.append(CondPageBreak(45 * mm))  # a heading never stands alone at the bottom of a page
        story.append(Paragraph(title, S["h2"]))
        story.append(table(rows, [62 * mm, TW - 162 * mm, 100 * mm]))

    doc.multiBuild(story)




def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Regenerate the technical reference PDF from the current code (DECISIONS.md #305).")
    p.add_argument("--output", default=os.path.join(BACKEND, "review_workbooks", "MagnifyData_BYOD_Technical_Reference.pdf"))
    p.add_argument("--ui-path", default=os.path.join(BACKEND, "ui"))   # the UI lives in ui
    a = p.parse_args(argv)
    ui = a.ui_path
    F = extract(BACKEND, ui if ui and os.path.exists(os.path.join(ui, "app.py")) else None)
    os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
    build(F, a.output)
    print(f"Wrote {a.output}: {len(F['tables'])} tables, {sum(len(t['columns']) for t in F['tables'].values())} columns, "
          f"{len(F['mods'])} modules" + ("" if ui else " (the UI's modules not included -- pass --ui-path to include them)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
