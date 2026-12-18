-- MagnifyData (open source, Apache-2.0) -- generated from the main app by make_open_source.py. Do not edit.

-- =============================================================================
-- BYOD FRAMEWORK — FINAL METADATA SCHEMA (PostgreSQL DDL)
-- =============================================================================
-- Source of truth: BYOD_Framework_Metadata_Schema.docx (24 tables / 9 areas)
-- Target: PostgreSQL 13+
--
-- Conventions used throughout:
--   STRING (doc)         -> TEXT
--   BOOLEAN (doc)        -> BOOLEAN, DEFAULT FALSE unless noted
--   TIMESTAMP (doc)      -> TIMESTAMPTZ, created_at/updated_at DEFAULT now()
--   INT / BIGINT (doc)   -> INTEGER / BIGINT
--   DOUBLE (doc)         -> DOUBLE PRECISION
--
-- Surrogate keys were added where the source document defines a table with no
-- single-column natural identifier suited to a primary key (e.g. audit/log/
-- snapshot/result tables that are naturally append-only and multi-row per
-- entity). Everywhere else, the natural key named in the document is used
-- as PRIMARY KEY unchanged.
--
-- THIS SCRIPT IS THE SINGLE SOURCE OF TRUTH AND MUST STAY RE-RUNNABLE.
-- It is applied both to brand-new databases and to existing ones being
-- upgraded -- every statement in this file must be safe to execute twice.
-- When you change this file later, follow these rules exactly:
--
--   1. New table            -> CREATE TABLE IF NOT EXISTS (already the norm below).
--   2. New column           -> ALTER TABLE <t> ADD COLUMN IF NOT EXISTS <col> <type> ...;
--                               Place it directly under that table's original
--                               CREATE TABLE block, not at the bottom of the file,
--                               so the table's full current shape stays readable
--                               in one place. A REFERENCES/DEFAULT/CHECK written
--                               inline on the same ADD COLUMN IF NOT EXISTS line
--                               is automatically safe -- if the column already
--                               exists, Postgres skips the whole clause and never
--                               attempts to re-add the constraint.
--   3. New index             -> CREATE INDEX IF NOT EXISTS (already the norm below).
--   4. New trigger           -> DROP TRIGGER IF EXISTS ... ; CREATE TRIGGER ...
--                               (already the norm below).
--   5. New constraint on an  -> Postgres has NO "ADD CONSTRAINT IF NOT EXISTS".
--      EXISTING column          Use the byod_add_constraint_if_missing() helper
--                               defined just below instead of a bare ALTER TABLE
--                               ... ADD CONSTRAINT, e.g.:
--                                 SELECT byod_add_constraint_if_missing(
--                                     'table_metadata', 'table_metadata_load_frequency_check',
--                                     'ALTER TABLE table_metadata ADD CONSTRAINT
--                                      table_metadata_load_frequency_check
--                                      CHECK (load_frequency IN (''daily'',''hourly''))'
--                                 );
--   6. Dropping/renaming a   -> Do not do this silently. Add a clearly labeled
--      column or table          migration block with a comment explaining the
--                               change, since this is destructive and re-running
--                               the file can't undo data loss the way IF NOT
--                               EXISTS additions can be safely skipped.
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- Helper: generic updated_at trigger
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION byod_set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- -----------------------------------------------------------------------------
-- Helper: safely add a table CONSTRAINT only if it doesn't already exist.
-- Postgres supports "ADD COLUMN IF NOT EXISTS" natively but has no equivalent
-- for "ADD CONSTRAINT IF NOT EXISTS" -- this closes that gap so later schema
-- changes (rule 5 above) stay just as re-run-safe as everything else here.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION byod_add_constraint_if_missing(
    p_table_name TEXT,
    p_constraint_name TEXT,
    p_ddl TEXT
) RETURNS VOID AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        WHERE t.relname = p_table_name
          AND c.conname = p_constraint_name
    ) THEN
        EXECUTE p_ddl;
    END IF;
END;
$$ LANGUAGE plpgsql;


-- =============================================================================
-- 1. TENANT & CONNECTION
-- =============================================================================

-- 1.1 tenant_metadata --------------------------------------------------------
CREATE TABLE IF NOT EXISTS tenant_metadata (
    tenant_id       TEXT PRIMARY KEY,
    tenant_name     TEXT NOT NULL,
    description     TEXT,
    active_flag     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 1.1b app_user / auth_config -------------------------------------------------
-- Production Readiness Track PR-1 /: real
-- authentication, replacing the free-text "acting as" identity that had
-- no auth system behind it at all (own admission of
-- this before PR-1). Deployment-level, not per-tenant -- one running
-- BYOD_UI installation shares one auth_config row and one app_user table
-- across all tenants a person can switch between once logged in; tenant
-- SELECTION (which tenant's data you're viewing) remains the separate,
-- pre-existing concept it always was, now gated behind actually being a
-- real logged-in user first.
CREATE TABLE IF NOT EXISTS app_user (
    user_id         TEXT PRIMARY KEY,
    email           TEXT NOT NULL UNIQUE,
    display_name    TEXT,
    password_hash   TEXT,               -- NULL for an SSO-only account (no local password ever set)
    auth_provider   TEXT NOT NULL DEFAULT 'local',   -- 'local' | 'google' | 'microsoft'
    sso_subject_id  TEXT,               -- the provider's stable subject/user ID; NULL for 'local'
    role            TEXT NOT NULL DEFAULT 'analyst', -- deliberately the SAME string space as
                                                       -- data_access_policy.role -- real auth now
                                                       -- populates what was previously a free-typed
                                                       -- role name, no separate RBAC table needed
    active_flag     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at   TIMESTAMPTZ
);
-- (Phase 1 QA): the user's session number. Every session cookie carries the number it was
-- issued with; logging out raises it, so every copy of an earlier cookie stops working.
ALTER TABLE app_user ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 1;
-- (Phase 1 QA): failed password sign-ins, per address (lower case) -- for addresses with no
-- account too, so nothing reveals which exist. 5 within 15 minutes block the address; `blocked` rows record each
-- refused attempt (not counted toward the limit, so a block always ends). Rows older than a day are removed.
CREATE TABLE IF NOT EXISTS login_failure (
    failure_id  BIGSERIAL PRIMARY KEY,
    email_key   TEXT NOT NULL,
    failed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    blocked     BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS ix_login_failure_email_time ON login_failure (email_key, failed_at);

-- (Enterprise table 'auth_config' omitted)
-- 1.2 connection_metadata -----------------------------------------------------
CREATE TABLE IF NOT EXISTS connection_metadata (
    connection_id           TEXT PRIMARY KEY,
    tenant_id               TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_name         TEXT NOT NULL,
    type                    TEXT NOT NULL,      -- Oracle, SQL Server, MySQL, PostgreSQL, SFTP, ...
    host                    TEXT,
    port                    INTEGER,
    database                TEXT,
    schema                  TEXT,
    username                TEXT,
    password                TEXT,               -- plaintext only for dev/local; prefer secret_reference
    authentication_type     TEXT,               -- password, service principal, key, OAuth
    retention_days          INTEGER,            -- connection-tier of the
                                                  -- retention cascade -- see get_effective_retention_days()
                                                  -- in metadata.py for the full table->layer->connection
                                                  -- ->tenant resolution. LOCAL-LANDING ONLY.
    secret_reference        TEXT,
    options                 TEXT,               -- JSON preferred
    connection_id_ingestion TEXT,
    connection_protocol     TEXT,               -- JDBC, SFTP, API, Delta
    target_db               TEXT,
    target_prefix           TEXT,
    target_suffix           TEXT,
    target_path_type        TEXT,               -- abfss, s3, dbfs, local
    target_container        TEXT,
    target_account           TEXT,
    target_bucket           TEXT,
    target_mount             TEXT,
    active_flag             BOOLEAN NOT NULL DEFAULT TRUE,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_connection_metadata_tenant ON connection_metadata (tenant_id);

-- Added after initial release: lets a connection's ingested data be written
-- to a DIFFERENT system than the source -- itself just another
-- connection_metadata row (any type: postgresql, mysql, s3, etc). NULL means
-- "use the file-based target_path_type/target_db/... fields on this same
-- row instead" (the original local/Parquet behavior).
ALTER TABLE connection_metadata
    ADD COLUMN IF NOT EXISTS target_connection_id TEXT REFERENCES connection_metadata (connection_id);

DROP TRIGGER IF EXISTS trg_connection_metadata_updated_at ON connection_metadata;
CREATE TRIGGER trg_connection_metadata_updated_at
    BEFORE UPDATE ON connection_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();


-- =============================================================================
-- 2. SOURCE & SCHEMA
-- =============================================================================

-- 2.1 byod_table_catalog ------------------------------------------------------
CREATE TABLE IF NOT EXISTS byod_table_catalog (
    catalog_id       TEXT PRIMARY KEY,
    tenant_id        TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id    TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    schema_name      TEXT,
    table_name       TEXT NOT NULL,
    onboarded_flag   BOOLEAN NOT NULL DEFAULT FALSE,
    discovered_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (connection_id, schema_name, table_name)
);

CREATE INDEX IF NOT EXISTS ix_byod_table_catalog_tenant ON byod_table_catalog (tenant_id);
CREATE INDEX IF NOT EXISTS ix_byod_table_catalog_connection ON byod_table_catalog (connection_id);

-- 2.2 table_metadata -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS table_metadata (
    table_id                    TEXT PRIMARY KEY,
    tenant_id                   TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id               TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    table_name                  TEXT NOT NULL,
    source_schema               TEXT,
    table_call_name             TEXT,
    target_table_name           TEXT,
    table_type                  TEXT,           -- table, view, query
    source_object_type          TEXT,
    primary_key_columns         TEXT,
    watermark_column            TEXT,
    partition_column            TEXT,
    target_path                 TEXT,
    load_frequency               TEXT,
    active_flag                 BOOLEAN NOT NULL DEFAULT TRUE,
    comments                    TEXT,
    optimize_zorder_by           TEXT,
    repartition_columns          TEXT,
    num_output_files             INTEGER,
    write_mode                   TEXT,          -- append, overwrite, merge
    cache_intermediate           BOOLEAN NOT NULL DEFAULT FALSE,
    target_db                    TEXT,
    onboarded_flag               BOOLEAN NOT NULL DEFAULT FALSE,
    merge_schema                 BOOLEAN NOT NULL DEFAULT TRUE,
    allow_drop_cols              BOOLEAN NOT NULL DEFAULT FALSE,
    allow_rename_cols            BOOLEAN NOT NULL DEFAULT FALSE,
    allow_type_change            BOOLEAN NOT NULL DEFAULT FALSE,
    business_domain               TEXT,
    data_owner                    TEXT,
    data_steward                  TEXT,
    description                   TEXT,
    sensitivity_classification     TEXT,        -- Public, Internal, Confidential, PII
    created_at                    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (connection_id, table_name)
);

CREATE INDEX IF NOT EXISTS ix_table_metadata_tenant ON table_metadata (tenant_id);
CREATE INDEX IF NOT EXISTS ix_table_metadata_connection ON table_metadata (connection_id);

DROP TRIGGER IF EXISTS trg_table_metadata_updated_at ON table_metadata;
CREATE TRIGGER trg_table_metadata_updated_at
    BEFORE UPDATE ON table_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 2.3 column_metadata -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS column_metadata (
    table_id              TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name           TEXT NOT NULL,
    ordinal_position      INTEGER,
    data_type             TEXT,
    target_type           TEXT,
    target_column_name    TEXT,
    nullable              BOOLEAN NOT NULL DEFAULT TRUE,
    is_primary_key        BOOLEAN NOT NULL DEFAULT FALSE,
    default_value         TEXT,
    source_comment        TEXT,
    PRIMARY KEY (table_id, column_name)
);

CREATE INDEX IF NOT EXISTS ix_column_metadata_table ON column_metadata (table_id);

-- 2.4 column_metadata_snapshot ---------------------------------------------------
-- Append-only history: many rows can share the same (table_id, column_name)
-- across different runs, so a surrogate key is used for row identity.
CREATE TABLE IF NOT EXISTS column_metadata_snapshot (
    snapshot_id           BIGSERIAL PRIMARY KEY,
    table_id              TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name           TEXT NOT NULL,
    ordinal_position      INTEGER,
    data_type             TEXT,
    target_type           TEXT,
    target_column_name    TEXT,
    nullable              BOOLEAN,
    is_primary_key        BOOLEAN,
    default_value         TEXT,
    source_comment        TEXT,
    captured_on           TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_id                TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_column_metadata_snapshot_table ON column_metadata_snapshot (table_id);
CREATE INDEX IF NOT EXISTS ix_column_metadata_snapshot_run ON column_metadata_snapshot (run_id);

-- 2.5 schema_audit_log ------------------------------------------------------------
-- Append-only: one row per detected drift event, so a surrogate key is used.
CREATE TABLE IF NOT EXISTS schema_audit_log (
    audit_id        BIGSERIAL PRIMARY KEY,
    run_id          TEXT NOT NULL,
    tenant_id       TEXT REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id        TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name     TEXT,
    drift_type      TEXT NOT NULL,   -- new_column | removed_column | type_changed
    details         TEXT,
    detected_on     TIMESTAMPTZ NOT NULL DEFAULT now(),
    action_taken    TEXT             -- auto_added | removed | kept_metadata | applied | audited
);

CREATE INDEX IF NOT EXISTS ix_schema_audit_log_table ON schema_audit_log (table_id);
CREATE INDEX IF NOT EXISTS ix_schema_audit_log_run ON schema_audit_log (run_id);


-- (Enterprise table 'datamart_metadata' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'table_datamart_mapping' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'data_layer' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (foreign key to the full-version table 'data_layer' omitted; the column stays, always empty)
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS layer_id TEXT;
CREATE INDEX IF NOT EXISTS ix_table_metadata_layer ON table_metadata (layer_id);


-- (Enterprise table 'ingestion_schedule' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- 4.2 run_metadata -------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS run_metadata (
    run_id          TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id   TEXT REFERENCES connection_metadata (connection_id) ON DELETE SET NULL,
    dateandtime     TIMESTAMPTZ NOT NULL DEFAULT now(),
    "user"          TEXT,
    ingest_mode     TEXT,             -- full, incremental, merge
    status          TEXT,             -- running, successful, failed
    start_time      TIMESTAMPTZ,
    end_time        TIMESTAMPTZ,
    trigger_type    TEXT              -- manual, scheduled, API, retry
);

-- A crash before the first per-table result (bad credentials, unreachable
-- host, DNS failure inside a container, etc.) previously left the run
-- stuck at status='running' forever with zero etl_run_logs rows AND no
-- way to see why -- found via a real user report, not anticipated. See
-- ingestion.py's run_ingestion() for the try/except that now always
-- populates this on any unexpected failure, mirroring
-- transformation.run_transformation()'s existing safe pattern.
ALTER TABLE run_metadata ADD COLUMN IF NOT EXISTS error TEXT;

-- Heartbeat for detecting a run whose process was killed outright (OOM
-- kill via SIGKILL, container crash) rather than raising a catchable
-- exception -- found via a real user report: SIGKILL bypasses Python
-- entirely, so no exception handler, however careful, can ever catch it.
-- Updated by ingestion.py after each chunk during a run; a separate
-- reap_stale_runs() sweep (called defensively at the start of every new
-- run_ingestion() call) marks any run whose heartbeat has gone stale as
-- failed, since nothing else will ever do so for a genuinely killed
-- process.
ALTER TABLE run_metadata ADD COLUMN IF NOT EXISTS last_heartbeat TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_run_metadata_tenant ON run_metadata (tenant_id);
CREATE INDEX IF NOT EXISTS ix_run_metadata_connection ON run_metadata (connection_id);

-- 4.3 etl_run_logs ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS etl_run_logs (
    transaction_id   TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES run_metadata (run_id) ON DELETE CASCADE,
    tenant_id        TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id    TEXT REFERENCES connection_metadata (connection_id) ON DELETE SET NULL,
    table_id         TEXT REFERENCES table_metadata (table_id) ON DELETE SET NULL,
    table_name       TEXT,
    dateandtime      TIMESTAMPTZ NOT NULL DEFAULT now(),
    mode             TEXT,
    status           TEXT,
    error            TEXT,
    target_table     TEXT,
    number_of_rows   BIGINT,
    other_comments   TEXT
);

-- start_time captures when THIS table's ingestion began (dateandtime is
-- when it finished / was logged) -- added so the UI can show a genuine
-- per-table duration, not just "when it finished." Requested by the
-- user after the Runs screen redesign (see).
ALTER TABLE etl_run_logs ADD COLUMN IF NOT EXISTS start_time TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_etl_run_logs_run ON etl_run_logs (run_id);
CREATE INDEX IF NOT EXISTS ix_etl_run_logs_table ON etl_run_logs (table_id);


-- =============================================================================
-- 5. DATA QUALITY
-- =============================================================================

-- 5.1 profiling_attributes -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS profiling_attributes (
    attribute_id          TEXT PRIMARY KEY,
    attribute_name        TEXT NOT NULL UNIQUE,
    attribute_description TEXT,
    attribute_type        TEXT,          -- numeric, string, date, ...
    is_active             BOOLEAN NOT NULL DEFAULT TRUE,
    created_date          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5.2 profiling_results -----------------------------------------------------------------
-- Append-only: many results per (table_id, column_name) across runs.
CREATE TABLE IF NOT EXISTS profiling_results (
    result_id       BIGSERIAL PRIMARY KEY,
    run_id          TEXT NOT NULL,
    tenant_id       TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id        TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name     TEXT NOT NULL,
    attribute_id    TEXT NOT NULL REFERENCES profiling_attributes (attribute_id) ON DELETE CASCADE,
    attribute_value TEXT,
    profiled_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_profiling_results_table ON profiling_results (table_id);
CREATE INDEX IF NOT EXISTS ix_profiling_results_run ON profiling_results (run_id);

-- 5.3 Data Quality Engine (Phase 2)
-- Turns profiling from observation into governed quality:
--   Profile -> DQ Rule -> Execution -> Result -> Issue -> Owner -> Remediation -> Verification
--
-- Same safety posture as business_rule_metadata (see)
-- `rule_definition` is structured JSON, never a raw SQL fragment. Only
-- data_quality.py turns it into SQL, via a whitelisted per-rule-type
-- compiler where every value is a bound parameter, never string-formatted.
--
-- Lifecycle is a REAL state machine (on un-deferring
-- this), enforced by data_quality.transition_rule_status() -- Postgres
-- CHECK constraints can express the value set but not the transition graph,
-- so that enforcement lives in code, not here:
--   suggested -> reviewed -> approved -> active
--   (any of suggested/reviewed/approved) -> rejected
--   active <-> inactive
CREATE TABLE IF NOT EXISTS dq_rule (
    rule_id         TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id        TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name     TEXT,  -- NULL for table-level rule types (currently just ROW_COUNT)
    rule_name       TEXT NOT NULL,
    rule_type       TEXT NOT NULL,  -- NOT_NULL, UNIQUE, VALID_FORMAT, MIN, MAX, RANGE, ALLOWED_VALUES, REFERENCE_EXISTS, FRESHNESS, ROW_COUNT
    rule_definition TEXT NOT NULL DEFAULT '{}',  -- JSON object, type-specific parameters -- see data_quality.py
    severity        TEXT NOT NULL DEFAULT 'medium',  -- low, medium, high, critical
    owner           TEXT,
    steward         TEXT,
    status          TEXT NOT NULL DEFAULT 'suggested',  -- suggested, reviewed, approved, active, inactive, rejected
    suggested_by    TEXT,  -- 'profiling' if auto-suggested by data_quality.suggest_rules_from_profile(); NULL if human-authored from the start
    is_reviewed     BOOLEAN NOT NULL DEFAULT FALSE,
    reviewed_by     TEXT,
    reviewed_at     TIMESTAMPTZ,
    active_flag     BOOLEAN NOT NULL DEFAULT TRUE,
    created_by      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_dq_rule_table ON dq_rule (table_id);
CREATE INDEX IF NOT EXISTS ix_dq_rule_tenant ON dq_rule (tenant_id);
CREATE INDEX IF NOT EXISTS ix_dq_rule_status ON dq_rule (status);

DROP TRIGGER IF EXISTS trg_dq_rule_updated_at ON dq_rule;
CREATE TRIGGER trg_dq_rule_updated_at
    BEFORE UPDATE ON dq_rule
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- Append-only, same "preserve trend over time" pattern as profiling_results/
-- business_rule_execution. TEXT PK (generated client-side by
-- data_quality.py), not BIGSERIAL -- unlike business_rule_execution, this
-- id needs to be read back immediately to link dq_result/dq_issue rows to
-- it, and database.fetch_one() intentionally doesn't commit (it's a
-- SELECT-only helper), so relying on `INSERT ... RETURNING` through it
-- would silently roll back. Generating the id in Python sidesteps that
-- entirely, same as almost every other table in this schema.
CREATE TABLE IF NOT EXISTS dq_rule_execution (
    execution_id   TEXT PRIMARY KEY,
    rule_id        TEXT NOT NULL REFERENCES dq_rule (rule_id) ON DELETE CASCADE,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    run_id         TEXT,
    status         TEXT NOT NULL,  -- running, success, error
    error_message  TEXT,
    started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at   TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_dq_rule_execution_rule ON dq_rule_execution (rule_id);

CREATE TABLE IF NOT EXISTS dq_result (
    result_id       BIGSERIAL PRIMARY KEY,
    execution_id    TEXT NOT NULL REFERENCES dq_rule_execution (execution_id) ON DELETE CASCADE,
    total_records   BIGINT,
    passed_records  BIGINT,
    failed_records  BIGINT,
    pass_percentage NUMERIC
);

CREATE INDEX IF NOT EXISTS ix_dq_result_execution ON dq_result (execution_id);

-- Practical model: at most one OPEN issue per rule_id at a time. A rule that
-- starts failing opens an issue; a rule that passes again on a later run
-- auto-resolves its own open issue (see data_quality.evaluate_dq_rule()).
CREATE TABLE IF NOT EXISTS dq_issue (
    issue_id       TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    rule_id        TEXT NOT NULL REFERENCES dq_rule (rule_id) ON DELETE CASCADE,
    execution_id   TEXT REFERENCES dq_rule_execution (execution_id) ON DELETE SET NULL,
    severity       TEXT NOT NULL,
    description    TEXT,
    status         TEXT NOT NULL DEFAULT 'open',  -- open, acknowledged, resolved
    owner          TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_dq_issue_rule ON dq_issue (rule_id);
CREATE INDEX IF NOT EXISTS ix_dq_issue_status ON dq_issue (status);
CREATE INDEX IF NOT EXISTS ix_dq_issue_tenant ON dq_issue (tenant_id);

-- (Enterprise table 'dq_remediation' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- =============================================================================
-- 6. SEMANTIC / SQL AI
-- =============================================================================

-- 6.1 semantic_table_metadata --------------------------------------------------------------
CREATE TABLE IF NOT EXISTS semantic_table_metadata (
    semantic_table_id     TEXT PRIMARY KEY,
    tenant_id             TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id              TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    business_name         TEXT,
    business_description  TEXT,
    business_domain       TEXT,
    table_role            TEXT,     -- fact, dimension, bridge, reference, transaction
    synonyms              TEXT,
    usage_notes           TEXT,
    ai_enabled            BOOLEAN NOT NULL DEFAULT TRUE,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (table_id)
);

DROP TRIGGER IF EXISTS trg_semantic_table_metadata_updated_at ON semantic_table_metadata;
CREATE TRIGGER trg_semantic_table_metadata_updated_at
    BEFORE UPDATE ON semantic_table_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 6.2 semantic_column_metadata -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS semantic_column_metadata (
    semantic_column_id      TEXT PRIMARY KEY,
    tenant_id               TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id                TEXT NOT NULL,
    column_name             TEXT NOT NULL,
    business_name           TEXT,
    business_description    TEXT,
    synonyms                TEXT,
    semantic_type           TEXT,    -- currency, date, percentage, person, location, identifier
    data_role                TEXT,   -- dimension, measure, identifier, attribute, timestamp
    aggregation_method       TEXT,   -- SUM, AVG, COUNT, MIN, MAX, NONE
    unit_of_measure           TEXT,  -- USD, PKR, units, percentage, days
    sensitivity_class          TEXT, -- Public, Internal, Confidential, PII
    ai_enabled                 BOOLEAN NOT NULL DEFAULT TRUE,
    created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (table_id, column_name) REFERENCES column_metadata (table_id, column_name) ON DELETE CASCADE,
    UNIQUE (table_id, column_name)
);

CREATE INDEX IF NOT EXISTS ix_semantic_column_metadata_table ON semantic_column_metadata (table_id);

-- Added after initial release: distinguishes "auto-suggested, nobody has
-- looked at it" from "a human confirmed this is correct" -- without this,
-- an untouched heuristic guess and a reviewed value are indistinguishable
-- in the UI, which defeats the point of a review workflow for governance
-- data specifically.
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS is_reviewed BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS is_reviewed BOOLEAN NOT NULL DEFAULT FALSE;

-- Added to split classification from sensitivity: sensitivity_class stays
-- the access-control ceiling security.py's masking logic reads (Public/
-- Internal/Confidential/PII -- "who can see it"). pii_category is a
-- separate, independent, free-text field for "what kind of sensitive data
-- this is" (Email, Phone, SSN, etc.) -- a classification, not an access
-- level. Deliberately free text rather than an enum: semantic.py suggests
-- a value from its existing name-pattern heuristic, but a human can type
-- anything, same trust model as business_name. Follows the same suggest->
-- review->freeze pattern as every other semantic_column_metadata field --
-- see semantic.py's save_semantic_columns()/update_semantic_column().
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS pii_category TEXT;

-- Added for AI SQL Agent readiness (Phases 9/12): every table
-- and column needs a real business definition and tags for a future agent
-- to ground on, not just an auto-humanized name. System-generated content
-- is kept in SEPARATE columns from human-entered content, never merged:
--   business_description / tags     -- human-authored, authoritative,
--                                       frozen on review same as every
--                                       other field covered by decision
--                                       #5's whole-row freeze.
--   ai_business_description / ai_tags: this comment
--                                       previously said "a cheap, local,
--                                       template-based heuristic guess...
--                                       NOT an LLM call
--                                       " and "refreshed EVERY time
--                                       populate_semantic_defaults() runs,
--                                       REGARDLESS of is_reviewed" -- both
--                                       true when written, both now STALE:
--                                       (this session) proved
--                                       ai_business_description CAN hold
--                                       real LLM-generated text too, and
--                                       the "always safe to refresh"
--                                       assumption silently destroyed it
--                                       on every subsequent pipeline run.
--                                       See ai_description_source below,
--                                       which refresh_ai_suggestions()
--                                       now checks before overwriting.
-- This is a deliberate, narrow exception to decision #5's freeze: these
-- columns didn't exist when that freeze was designed and were never
-- covered by it, and unlike business_description they aren't authoritative
-- human content a reviewer approved -- they're a live "current best guess"
-- a human can consult but never has to protect from being refreshed. See
-- semantic.py's save_semantic_columns() for the two-statement mechanism
-- (main frozen upsert + a second, always-run update scoped to just these
-- columns).
-- ai_tags/tags are both JSON arrays of strings, stored as TEXT (see
-- semantic.py's json.dumps/json.loads at the read/write boundary) --
-- deliberately a plain array, not a normalized tag table: this project has
-- no cross-tenant tag reuse/search requirement yet, so a junction table
-- would be complexity without a real payoff today.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_business_description TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_tags TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS tags TEXT;
-- provenance of ai_business_description specifically
-- 'heuristic' (semantic.py's cheap template, the original and still-
-- default source, safe to silently refresh) vs 'llm' (a deliberate cloud/
-- local LLM call, -- a human-triggered choice that must NEVER be
-- silently overwritten by the next routine pipeline run).
-- refresh_ai_suggestions() checks this before writing; test_llm_
-- description_full.py's write_description() sets it to 'llm'.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_description_source TEXT NOT NULL DEFAULT 'heuristic'
    CHECK (ai_description_source IN ('heuristic', 'llm'));
-- SEPARATE provenance for ai_tags -- deliberately its
-- own field, not reusing ai_description_source, because a column's
-- description and its tags can each independently be LLM-written or
-- not (e.g. an LLM description with still-heuristic tags is a real,
-- valid state). refresh_ai_suggestions() checks this independently
-- before touching ai_tags -- a column with an LLM description but
-- heuristic tags must have its tags refreshable while its description
-- stays protected, and vice versa.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_tags_source TEXT NOT NULL DEFAULT 'heuristic'
    CHECK (ai_tags_source IN ('heuristic', 'llm'));
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS ai_business_description TEXT;
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS ai_tags TEXT;
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS tags TEXT;
-- table-level counterpart to semantic_column_metadata's
-- ai_description_source above -- same reasoning, same values.
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS ai_description_source TEXT NOT NULL DEFAULT 'heuristic'
    CHECK (ai_description_source IN ('heuristic', 'llm'));
-- table-level counterpart to ai_tags_source above.
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS ai_tags_source TEXT NOT NULL DEFAULT 'heuristic'
    CHECK (ai_tags_source IN ('heuristic', 'llm'));

-- Phase 1 (finally done -- see): splits
-- "who can see it" from "what kind of sensitive data it is" as two
-- INDEPENDENT dimensions, replacing the old model where sensitivity_class
-- did both jobs by treating "PII" as simply the highest access tier.
--
-- `classification` (Public/Internal/Confidential/Restricted) is now the
-- ONLY field security.py's enforcement reads -- sensitivity_class is
-- legacy, kept for a migration window, no longer read by any enforcement
-- code path (see security.py's module docstring).
-- `sensitivity_category` (None/PII/Financial/Health/Credential/Employee/
-- Commercial) is informational -- what KIND of sensitive data, independent
-- of who can see it. A column can be Classification=Restricted with
-- Sensitivity=Financial (employee.salary) or Classification=Confidential
-- with Sensitivity=PII (customer.email) -- these are genuinely different
-- facts about the same column, not two names for one fact.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS classification TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS sensitivity_category TEXT;
-- why code suggested this column's classification (table-aware). Travels with the
-- suggested class; a person's own classification is recorded by reviewed_by / reviewed_at.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS classification_reason TEXT;
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS classification TEXT;

-- Opt-in per-table override for the local-landing fallback write format
-- (used only when connection_metadata.target_connection_id is unset --
-- see ingestion._write_target()'s docstring). NULL (the default) means
-- "use the deployment-wide config.LOCAL_TARGET_FILE_FORMAT default"
-- (parquet or csv) -- existing behavior, completely unchanged. Setting
-- this to 'iceberg' on a SPECIFIC table opts just that table into a real
-- Iceberg table (via pyiceberg + a SqlCatalog backed by this same
-- database) instead of a bare Parquet/CSV file. Deliberately NOT a valid
-- value for the deployment-wide env default -- see iceberg_target.py's
-- module docstring and the conversation in this session for why Iceberg
-- is additive/opt-in, not the default, for now.
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS storage_format TEXT;

-- Tenant-level default target: same "specific overrides general, general
-- falls back to a sane default" shape as table_metadata.storage_format
-- above, one level up. connection_metadata.target_connection_id (per
-- connection) always wins if set; this is only consulted when a
-- connection has none. Nullable -- most tenants with one source
-- connection get no benefit from this and can safely leave it unset. See
-- metadata.get_effective_target_connection_id(), the single place this
-- fallback is actually resolved (used by both ingestion.py and
-- explorer_target_resolver.py, so their behavior can't drift apart).
-- ON DELETE SET NULL: if the referenced connection is ever removed, this
-- degrades to "no default" rather than blocking the delete or leaving a
-- dangling reference.
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS default_target_connection_id TEXT REFERENCES connection_metadata (connection_id) ON DELETE SET NULL;

-- Completes the tenant -> connection -> table cascade for BOTH ingestion
-- settings (target_connection_id and storage_format), unified under one
-- resolver (metadata.resolve_hierarchical_setting()) rather than two
-- separate ad-hoc lookups. Most-specific-wins at every level; a NULL at
-- any level falls through to the next one down, and NULL everywhere
-- means "deployment default" (local landing, config.LOCAL_TARGET_FILE_FORMAT).
-- See.
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS default_storage_format TEXT;
ALTER TABLE connection_metadata ADD COLUMN IF NOT EXISTS storage_format TEXT;
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS target_connection_id TEXT REFERENCES connection_metadata (connection_id) ON DELETE SET NULL;

-- default_transformation_connection_id -- a NEW,
-- SEPARATE fallback used ONLY by transformation resolution, NOT a
-- repurposing of default_target_connection_id above. This is a
-- deliberate REVERSAL unification: ingestion and
-- transformation now resolve their execution target through two
-- genuinely different cascades, allowed to diverge, rather than one
-- shared function. default_target_connection_id above becomes
-- SOURCE-ONLY from this point forward -- transformations stop
-- consulting it entirely. Transformation's own cascade: transformation's
-- layer -> that layer's data_layer.target_connection_id -> THIS field ->
-- local landing. See metadata.get_effective_transformation_target().
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS default_transformation_connection_id TEXT REFERENCES connection_metadata (connection_id) ON DELETE SET NULL;
-- tenant tier of the retention cascade -- the
-- deployment-wide/tenant-wide fallback when no table/layer/connection
-- value is set.
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS default_retention_days INTEGER;

-- the tenant-level CEILING for whether cloud LLM calls
-- are allowed at all, and if so, whether sample row values may ever be
-- sent (never just column/table names). This does NOT replace per-column
-- governance approval (governance.is_ai_usable(..., "description_generation"),
-- -- it sits ABOVE it. A column still needs its own approval within
-- whatever ceiling this sets, and PII columns stay hard-excluded from
-- sample-value use regardless of this setting. Applies uniformly
-- across every cloud-LLM-touching feature named (descriptions,
-- Layer 2 embeddings, the future SQL Agent, Phase 6 semantic matching,
-- MDM fuzzy survivorship, DQ rule suggestion) -- not re-decided per
-- feature. Default 'DISABLED': secure by default, matching every other
-- AI-adjacent flag in this schema (ai_enabled, ai_eligible).
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS llm_mode TEXT NOT NULL DEFAULT 'DISABLED'
    CHECK (llm_mode IN ('DISABLED', 'METADATA_ONLY', 'METADATA_AND_SAMPLES'));

-- sample_data_consent is a SEPARATE axis from
-- llm_mode -- "may real sample values be extracted from this tenant's
-- live data into our metadata repository at all" is a different
-- question from "may a cloud LLM be called." Both used to be conflated
-- inside llm_mode='METADATA_AND_SAMPLES', which worked only because
-- until nothing ever needed the first without also needing the
-- second. Deliberately defaults FALSE even for a tenant already on
-- METADATA_AND_SAMPLES -- not auto-migrated, secure-by-default: that
-- tenant consented to samples reaching an LLM specifically, not to this
-- newly-separated, more general "extracted at all" axis, so re-consent
-- is required rather than silently inherited.
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS sample_data_consent BOOLEAN NOT NULL DEFAULT FALSE;

-- direct request -- "either we are keeping data or
-- not, in case keeping data then connect SQL Agent to
-- default_target_connection_id, in case not then existing
-- functionality (connect to source)." DEFAULT FALSE deliberately --
-- preserves already-verified-live behavior (execute
-- directly against the source connection) for every tenant unless they
-- explicitly opt into requiring a landed copy. Reuses the EXISTING
-- target_connection_id cascade (metadata.get_effective_target_
-- connection_id(), already used by ingestion.py/explorer_target_
-- resolver.py) rather than introducing a second, parallel connection-id
-- setting -- "where does the landed copy live" is already answered by
-- that cascade; this flag only decides WHETHER Layer 5 must use it.
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS sql_agent_requires_landed_copy BOOLEAN NOT NULL DEFAULT FALSE;

-- Added after initial release: `ai_enabled` is one blanket flag ("AI can
-- know this column exists at all"). The product vision wants granular,
-- per-purpose approval -- a column might be fine for analytics but not for
-- an AI agent to reference in generated SQL, or fine for NL2SQL but not for
-- RAG document retrieval. Each defaults to FALSE: a column is unusable by
-- any AI purpose until explicitly approved, matching security.py's
-- secure-by-default philosophy for the exact same reason -- an unreviewed
-- PII column should never be silently AI-usable just because it exists.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_analytics BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_nl2sql BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_rag BOOLEAN NOT NULL DEFAULT FALSE;
-- completes original design -- "description_generation"
-- was named/designed back then as a 4th purpose but never actually built;
-- test_llm_description_full.py's own comment already said so explicitly
-- ("#81's 'description_generation' purpose is designed, not built").
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_description_generation BOOLEAN NOT NULL DEFAULT FALSE;

-- Added after initial release: is_reviewed/ai_approved_* tell you the
-- CURRENT state but not who set it or when -- a real trust gap once these
-- values start driving what an AI agent is allowed to touch. This is
-- deliberately per-purpose for AI approval (not one shared timestamp),
-- since analytics/nl2sql/rag can each be approved independently by
-- different people at different times.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_description_generation_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_description_generation_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_analytics_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_analytics_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_nl2sql_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_nl2sql_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_rag_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_rag_at TIMESTAMPTZ;

ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

DROP TRIGGER IF EXISTS trg_semantic_column_metadata_updated_at ON semantic_column_metadata;
CREATE TRIGGER trg_semantic_column_metadata_updated_at
    BEFORE UPDATE ON semantic_column_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 6.3 table_relationship_metadata -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS table_relationship_metadata (
    relationship_id       TEXT PRIMARY KEY,
    tenant_id             TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    source_table_id       TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    source_column         TEXT NOT NULL,
    target_table_id       TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    target_column         TEXT NOT NULL,
    relationship_type     TEXT,     -- foreign key, inferred, business relationship
    cardinality           TEXT,     -- 1:1, 1:N, N:1, N:N
    join_type              TEXT,    -- INNER, LEFT, RIGHT
    confidence_score      DOUBLE PRECISION,
    description           TEXT,
    active_flag            BOOLEAN NOT NULL DEFAULT TRUE,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_table_relationship_metadata_source ON table_relationship_metadata (source_table_id);
CREATE INDEX IF NOT EXISTS ix_table_relationship_metadata_target ON table_relationship_metadata (target_table_id);

-- Added after initial release: same reviewed/frozen pattern as
-- semantic_column_metadata.is_reviewed -- a rejected/confirmed relationship
-- suggestion must not be silently regenerated on the next discovery pass.
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS is_reviewed BOOLEAN NOT NULL DEFAULT FALSE;
-- Stable natural key so re-running discovery upserts instead of duplicating.
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS relationship_key TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS ux_table_relationship_metadata_key ON table_relationship_metadata (relationship_key);

DROP TRIGGER IF EXISTS trg_table_relationship_metadata_updated_at ON table_relationship_metadata;
CREATE TRIGGER trg_table_relationship_metadata_updated_at
    BEFORE UPDATE ON table_relationship_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 6.4 metric_metadata --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS metric_metadata (
    metric_id             TEXT PRIMARY KEY,
    tenant_id             TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    metric_name           TEXT NOT NULL,
    business_description  TEXT,
    business_definition   TEXT,
    sql_expression        TEXT,
    base_table_id         TEXT REFERENCES table_metadata (table_id) ON DELETE SET NULL,
    aggregation_method    TEXT,
    unit_of_measure       TEXT,
    business_domain       TEXT,
    synonyms              TEXT,
    active_flag           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, metric_name)
);

CREATE INDEX IF NOT EXISTS ix_metric_metadata_base_table ON metric_metadata (base_table_id);

-- =============================================================================
-- Governed Context Layer (Phase 12 /)
-- =============================================================================
-- Layer 1 (Compilation) + Layer 6 (Refresh) only, built this pass -- NOT
-- Layer 2 (embeddings: no vector columns yet, deliberately -- a separate
-- decision on which embedding provider to build against first). One
-- compiled, denormalized, retrievable object per table/column, fused
-- from data already scattered across semantic_table_metadata,
-- semantic_column_metadata, glossary_term_mapping, table_relationship_metadata,
-- dq_rule/dq_result, and data_layer -- none of which is itself a single
-- retrievable "here's everything worth knowing about table X" document.
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS ai_eligible BOOLEAN NOT NULL DEFAULT TRUE;

-- tenant-configurable trust-score weights,
-- sensible defaults -- same single-row-per-tenant shape as auth_config/
-- workspace. Needed by Layer 1 (compile_table_context() reads these
-- weights when it computes trust_score at compile time), even though
-- originally described this under "Layer 3 -- Retrieval": the VALUE
-- is computed once at compile time, only READ at retrieval time.
CREATE TABLE IF NOT EXISTS trust_score_config (
    tenant_id           TEXT PRIMARY KEY REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    dq_weight           NUMERIC NOT NULL DEFAULT 0.4,
    layer_weight        NUMERIC NOT NULL DEFAULT 0.3,
    reviewed_weight     NUMERIC NOT NULL DEFAULT 0.2,
    freshness_weight    NUMERIC NOT NULL DEFAULT 0.1,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS governed_context_table (
    context_id       TEXT PRIMARY KEY,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id           TEXT NOT NULL UNIQUE REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    searchable_text     TEXT NOT NULL,   -- embedding INPUT once Layer 2 exists; keyword-searchable today
    compiled_summary      TEXT,          -- same content, human-readable paragraph
    trust_score              NUMERIC,    -- computed at compile time from trust_score_config weights
    ai_eligible                 BOOLEAN NOT NULL DEFAULT FALSE,  -- semantic_table_metadata.ai_enabled --
                                                                   -- secure by default (FALSE), not TRUE
    embedding_id                  TEXT,  -- unused until Layer 2 -- reserved column
    source_hash                     TEXT,  -- cheap staleness check, skips recompiling (and later
                                             -- re-embedding) when nothing relevant changed
    last_compiled_at                  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS governed_context_column (
    context_column_id  TEXT PRIMARY KEY,
    tenant_id             TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id             TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name           TEXT NOT NULL,
    searchable_text        TEXT NOT NULL,
    ai_eligible               BOOLEAN NOT NULL DEFAULT FALSE,  -- semantic_column_metadata.ai_enabled AND
                                                                 -- ai_approved_nl2sql (BOTH required --
                                                                 -- the latter defaults FALSE, an
                                                                 -- intentionally stricter, opt-in gate
                                                                 -- specifically for the NL2SQL purpose
                                                                 -- this whole layer exists for)
    source_hash                 TEXT,
    embedding_id                   TEXT,
    last_compiled_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (table_id, column_name)
);

CREATE INDEX IF NOT EXISTS ix_governed_context_table_tenant ON governed_context_table (tenant_id);
CREATE INDEX IF NOT EXISTS ix_governed_context_column_table ON governed_context_column (table_id);

-- =============================================================================
-- Facts Layer
-- =============================================================================
-- (this line moved here): intelligence_fact
-- below uses VECTOR(1536) inline on CREATE TABLE, so the extension has to
-- exist before this point -- it used to be created ~50 lines further
-- down (Layer 2 Embeddings section), which meant intelligence_fact's own
-- CREATE TABLE failed with "type vector does not exist" on any genuinely
-- fresh database, since apply_schema.py runs the whole file top to
-- bottom, in order. Found by actually running apply_schema.py against a
-- real, fresh Postgres instance for the first time -- every prior
-- "run" of this schema had been against an already-provisioned database
-- where some earlier session had already created the extension by hand,
-- so this never surfaced before.
CREATE EXTENSION IF NOT EXISTS vector;

-- sits AFTER Discovery Layer and Inference
-- Suggestion Layer, BEFORE Query Layer (Layer 3/4/5) -- a genuine third
-- category, not an extension of either: deterministic, review-free
-- computation (except Analytical Facts' own curation step, not built
-- this round) that CONSUMES from both layers before it. fact_type is
-- deliberately open-ended TEXT, not CHECK-constrained -- same posture
-- as chat_provider_config's `provider` column -- 'profile' is
-- the only type this round actually writes; 'metric_value' and
-- 'analytical' are real, named future types, not guessed at.
CREATE TABLE IF NOT EXISTS intelligence_fact (
    fact_id                 TEXT PRIMARY KEY,
    tenant_id                TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    fact_type               TEXT NOT NULL,  -- 'profile' | 'metric_value' | 'analytical' (open-ended, see above)
    source_metric_id        TEXT REFERENCES metric_metadata (metric_id) ON DELETE CASCADE,  -- metric_value facts only; a simple 1:1 relationship, kept as a direct FK rather than routed through intelligence_fact_source below
    fact_text                TEXT NOT NULL,  -- human-readable: "The age column ranges from 18 to 93."
    fact_value               TEXT,            -- JSON -- the raw value(s) this fact_text describes
    result_storage_path     TEXT,            -- Analytical Facts only (not built this round) -- where a precomputed Parquet/Iceberg result actually landed
    result_format            TEXT,            -- Analytical Facts only -- 'parquet' | 'iceberg'
    searchable_text          TEXT NOT NULL,   -- what gets embedded, same pattern as governed_context_table/metric_metadata
    embedding_vector         VECTOR(1536),
    embedding_provider       TEXT,
    embedding_model          TEXT,
    embedding_dimensions     INTEGER,
    embedding_updated_at     TIMESTAMPTZ,
    embedding_source_hash    TEXT,
    source_hash              TEXT,            -- same staleness-tracking discipline as governed_context_table -- lets a future re-extraction skip a fact whose underlying source hasn't actually changed
    computed_at               TIMESTAMPTZ NOT NULL,  -- when the underlying value was actually computed (may predate created_at, e.g. re-extracted from an older profiling_results row)
    -- Profile/Metric-Value facts need no human
    -- review (is_reviewed defaults TRUE -- they're deterministic
    -- computations, not interpretations); Analytical Facts (not built
    -- this round) will override to FALSE on insert, mirroring
    -- exact is_reviewed/ai_eligible pattern for metrics.
    is_reviewed               BOOLEAN NOT NULL DEFAULT TRUE,
    reviewed_by               TEXT,
    reviewed_at               TIMESTAMPTZ,
    active_flag               BOOLEAN NOT NULL DEFAULT TRUE,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- cross-connection-aware provenance from the start,
-- a junction table rather than a single source_table_id/connection_id
-- column on intelligence_fact itself -- same "cheap now, expensive to
-- retrofit later" reasoning already proved out for Layer 4.
-- Profile Facts this round populate exactly one row per fact (one
-- table, sometimes one column); Analytical Facts (not built this
-- round) may populate several, potentially spanning connections once
-- MDM is mature (explicit sequencing gate).
CREATE TABLE IF NOT EXISTS intelligence_fact_source (
    fact_source_id    TEXT PRIMARY KEY,
    fact_id            TEXT NOT NULL REFERENCES intelligence_fact (fact_id) ON DELETE CASCADE,
    connection_id      TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    table_id           TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name        TEXT,   -- nullable -- table-level facts (row_count) have none
    role               TEXT    -- e.g. 'profile_source' | 'grouping_key' | 'measure' -- this source's role in the fact; only 'profile_source' used this round
);
CREATE INDEX IF NOT EXISTS ix_intelligence_fact_tenant ON intelligence_fact (tenant_id);
CREATE INDEX IF NOT EXISTS ix_intelligence_fact_source_fact ON intelligence_fact_source (fact_id);
CREATE INDEX IF NOT EXISTS ix_intelligence_fact_source_table ON intelligence_fact_source (table_id);
CREATE INDEX IF NOT EXISTS ix_intelligence_fact_embedding ON intelligence_fact
    USING hnsw (embedding_vector vector_cosine_ops);

-- =============================================================================
-- Governed Context Layer 2 -- Embeddings
-- =============================================================================
-- V1 provider set: OpenAI (text-embedding-3-small default) + Gemini
-- (gemini-embedding-001). Voyage deferred (current 4-series can't
-- natively hit the shared 1536 dimension). Shared VECTOR(1536) column,
-- already the reason OpenAI/Gemini were chosen over Voyage.
-- (CREATE EXTENSION IF NOT EXISTS vector; now lives earlier, right before
-- its first real use in intelligence_fact.)

-- TEXT PKs matching every other table in this schema
-- (not UUID -- tenant_metadata.tenant_id is TEXT, a UUID FK couldn't even
-- reference it). credential (not api_key, own renaming) goes
-- through credential_security.py verbatim -- same enc:: prefix, zero new
-- crypto code, same as connection_metadata.password.
CREATE TABLE IF NOT EXISTS embedding_provider_config (
    config_id      TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    provider       TEXT NOT NULL,   -- 'openai' | 'gemini' (V1 set; framework itself is open-ended)
    model          TEXT NOT NULL,
    dimensions     INTEGER NOT NULL DEFAULT 1536,
    endpoint       TEXT,
    credential     TEXT,            -- through credential_security.py, enc:: prefix
    active_flag    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, provider, model)
);
CREATE INDEX IF NOT EXISTS ix_embedding_provider_config_tenant_active
    ON embedding_provider_config (tenant_id) WHERE active_flag = TRUE;

-- a SEPARATE table, deliberately -- not a "purpose"
-- column bolted onto embedding_provider_config. That table's own name
-- already says what it's for; reusing it for chat would repeat the
-- exact class of naming-encodes-wrong-scope mistake found and
-- fixed for llm_mode/sample_data_consent this same session. `endpoint`
-- is REQUIRED here (embedding's is optional, defaulting to OpenAI's
-- fixed endpoint) -- there is no sensible universal default base URL
-- for chat providers the way there was for the two embedding providers
-- this system already knew about.
CREATE TABLE IF NOT EXISTS chat_provider_config (
    config_id      TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    provider       TEXT NOT NULL,   -- free-text label, e.g. 'openai', 'openrouter', 'self_hosted' -- open-ended by design, not a CHECK-constrained enum, since this is explicitly meant to support hosts not yet known
    model          TEXT NOT NULL,   -- e.g. 'gpt-4o-mini', 'openai/gpt-oss-20b' (OpenRouter's slug format)
    endpoint       TEXT NOT NULL,   -- full chat-completions URL, e.g. 'https://openrouter.ai/api/v1/chat/completions'
    credential     TEXT,            -- through credential_security.py, enc:: prefix, same mechanism as every other stored credential in this codebase
    active_flag    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, provider, model)
);
CREATE INDEX IF NOT EXISTS ix_chat_provider_config_tenant_active
    ON chat_provider_config (tenant_id) WHERE active_flag = TRUE;

-- genuinely separate from chat_provider_config, not
-- reused -- whole point was a BILLING separation ("Implementation
-- work billed to the product owner; the SQL Agent's generation billed
-- to the customer, using their own key"), stated explicitly, not merely
-- a technical constraint. Collapsing them back into one table would
-- quietly undo that distinction, even though nothing technically stops
-- storing both kinds of credential in the same place. Same shape as
-- chat_provider_config -- the actual HTTP-calling code in chat_llm.py
-- IS shared; only which table a credential lives in differs.
CREATE TABLE IF NOT EXISTS sql_agent_provider_config (
    config_id      TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    provider       TEXT NOT NULL,
    model          TEXT NOT NULL,
    endpoint       TEXT NOT NULL,
    credential     TEXT,            -- through credential_security.py, enc:: prefix
    active_flag    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, provider, model)
);
CREATE INDEX IF NOT EXISTS ix_sql_agent_provider_config_tenant_active
    ON sql_agent_provider_config (tenant_id) WHERE active_flag = TRUE;

DROP TRIGGER IF EXISTS trg_embedding_provider_config_updated_at ON embedding_provider_config;
CREATE TRIGGER trg_embedding_provider_config_updated_at
    BEFORE UPDATE ON embedding_provider_config
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- Replaces the reserved embedding_id placeholder columns -- real
-- shape, locked. Re-embed trigger = source_hash changed OR
-- provider/model/dimensions changed (reuses the compiler's existing
-- source_hash mechanism, -- no new staleness logic needed).
-- embedding_source_hash is a SEPARATE copy of source_hash at the moment
-- of embedding, not governed_context_table.source_hash itself -- so a
-- table can be recompiled (source_hash changes) without invalidating a
-- still-current embedding until the embedder actually runs and confirms
-- the underlying text changed.
ALTER TABLE governed_context_table DROP COLUMN IF EXISTS embedding_id;
ALTER TABLE governed_context_table ADD COLUMN IF NOT EXISTS embedding_vector VECTOR(1536);
ALTER TABLE governed_context_table ADD COLUMN IF NOT EXISTS embedding_provider TEXT;
ALTER TABLE governed_context_table ADD COLUMN IF NOT EXISTS embedding_model TEXT;
ALTER TABLE governed_context_table ADD COLUMN IF NOT EXISTS embedding_dimensions INTEGER;
ALTER TABLE governed_context_table ADD COLUMN IF NOT EXISTS embedding_updated_at TIMESTAMPTZ;
ALTER TABLE governed_context_table ADD COLUMN IF NOT EXISTS embedding_source_hash TEXT;

-- metrics LLM extension -- same ai_business_description
-- ai_tags/ai_*_source pattern as semantic_table_metadata/semantic_column_metadata
-- above, with ONE deliberate difference: CHECK allows 'human' where the
-- table/column version allows 'heuristic'. Tables/columns have an actual
-- rule-based heuristic generator that runs automatically at ingestion,
-- so 'heuristic' accurately names their non-LLM default. Metrics have no
-- such generator -- metric_metadata.business_description is ALWAYS typed
-- by a person via the /metrics form (metrics.py's create_metric()), so
-- 'human' is the accurate name for a metric's non-LLM baseline, not a
-- copy-pasted label that doesn't match reality.
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS ai_business_description TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS ai_tags TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS ai_description_source TEXT NOT NULL DEFAULT 'human'
    CHECK (ai_description_source IN ('human', 'llm'));
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS ai_tags_source TEXT NOT NULL DEFAULT 'human'
    CHECK (ai_tags_source IN ('human', 'llm'));

-- LLM-suggested metrics, same suggested/confirmed
-- rejected pattern as table_relationship_metadata (own precedent).
-- DEFAULT TRUE -- existing metrics (all human-created so far) are
-- unaffected; only suggest_metrics.py's new rows explicitly set FALSE.
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS is_reviewed BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

ALTER TABLE governed_context_column DROP COLUMN IF EXISTS embedding_id;
ALTER TABLE governed_context_column ADD COLUMN IF NOT EXISTS embedding_vector VECTOR(1536);
ALTER TABLE governed_context_column ADD COLUMN IF NOT EXISTS embedding_provider TEXT;
ALTER TABLE governed_context_column ADD COLUMN IF NOT EXISTS embedding_model TEXT;
ALTER TABLE governed_context_column ADD COLUMN IF NOT EXISTS embedding_dimensions INTEGER;
ALTER TABLE governed_context_column ADD COLUMN IF NOT EXISTS embedding_updated_at TIMESTAMPTZ;
ALTER TABLE governed_context_column ADD COLUMN IF NOT EXISTS embedding_source_hash TEXT;

-- Metrics catch-up -- always said metric_metadata
-- "already exists, gets ai_eligible/embedding_vector added, no new table"
-- (ai_eligible landed; the rest never did until now). Added
-- directly onto metric_metadata rather than a new governed_context_metric
-- table, matching original intent exactly -- a metric is already a
-- single denormalized row, unlike table/column context which had to be
-- fused from ~6 scattered tables.
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS searchable_text TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS trust_score NUMERIC;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS source_hash TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS last_compiled_at TIMESTAMPTZ;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS embedding_vector VECTOR(1536);
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS embedding_provider TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS embedding_model TEXT;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS embedding_dimensions INTEGER;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS embedding_updated_at TIMESTAMPTZ;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS embedding_source_hash TEXT;

-- real gap found while building Layer 3 -- NO vector
-- similarity index existed anywhere, even for the table/column embeddings
-- already ran for real. A sequential scan works at today's small
-- scale (33 tables) but Layer 3 is explicitly meant to run per-query, so
-- this was worth fixing now rather than letting it silently degrade
-- later. HNSW (not IVFFlat) -- builds incrementally as rows are added/
-- updated, no separate training/list-count step needed before it's
-- useful, which matters here since embeddings are written incrementally
-- by run_embeddings.py, not loaded in one bulk pass. cosine ops, matching
-- OpenAI/Gemini's own recommended distance metric for their embeddings.
CREATE INDEX IF NOT EXISTS ix_governed_context_table_embedding
    ON governed_context_table USING hnsw (embedding_vector vector_cosine_ops);
CREATE INDEX IF NOT EXISTS ix_governed_context_column_embedding
    ON governed_context_column USING hnsw (embedding_vector vector_cosine_ops);
CREATE INDEX IF NOT EXISTS ix_metric_metadata_embedding
    ON metric_metadata USING hnsw (embedding_vector vector_cosine_ops);

DROP TRIGGER IF EXISTS trg_metric_metadata_updated_at ON metric_metadata;
CREATE TRIGGER trg_metric_metadata_updated_at
    BEFORE UPDATE ON metric_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 6.5 business_glossary --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS business_glossary (
    glossary_id          TEXT PRIMARY KEY,
    tenant_id            TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    term                 TEXT NOT NULL,
    definition           TEXT,
    synonyms             TEXT,
    business_domain      TEXT,
    related_table_id     TEXT REFERENCES table_metadata (table_id) ON DELETE SET NULL,
    related_column_name  TEXT,
    active_flag          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, term)
);

-- same review-gate pattern as (metrics)
-- (business rules) -- DEFAULT values chosen so every existing,
-- already-human-authored term is completely unaffected.
-- term_source is the "how was this generated" flag requested directly --
-- mirrors ai_description_source's 'human'/'llm' vocabulary already used
-- elsewhere in this codebase, not a new naming convention.
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS term_source TEXT NOT NULL DEFAULT 'human' CHECK (term_source IN ('human', 'llm'));
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS is_reviewed BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

DROP TRIGGER IF EXISTS trg_business_glossary_updated_at ON business_glossary;
CREATE TRIGGER trg_business_glossary_updated_at
    BEFORE UPDATE ON business_glossary
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- Added after initial release: business_glossary.related_table_id/
-- related_column_name only support ONE linked asset per term. The product
-- vision is explicit that a term like "Revenue" maps to MULTIPLE assets
-- (orders.total_amount AND invoices.net_amount simultaneously) -- this
-- junction table makes that a real many-to-many relationship instead.
-- The original related_table_id/related_column_name columns are left in
-- place (not removed) for backward compatibility; new code should use this
-- table instead.
CREATE TABLE IF NOT EXISTS glossary_term_mapping (
    mapping_id     TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    glossary_id    TEXT NOT NULL REFERENCES business_glossary (glossary_id) ON DELETE CASCADE,
    table_id       TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name    TEXT,  -- NULL means the term applies to the whole table, not one column
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_glossary_term_mapping
    ON glossary_term_mapping (glossary_id, table_id, COALESCE(column_name, ''));
CREATE INDEX IF NOT EXISTS ix_glossary_term_mapping_table ON glossary_term_mapping (table_id);

-- 6.6 business_rule_metadata --------------------------------------------------------------------
-- Added after initial release: formal, evaluatable business rules (e.g.
-- "Active Customer = order in the last 90 days"), sequenced deliberately
-- right before sql_agent.py per the adopted maturity roadmap (see
-- -- an eventual NL2SQL/agent layer needs a governed
-- vocabulary of business logic to draw on, not just column names.
--
-- Attaches to a business_glossary term (glossary_id), not directly to a
-- table -- the glossary term "Active Customer" and the rule that computes
-- it are two views of the same business concept, not disconnected records.
-- `table_id` records which single table the rule evaluates against.
--
-- Deliberately scoped to SINGLE-TABLE rules for now: `rule_type` is a real
-- column (not hardcoded) so cross-table/joined rules can be added later
-- without a migration, but only 'single_table' is implemented today.
--
-- `conditions` is a JSON array of structured condition objects (ANDed
-- together), e.g.:
--   [{"column": "order_date", "operator": "gte", "value": 90, "value_type": "days_ago"}]
-- Deliberately NOT a raw SQL predicate string typed into a UI field -- see
-- business_rules.py's module docstring for why (a free-text WHERE clause
-- from a form would be a direct SQL-injection surface against a customer's
-- live database; structured, validated conditions are safely composed into
-- parameterized SQL instead, never spliced from raw user text).
CREATE TABLE IF NOT EXISTS business_rule_metadata (
    rule_id        TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    glossary_id    TEXT NOT NULL REFERENCES business_glossary (glossary_id) ON DELETE CASCADE,
    table_id       TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    rule_name      TEXT NOT NULL,
    description    TEXT,
    rule_type      TEXT NOT NULL DEFAULT 'single_table',  -- only 'single_table' implemented; 'cross_table' reserved for later
    conditions     TEXT NOT NULL,  -- JSON array of structured conditions, ANDed together
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- business_rules.py's own docstring used to say
-- "Rules are human-authored... there's no suggest->review->freeze cycle
-- here" -- true until suggest_business_rules.py. Mirrors
-- metric_metadata pattern exactly: DEFAULT TRUE so every existing,
-- already-human-authored rule is unaffected; a newly LLM-suggested rule
-- explicitly sets this FALSE on insert, same as create_metric()'s
-- is_reviewed/ai_eligible extension.
ALTER TABLE business_rule_metadata ADD COLUMN IF NOT EXISTS is_reviewed BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE business_rule_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE business_rule_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_business_rule_metadata_glossary ON business_rule_metadata (glossary_id);
CREATE INDEX IF NOT EXISTS ix_business_rule_metadata_table ON business_rule_metadata (table_id);

DROP TRIGGER IF EXISTS trg_business_rule_metadata_updated_at ON business_rule_metadata;
CREATE TRIGGER trg_business_rule_metadata_updated_at
    BEFORE UPDATE ON business_rule_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 6.7 business_rule_execution --------------------------------------------------------------------
-- Append-only evaluation history -- same "never overwrite, preserve trend
-- over time" pattern as profiling_results/etl_run_logs. One row per
-- evaluation run of one rule, against real source data at that point in time.
CREATE TABLE IF NOT EXISTS business_rule_execution (
    execution_id      BIGSERIAL PRIMARY KEY,
    rule_id           TEXT NOT NULL REFERENCES business_rule_metadata (rule_id) ON DELETE CASCADE,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    matched_row_count BIGINT,
    total_row_count   BIGINT,
    match_pct         NUMERIC,
    status            TEXT NOT NULL,  -- 'success' or 'error'
    error_message     TEXT,
    executed_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_business_rule_execution_rule ON business_rule_execution (rule_id);


-- =============================================================================
-- 7. RAG / KNOWLEDGE
-- =============================================================================

-- 7.1 document_metadata -------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS document_metadata (
    document_id             TEXT PRIMARY KEY,
    tenant_id               TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    document_name           TEXT NOT NULL,
    document_type           TEXT,     -- PDF, DOCX, TXT, HTML
    source_location         TEXT,
    source_system           TEXT,     -- SharePoint, S3, filesystem
    business_domain         TEXT,
    description             TEXT,
    security_classification TEXT,
    version                 TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    active_flag             BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS ix_document_metadata_tenant ON document_metadata (tenant_id);

DROP TRIGGER IF EXISTS trg_document_metadata_updated_at ON document_metadata;
CREATE TRIGGER trg_document_metadata_updated_at
    BEFORE UPDATE ON document_metadata
    FOR EACH ROW EXECUTE FUNCTION byod_set_updated_at();

-- 7.2 document_chunk_metadata ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS document_chunk_metadata (
    chunk_id          TEXT PRIMARY KEY,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    document_id       TEXT NOT NULL REFERENCES document_metadata (document_id) ON DELETE CASCADE,
    chunk_sequence    INTEGER NOT NULL,
    chunk_text        TEXT,
    page_number       INTEGER,
    section_name      TEXT,
    embedding_id      TEXT,
    token_count       INTEGER,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (document_id, chunk_sequence)
);

CREATE INDEX IF NOT EXISTS ix_document_chunk_metadata_document ON document_chunk_metadata (document_id);


-- =============================================================================
-- 8. AI AGENT
-- =============================================================================

-- 8.1 ai_query_log -------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ai_query_log (
    query_id             TEXT PRIMARY KEY,
    tenant_id            TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    user_id              TEXT,
    question             TEXT,
    intent               TEXT,        -- SQL, RAG, hybrid, clarification
    generated_sql        TEXT,
    executed_sql         TEXT,
    tables_used          TEXT,
    documents_used       TEXT,
    model_name           TEXT,
    status               TEXT,        -- success, failure, blocked
    execution_time_ms    BIGINT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- the technical reason of a failed / refused query (driver text, SQL) -- for administrators;
-- the answer shown to the person carries plain words and a server-log reference instead.
ALTER TABLE ai_query_log ADD COLUMN IF NOT EXISTS error_detail TEXT;

CREATE INDEX IF NOT EXISTS ix_ai_query_log_tenant ON ai_query_log (tenant_id);
CREATE INDEX IF NOT EXISTS ix_ai_query_log_user ON ai_query_log (user_id);

-- 8.2 ai_feedback ----------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ai_feedback (
    feedback_id       TEXT PRIMARY KEY,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    query_id          TEXT NOT NULL REFERENCES ai_query_log (query_id) ON DELETE CASCADE,
    user_id           TEXT,
    rating            INTEGER CHECK (rating BETWEEN 1 AND 5),
    feedback_text     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_ai_feedback_query ON ai_feedback (query_id);


-- (Enterprise table 'data_access_policy' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- =============================================================================
-- 10. TRANSFORMATION LAYER (Phase 3.5, see)
-- =============================================================================
-- A transformed/resultant table is a normal table_metadata/column_metadata
-- asset (see the two new table_metadata columns below), identical in kind
-- to a discovered source table -- no separate catalog. This section only
-- adds HOW it was produced (transformation_metadata) and WHAT HAPPENED
-- each time it ran (transformation_run). Deliberately NOT added:
-- transformation_type/join_condition/filter/expression columns -- the SQL
-- in source_definition already expresses all of that.

-- Two new columns on table_metadata -- placed here (not directly under
-- table_metadata's own CREATE TABLE block in section 2) purely because
-- this is where the concept they describe is introduced and explained;
-- there's no forward-reference dependency forcing this placement the way
-- there was for table_metadata.layer_id.
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS asset_type TEXT NOT NULL DEFAULT 'SOURCE';  -- SOURCE | TRANSFORMED
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS schema_source TEXT DEFAULT 'SOURCE';         -- SOURCE | TRANSFORMATION | TARGET (table-level; column-level provenance not needed yet)
-- set when connection_metadata.retention_days is
-- reached (or =0, immediately) and the landed Parquet/Iceberg data for
-- this table has been purged after profiling+DQ. NULL means either
-- retained, or never purged.
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS data_purged_at TIMESTAMPTZ;
-- when this table's data last landed -- the reference
-- point retention_days counts from. Populated from the same event
-- etl_run_logs already records (table_id/dateandtime/status), duplicated
-- here as a fast, direct column (same reasoning as data_purged_at
-- itself) rather than a MAX() query against etl_run_logs on every sweep.
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS last_landed_at TIMESTAMPTZ;
-- table tier of the retention cascade -- the rare
-- per-table exception (e.g. one specific table in an otherwise
-- fast-purging bronze layer that genuinely needs to be kept). Wins over
-- every other tier when set.
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS retention_days_override INTEGER;

-- (Enterprise table 'transformation_metadata' omitted)
-- (Enterprise table 'transformation_ddl' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'transformation_run' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- 10.3 connection_role (Phase 3.5 "Asset Building", see
-- SOURCE: can be discovered, read, ingested from, and can carry
-- target_connection_id. TARGET: must never be discovered as an ingestion
-- origin, but can receive landed/transformed data and be
-- profiled/DQ'd/governed once a real asset exists there. NOT mutually
-- exclusive forever -- SOURCE_AND_TARGET is deliberately left out of this
-- CHECK constraint for now: adding it later is a
-- one-line CHECK change, whereas building broader support prematurely is
-- not. Existing rows default to SOURCE -- correct for
-- every real connection created before this column existed, since target
-- connections didn't exist as a concept until now.
ALTER TABLE connection_metadata ADD COLUMN IF NOT EXISTS connection_role TEXT NOT NULL DEFAULT 'SOURCE';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'ck_connection_metadata_role'
    ) THEN
        ALTER TABLE connection_metadata
            ADD CONSTRAINT ck_connection_metadata_role CHECK (connection_role IN ('SOURCE', 'TARGET'));
    END IF;
END $$;

-- REVERSED: multiple TARGET connections per tenant
-- are now legitimate -- different data_layer rows may each have their
-- own target_connection_id, and layers MAY share a connection or each
-- have a distinct one, tenant's choice. The one-target-per-tenant
-- constraint below is DROPPED entirely, not narrowed
-- -- confirmed explicitly ("no successor constraint... clean drop, fresh
-- start"), since nothing exists in any real environment yet to migrate.
DROP INDEX IF EXISTS ux_connection_metadata_one_target_per_tenant;

CREATE INDEX IF NOT EXISTS ix_connection_metadata_role ON connection_metadata (connection_role);

-- =============================================================================
-- Provenance: WHO reviewed/approved something and WHEN, not just the
-- current TRUE/FALSE state. Closes a real gap: before this, "who approved
-- orders.total_amount for NL2SQL, and when" had no answer anywhere in the
-- schema -- is_reviewed/ai_approved_* recorded the current state only.
--
-- Fast-access columns here (queryable in one row, no join/audit-log scan
-- needed for "who reviewed this right now") are paired with the full
-- append-only history in governance_audit_log below -- current-state
-- columns for quick reads, audit log for the complete trail.
-- =============================================================================
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_analytics_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_analytics_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_nl2sql_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_nl2sql_at TIMESTAMPTZ;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_rag_by TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS ai_approved_rag_at TIMESTAMPTZ;

ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE semantic_table_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

-- (step 2, safe joins): every join candidate MEASURED with deterministic SQL -- the latest
-- result on the row, every measurement kept in relationship_measurement. `cardinality` stays what a person set (or,
-- for an unreviewed candidate, what was measured -- it used to be assumed "N:1"); `measured_cardinality` is the data's.
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS match_rate DOUBLE PRECISION;
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS null_rate DOUBLE PRECISION;
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS measured_cardinality TEXT;
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS enforced BOOLEAN;
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS join_tier TEXT;        -- database / proposed / question / cross_connection
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS join_tier_reason TEXT;
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS match_flag TEXT;       -- match_rate_fell
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS measured_at TIMESTAMPTZ;
-- (.13): a MULTI-column foreign key -- every (source, target) column pair in
-- order, so the join is measured on all its columns together (NULL = a one-column relationship, as before)
ALTER TABLE table_relationship_metadata ADD COLUMN IF NOT EXISTS column_pairs JSONB;

CREATE TABLE IF NOT EXISTS relationship_measurement (
    measurement_id   BIGSERIAL PRIMARY KEY,
    tenant_id        TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    relationship_id  TEXT NOT NULL REFERENCES table_relationship_metadata (relationship_id) ON DELETE CASCADE,
    measured_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    child_rows       BIGINT,
    child_non_null   BIGINT,
    child_distinct   BIGINT,
    matched_rows     BIGINT,
    parent_rows      BIGINT,
    parent_distinct  BIGINT,
    match_rate       DOUBLE PRECISION,
    null_rate        DOUBLE PRECISION,
    cardinality      TEXT,
    enforced         BOOLEAN,
    join_tier        TEXT,
    reason           TEXT,
    run_by           TEXT
);
CREATE INDEX IF NOT EXISTS ix_relationship_measurement_rel ON relationship_measurement (relationship_id, measured_at);

-- (Enterprise table 'tenant_data_key' omitted)
-- A person's choice per column (deterministic / randomized / none), with the reason; NULL = derived.
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS pii_encryption TEXT;
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS pii_encryption_reason TEXT;

-- (step 2, landing into Raw): a column the customer left out of landing -- never read, never
-- copied (not merely hidden). FALSE = landed (the default: what is discovered and active is in scope).
ALTER TABLE column_metadata ADD COLUMN IF NOT EXISTS land_excluded BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE column_metadata ADD COLUMN IF NOT EXISTS land_excluded_reason TEXT;

-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'layer_query' omitted)
-- (Enterprise table 'layer_query_version' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'quarantine_decision' omitted)
-- (the scheduler, item 1): the workspace's own time zone (NULL = BYOD_TIME_ZONE, else UTC);
-- one row per schedule (state in the database: next run, paused, stopped for a person) and per run (its steps).
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS time_zone TEXT;
-- (Enterprise table 'schedule' omitted)
-- (Enterprise table 'sched_run' omitted)
-- (Enterprise table 'alert' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'erasure_request' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (merge and entity matching, M1, item 2): an ENTITY and its key rules as signed-off versions;
-- (Enterprise table 'merge_entity' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'merge_entity_version' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'layer_run_log' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (the model per purpose): this workspace's model for one consultant-path purpose; none = the
-- environment's settings (nothing changes until someone chooses).
CREATE TABLE IF NOT EXISTS model_choice (
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    purpose           TEXT NOT NULL CHECK (purpose IN ('understanding', 'layer_sql', 'entity_proposals')),
    model             TEXT NOT NULL,
    reasoning_effort  TEXT NOT NULL CHECK (reasoning_effort IN ('none', 'low', 'medium', 'high')),
    max_tokens        INTEGER NOT NULL,
    reason            TEXT NOT NULL,
    set_by            TEXT NOT NULL,
    set_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, purpose)
);
-- (Enterprise table 'merge_review' omitted)
-- (Enterprise table 'merge_master_retired' omitted)
-- (Enterprise table 'layer_query_comment' omitted)
-- Full append-only provenance trail. One row per governance-relevant action
-- (semantic review, AI-approval grant/revoke, relationship confirm/reject,
-- ownership set, policy created), regardless of which table the fast-access
-- columns above live on -- this is the single place to answer "show me
-- everything that happened to this column," not five different tables.
CREATE TABLE IF NOT EXISTS governance_audit_log (
    audit_id      BIGSERIAL PRIMARY KEY,
    tenant_id     TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id      TEXT REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name   TEXT,
    action        TEXT NOT NULL,   -- e.g. 'semantic_reviewed', 'ai_approved_nl2sql', 'ai_revoked_rag',
                                    -- 'relationship_confirmed', 'relationship_rejected',
                                    -- 'ownership_set', 'policy_created', 'policy_revoked'
    actor         TEXT NOT NULL,   -- who/what performed the action; 'system' for automated suggestions
    details       TEXT,            -- free-text context (e.g. old/new value)
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_governance_audit_log_table ON governance_audit_log (table_id);
CREATE INDEX IF NOT EXISTS ix_governance_audit_log_tenant ON governance_audit_log (tenant_id);

COMMIT;

-- =============================================================================
-- Seed data — profiling_attributes (Section 5.1 examples from the doc)
-- =============================================================================
INSERT INTO profiling_attributes (attribute_id, attribute_name, attribute_description, attribute_type, is_active)
VALUES
    ('null_count',     'null_count',     'Count of NULL values in the column',              'numeric', TRUE),
    ('distinct_count', 'distinct_count', 'Count of distinct values in the column',           'numeric', TRUE),
    ('mean_value',     'mean_value',     'Arithmetic mean of the column values',             'numeric', TRUE),
    ('median_value',   'median_value',   'Median value of the column',                        'numeric', TRUE),
    ('min_value',      'min_value',      'Minimum value of the column',                       'numeric', TRUE),
    ('max_value',      'max_value',      'Maximum value of the column',                       'numeric', TRUE),
    ('stddev_value',   'stddev_value',   'Standard deviation of the column values',           'numeric', TRUE),
    ('min_length',     'min_length',     'Minimum string length observed in the column',      'string',  TRUE),
    ('max_length',     'max_length',     'Maximum string length observed in the column',      'string',  TRUE),
    ('avg_length',     'avg_length',     'Average string length observed in the column',      'string',  TRUE),
    ('row_count',      'row_count',      'Total rows sampled for the table this column belongs to (needed to turn null_count into a completeness percentage)', 'numeric', TRUE)
ON CONFLICT (attribute_id) DO NOTHING;

-- distinct_values -- added as its own block, not
-- folded into the original seed list above, so this addition stays a
-- clean, isolated diff. Deliberately gated (see profiling.py's
-- LOW_CARDINALITY_THRESHOLD comment) -- the only profiling_attributes
-- row whose capture depends on tenant llm_mode, unlike every other
-- metric above which has never been gated.
INSERT INTO profiling_attributes (attribute_id, attribute_name, attribute_description, attribute_type, is_active)
VALUES
    ('distinct_values', 'distinct_values', 'For columns with only a few different values (20 or fewer): the list of values seen. Kept only when the workspace''s AI setting allows sample values; no other measure on this page depends on that setting', 'list', TRUE)
ON CONFLICT (attribute_id) DO NOTHING;

-- profiled from a SAMPLE (the paid platforms) -- value = the platform's estimate of the whole
-- table's rows, or empty. The facts layer never builds a fact from such results; it computes exact ones instead.
INSERT INTO profiling_attributes (attribute_id, attribute_name, attribute_description, attribute_type, is_active)
VALUES
    ('sampled', 'sampled', 'Marks results worked out from a sample of rows rather than the whole table (used on paid platforms, to keep their cost down); the value is the platform''s estimate of the table''s total rows, or empty', 'flag', TRUE)
ON CONFLICT (attribute_id) DO NOTHING;

-- the two descriptions above used to show internal names on the Reference page ('llm_mode',
-- a decision-log reference). The INSERTs never update an existing row, so an existing database gets the plain
-- wording here -- only where the row still holds the exact old text (a description someone changed is kept).
UPDATE profiling_attributes SET attribute_description = 'For columns with only a few different values (20 or fewer): the list of values seen. Kept only when the workspace''s AI setting allows sample values; no other measure on this page depends on that setting'
 WHERE attribute_id = 'distinct_values' AND attribute_description = 'For low-cardinality columns only (<=20 distinct values): the actual set of distinct values observed, as a JSON array -- gated by tenant llm_mode=METADATA_AND_SAMPLES, unlike every other metric in this table';
UPDATE profiling_attributes SET attribute_description = 'Marks results worked out from a sample of rows rather than the whole table (used on paid platforms, to keep their cost down); the value is the platform''s estimate of the table''s total rows, or empty'
 WHERE attribute_id = 'sampled' AND attribute_description = 'These results come from a sample of row_count rows (a paid platform, DECISIONS.md #358/#362); the value is the platform''s estimate of the whole table''s rows, or empty';

-- =============================================================================
-- tenant/connection/table/column-configurable
-- low-cardinality threshold for distinct-value capture.
-- All four tiers nullable -- NULL means "defer to the next tier up" --
-- and metadata.get_effective_low_cardinality_threshold() is the SINGLE
-- place this cascade resolves (column -> table -> connection -> tenant),
-- mirroring the existing target_connection_id/storage_format cascade's
-- shape, extended with a column tier for the first time. The code
-- constant profiling.LOW_CARDINALITY_THRESHOLD=20 remains the final
-- deployment-wide fallback when nothing is set anywhere.
-- metadata.MAX_LOW_CARDINALITY_THRESHOLD=50 is a hard ceiling enforced
-- in code at both write time (the setters in metadata.py) and resolve
-- time (a defensive clamp) -- no tier may push distinct_values capture,
-- already the most governance-sensitive metric this project computes,
-- past a near-full-enumeration size.
-- =============================================================================
ALTER TABLE semantic_column_metadata ADD COLUMN IF NOT EXISTS low_cardinality_threshold INTEGER;
ALTER TABLE table_metadata ADD COLUMN IF NOT EXISTS low_cardinality_threshold INTEGER;
ALTER TABLE connection_metadata ADD COLUMN IF NOT EXISTS low_cardinality_threshold INTEGER;

-- the credential model beyond passwords. The SECRET fields of a login method other than a
-- password (a key pair's private key and passphrase, a service principal's client secret, a token) as ONE
-- encrypted value ('enc::' + Fernet, the same key as passwords; never stored unencrypted). The method itself is
-- in authentication_type (empty = password); its non-secret fields in username / options.login; a password stays
-- in password. Written only by connections.py (admin only); read only by source.py when opening a connection.
ALTER TABLE connection_metadata ADD COLUMN IF NOT EXISTS credential_secret TEXT;

-- retention_days is declared in CREATE TABLE connection_metadata above, but a
-- database whose table existed BEFORE that line was added never got it -- CREATE TABLE IF NOT EXISTS adds no
-- columns -- so on such a database the connection tier of the retention cascade silently did not exist and
-- the Connections page's retention button failed. Added here; NULL = not set, exactly what its absence meant.
ALTER TABLE connection_metadata ADD COLUMN IF NOT EXISTS retention_days INTEGER;
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS default_low_cardinality_threshold INTEGER;

-- =============================================================================
-- real bug found by actually running facts_layer.py
-- against a real database for the first time -- _upsert_fact()'s
-- "does this fact already exist" lookup keyed only on (tenant_id,
-- fact_type, table_id, column_name). For a column that produces BOTH a
-- min_max fact and a distinct_values fact (fact_type='profile' for
-- both, same table_id/column_name), the second write found the first
-- write's row as "existing" and silently overwrote it -- one of the two
-- facts was always lost, even though the caller's created-counter
-- incremented for both. fact_subtype is the missing discriminator,
-- included in both the lookup and the insert -- 'row_count' | 'min_max'
-- | 'distinct_values' this round, open-ended TEXT (not CHECK-
-- constrained) for the same reason fact_type itself is open-ended.
-- =============================================================================
ALTER TABLE intelligence_fact ADD COLUMN IF NOT EXISTS fact_subtype TEXT;

-- =============================================================================
-- ai_prompt_log -- a real, queryable audit trail of
-- exactly what was sent to the LLM on every real chat_llm.call_chat()
-- invocation that opts in (log_context passed). Raised directly by the
-- user after asking "are we sure samples are actually being passed" --
-- code review alone left room for doubt; this makes it directly
-- verifiable at runtime, not just inferable from reading the source.
-- context_manifest is a structured JSON summary (which real context
-- pieces were included: sample values, glossary terms, business rules,
-- confirmed metrics, tags, min/max) -- kept SEPARATE from the raw
-- user_prompt text (which also gets stored) specifically so "was
-- governed evidence actually used" is answerable with a plain query,
-- not by re-parsing prompt text. Governance note, stated directly: this
-- table can and will contain real sample VALUES when sample_data_
-- consent is TRUE -- the exact same values already permitted
-- to reach the LLM in the first place; this creates no NEW category of
-- exposure, just a second, audit-only location for values already
-- governed and already sent.
-- =============================================================================
CREATE TABLE IF NOT EXISTS ai_prompt_log (
    log_id              TEXT PRIMARY KEY,
    tenant_id           TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    purpose             TEXT NOT NULL,   -- 'description_generation' | 'suggest_metrics' | 'suggest_glossary_terms' | 'suggest_business_rules' | open-ended, same posture as fact_type/action elsewhere
    table_id            TEXT REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name         TEXT,
    provider            TEXT,
    model               TEXT,
    system_prompt       TEXT,
    user_prompt         TEXT NOT NULL,
    context_manifest    JSONB,           -- structured: {"sample_values": [...] | null, "glossary_terms": [...], "business_rules": [...], "confirmed_metrics": [...], "tags": [...] | null, "min_max": [lo, hi] | null, ...}
    response_text        TEXT,
    tokens              INTEGER,
    cost_usd            NUMERIC,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ai_prompt_log_tenant ON ai_prompt_log (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_prompt_log_table ON ai_prompt_log (table_id, column_name);

-- =============================================================================
-- Job 3a (Analytical Facts, bounded single-table
-- combinatorics -- original Job 3 design, split out by).
-- fact_key is a stable, deterministic identity for a fact whose natural
-- key can't be expressed by (fact_type, fact_subtype, first source)
-- alone: one grouping-key column produces one fact PER MEASURE, all
-- sharing the same fact_type/fact_subtype/first source -- exactly the
-- collision class already hit once for Profile Facts. Shape:
-- 'analytical:<table_id>:<dimension_column>:<measure_column or *>'.
-- NULL for Profile Facts (their existing lookup is unchanged, not
-- migrated). Partial unique index enforces it at the database level, not
-- just in code.
-- =============================================================================
ALTER TABLE intelligence_fact ADD COLUMN IF NOT EXISTS fact_key TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS ux_intelligence_fact_tenant_key
    ON intelligence_fact (tenant_id, fact_key) WHERE fact_key IS NOT NULL;

-- =============================================================================
-- answer-time staleness ceiling for facts
-- freshness design, never built until now). A fact whose computed_at is
-- older than its type's limit is NOT served: fact_bypass falls through to
-- normal (live) answering; a stale metric value is recomputed live, or
-- refused with its age. One row per (tenant, fact_type):
--   no row                 -> deployment default (facts_layer.DEFAULT_MAX_AGE_HOURS)
--   row, max_age_hours N   -> N hours (validated 1..8784, i.e. up to a year)
--   row, max_age_hours NULL-> explicitly no limit for this tenant/type
-- A table, not tenant_metadata columns, so a new fact type (Job 3b) needs no
-- schema change. fact_type is open-ended TEXT, same as intelligence_fact.fact_type.
-- =============================================================================
CREATE TABLE IF NOT EXISTS fact_freshness_config (
    tenant_id       TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    fact_type       TEXT NOT NULL,
    max_age_hours   INTEGER,
    updated_by      TEXT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, fact_type)
);

-- =============================================================================
-- facts-first answer routing.
-- =============================================================================

-- Per-tenant routing config. No row = deployment defaults
-- (policy fact_router.DEFAULT_POLICY = facts_only; thresholds
-- from fact_router.py). Mirrors
-- fact_freshness_config shape: one row per tenant, NULL = "use default".
CREATE TABLE IF NOT EXISTS fact_routing_config (
    tenant_id              TEXT PRIMARY KEY
                           REFERENCES tenant_metadata(tenant_id) ON DELETE CASCADE,
    answer_policy          TEXT NOT NULL DEFAULT 'facts_only'
                           CHECK (answer_policy IN ('facts_first', 'facts_only', 'sql_first')),
    fact_bypass_similarity NUMERIC(5,4)
                           CHECK (fact_bypass_similarity IS NULL OR fact_bypass_similarity BETWEEN 0 AND 1),
    fact_floor_similarity  NUMERIC(5,4)
                           CHECK (fact_floor_similarity IS NULL OR fact_floor_similarity BETWEEN 0 AND 1),
    -- TRUE = never answer directly from similarity alone; every match goes
    -- through the checked answer step (calibration found no safe bypass).
    direct_bypass_disabled BOOLEAN NOT NULL DEFAULT FALSE,
    calibrated_at          TIMESTAMPTZ,
    calibration_report     JSONB,   -- fact_calibration.evaluate() output that set the thresholds
    updated_by             TEXT,
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (fact_floor_similarity IS NULL OR fact_bypass_similarity IS NULL
           OR fact_floor_similarity <= fact_bypass_similarity)
);

-- the column default must match fact_router.DEFAULT_POLICY
-- (changed the code default to facts_only; this column still said
-- facts_first, so any insert that omitted answer_policy would have silently
-- opted a tenant into live SQL fallback). CREATE TABLE IF NOT EXISTS is a
-- no-op on an existing table, so existing databases need this explicitly.
-- Idempotent. Changes the DEFAULT only -- existing rows keep their policy.
ALTER TABLE fact_routing_config ALTER COLUMN answer_policy SET DEFAULT 'facts_only';

-- One row per question routed. Real-traffic source for step 6's hit-rate
-- re-measure, and the fact_miss list that tells us which Job 3b
-- materializations are worth building.
CREATE TABLE IF NOT EXISTS fact_answer_log (
    log_id         BIGSERIAL PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata(tenant_id) ON DELETE CASCADE,
    question       TEXT NOT NULL,
    answer_policy  TEXT NOT NULL,
    route_action   TEXT NOT NULL CHECK (route_action IN
                   -- (live-tested fix): must match fact_router.Route.action
                   -- exactly ('adjudicate', not 'adjudicated_fact' -- caught by a real insert
                   -- failing against live Postgres, silently swallowed by log_fact_routing's
                   -- own fail-safe wrapper until logging was checked directly).
                   ('direct_metric', 'direct_fact', 'adjudicate', 'sql', 'decline')),
    mode           TEXT,            -- metric_bypass | fact_bypass | single_table | multi_table
    match_kind     TEXT,            -- direct | direct_narrated | adjudicated
    chosen_ids     TEXT[],          -- fact_ids / metric_id actually used
    candidates     JSONB,           -- [{kind,id,similarity}] top-k considered
    check_reason   TEXT,            -- fact_answer_check reason when adjudication ran
    is_fact_miss   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_fact_answer_log_tenant_time
    ON fact_answer_log (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_fact_answer_log_misses
    ON fact_answer_log (tenant_id, created_at DESC) WHERE is_fact_miss;

-- (real gap, caught by a live insert, not by review): an
-- earlier version of this constraint listed 'adjudicated_fact', but
-- fact_router.Route.action actually produces 'adjudicate'. CREATE TABLE IF
-- NOT EXISTS above is a no-op on an already-existing table, so a tenant that
-- applied that version needs this explicit fix, using the project's own
-- ADD-CONSTRAINT-IF-MISSING helper (schema.sql's own precedent, e.g.
-- ck_connection_metadata_role).
ALTER TABLE fact_answer_log DROP CONSTRAINT IF EXISTS fact_answer_log_route_action_check;
SELECT byod_add_constraint_if_missing(
    'fact_answer_log', 'ck_fact_answer_log_route_action',
    'ALTER TABLE fact_answer_log ADD CONSTRAINT ck_fact_answer_log_route_action ' ||
    'CHECK (route_action IN (''direct_metric'', ''direct_fact'', ''adjudicate'', ''sql'', ''decline''))'
);

-- =============================================================================
-- implementation runner state, DB-backed.
-- =============================================================================
-- no second place for them to disagree.

CREATE TABLE IF NOT EXISTS implementation_run_state (
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata(tenant_id) ON DELETE CASCADE,
    step_id        TEXT NOT NULL,   -- matches run_implementation.ps1's step ids 1:1 (see implementation_runner.py STEPS)
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'in_progress', 'awaiting_human', 'success', 'failed')),
    phase          TEXT,            -- review steps only: generated | reviewed | applied
    attempt_count  INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    workbook_path  TEXT,            -- review steps: where the generated .xlsx was written
    started_at     TIMESTAMPTZ,
    finished_at    TIMESTAMPTZ,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, step_id)
);

-- One row per log line, so a person can close the browser tab mid-run and
-- reopen it later to the full history -- not just whatever an in-memory
-- buffer still happened to hold. run_id groups lines from one invocation
-- (a retry starts a new run_id but the same step rows above are reused/
-- updated in place, matching the .ps1 version's own step-level, not
-- run-level, granularity).
CREATE TABLE IF NOT EXISTS implementation_run_log (
    log_id      BIGSERIAL PRIMARY KEY,
    tenant_id   TEXT NOT NULL REFERENCES tenant_metadata(tenant_id) ON DELETE CASCADE,
    run_id      TEXT NOT NULL,
    step_id     TEXT,
    level       TEXT NOT NULL DEFAULT 'INFO',
    line        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_implementation_run_log_tenant_time
    ON implementation_run_log (tenant_id, log_id);

-- One row per tenant: is a run currently active, so a second browser tab
-- (or a page refresh) can't start a second overlapping run. Advisory-lock
-- style via a plain row rather than pg_advisory_lock, so it's visible in
-- ordinary SQL and survives a describing query, not just a live connection.
CREATE TABLE IF NOT EXISTS implementation_run_lock (
    tenant_id    TEXT PRIMARY KEY REFERENCES tenant_metadata(tenant_id) ON DELETE CASCADE,
    run_id       TEXT NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =============================================================================
-- reference (pre-built) glossary + reviewed glossary mappings
-- =============================================================================
-- (1) glossary_term_mapping gains a review state (finding). Until now
-- only TERMS were reviewed; a link from an already-confirmed term to a table/
-- column was live the moment it was written. Pre-approved reference terms make
-- that the common case, so the gate moves to the link itself.
-- Added with DEFAULT 'confirmed' so every EXISTING row is backfilled as
-- confirmed (they were all live before this change -- nothing changes for
-- them), then the default is switched to 'pending': a writer that forgets to
-- set status can only ever create a link that nothing uses (lesson
-- a default lives in the SQL too).
ALTER TABLE glossary_term_mapping ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'confirmed';
ALTER TABLE glossary_term_mapping ALTER COLUMN status SET DEFAULT 'pending';
ALTER TABLE glossary_term_mapping ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'human';
ALTER TABLE glossary_term_mapping ADD COLUMN IF NOT EXISTS confidence NUMERIC(4,3);
ALTER TABLE glossary_term_mapping ADD COLUMN IF NOT EXISTS reason TEXT;
ALTER TABLE glossary_term_mapping ADD COLUMN IF NOT EXISTS reviewed_by TEXT;
ALTER TABLE glossary_term_mapping ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
SELECT byod_add_constraint_if_missing(
    'glossary_term_mapping', 'ck_glossary_term_mapping_status',
    'ALTER TABLE glossary_term_mapping ADD CONSTRAINT ck_glossary_term_mapping_status ' ||
    'CHECK (status IN (''pending'', ''confirmed'', ''rejected''))'
);
SELECT byod_add_constraint_if_missing(
    'glossary_term_mapping', 'ck_glossary_term_mapping_source',
    'ALTER TABLE glossary_term_mapping ADD CONSTRAINT ck_glossary_term_mapping_source ' ||
    'CHECK (source IN (''human'', ''llm'', ''deterministic''))'
);
SELECT byod_add_constraint_if_missing(
    'glossary_term_mapping', 'ck_glossary_term_mapping_confidence',
    'ALTER TABLE glossary_term_mapping ADD CONSTRAINT ck_glossary_term_mapping_confidence ' ||
    'CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1)'
);
CREATE INDEX IF NOT EXISTS ix_glossary_term_mapping_pending
    ON glossary_term_mapping (tenant_id, table_id) WHERE status = 'pending';

-- (Enterprise table 'reference_glossary_pack' omitted)
-- (Enterprise table 'reference_glossary_term' omitted)
-- (Enterprise table 'connection_glossary_pack' omitted)
-- (Enterprise table 'table_glossary_pack' omitted)
-- (Enterprise table 'reference_term_embedding' omitted)
-- (foreign key to the full-version table 'reference_glossary_term' omitted; the column stays, always empty)
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS reference_term_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS ux_business_glossary_reference_term
    ON business_glossary (tenant_id, reference_term_id) WHERE reference_term_id IS NOT NULL;
-- term_source gains 'reference'. The original CHECK was created inline by
-- ADD COLUMN, so it carries Postgres's auto-generated name.
ALTER TABLE business_glossary DROP CONSTRAINT IF EXISTS business_glossary_term_source_check;
SELECT byod_add_constraint_if_missing(
    'business_glossary', 'ck_business_glossary_term_source',
    'ALTER TABLE business_glossary ADD CONSTRAINT ck_business_glossary_term_source ' ||
    'CHECK (term_source IN (''human'', ''llm'', ''reference''))'
);

-- =============================================================================
-- workspace glossary terms as linker candidates.
-- =============================================================================
-- business_glossary gains the same three fields reference_glossary_term has,
-- so a term the tenant authors or bulk-inserts (via semantic.add_glossary_term
-- or direct SQL) is exact-match/type/table-vs-column aware, same as a pack
-- term. Same CHECK values, same defaults (any / column) as.
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS name_aliases TEXT;
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS data_kind TEXT NOT NULL DEFAULT 'any';
ALTER TABLE business_glossary ADD COLUMN IF NOT EXISTS applies_to TEXT NOT NULL DEFAULT 'column';
SELECT byod_add_constraint_if_missing(
    'business_glossary', 'ck_business_glossary_data_kind',
    'ALTER TABLE business_glossary ADD CONSTRAINT ck_business_glossary_data_kind ' ||
    'CHECK (data_kind IN (''numeric'', ''text'', ''date'', ''identifier'', ''boolean'', ''any''))'
);
SELECT byod_add_constraint_if_missing(
    'business_glossary', 'ck_business_glossary_applies_to',
    'ALTER TABLE business_glossary ADD CONSTRAINT ck_business_glossary_applies_to ' ||
    'CHECK (applies_to IN (''column'', ''table''))'
);

-- Per-tenant cache of embeddings for the tenant's OWN glossary terms -- the
-- workspace-term counterpart to platform-wide reference_term_embedding.
-- A separate table, not a repurposing of that one: reference_term_embedding's
-- FK targets reference_glossary_term, a platform-wide table these rows are
-- not part of, and the two are cached completely independently anyway.
CREATE TABLE IF NOT EXISTS glossary_term_embedding (
    glossary_id          TEXT NOT NULL REFERENCES business_glossary (glossary_id) ON DELETE CASCADE,
    embedding_provider   TEXT NOT NULL,
    embedding_model      TEXT NOT NULL,
    embedding_dimensions INTEGER NOT NULL,
    text_hash            TEXT NOT NULL,
    embedding_vector     VECTOR(1536),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (glossary_id, embedding_provider, embedding_model, embedding_dimensions)
);

-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- The one canonical shape of "authored content", used by the pack loader, the
-- standardizer AND hand-written ingestion SQL to compare like with like, so a
-- re-run of the same input is recognised as unchanged (principle: one
-- definition, not three copies that drift).
CREATE OR REPLACE FUNCTION byod_reference_term_authored(
    p_term TEXT, p_definition TEXT, p_synonyms TEXT, p_name_aliases TEXT, p_data_kind TEXT, p_applies_to TEXT
) RETURNS JSONB LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_build_object(
        'term', p_term, 'definition', p_definition, 'synonyms', p_synonyms,
        'name_aliases', p_name_aliases, 'data_kind', COALESCE(p_data_kind, 'any'),
        'applies_to', COALESCE(p_applies_to, 'column'))
$$;

-- Any change to a term's CONTENT by anything other than the standardizer
-- sends it back to 'pending' -- the loader, hand-written SQL and a manual
-- psql UPDATE are all covered, because the check lives in the database, not
-- in each writer. The standardizer is recognised by the fact that it always
-- sets a new standardized_at in the same UPDATE.
CREATE OR REPLACE FUNCTION byod_reference_term_restandardize() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.term, NEW.definition, NEW.synonyms, NEW.name_aliases, NEW.data_kind, NEW.applies_to)
         IS DISTINCT FROM
       (OLD.term, OLD.definition, OLD.synonyms, OLD.name_aliases, OLD.data_kind, OLD.applies_to)
       AND NEW.standardized_at IS NOT DISTINCT FROM OLD.standardized_at THEN
        NEW.standard_status := 'pending';
        NEW.standard_issues := NULL;
        NEW.standardized_at := NULL;
    END IF;
    RETURN NEW;
END;
$$;
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'reference_standardization_log' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- =============================================================================
-- / PACKS.md: concepts v2 (GLOSSARY_STANDARD.md section 2).
-- The v2 fields of a concept, named exactly as in the pack file, so a v2 file maps
-- one-to-one onto these columns whatever uploads it (uploading is the user's,
-- Filled for the EXISTING terms by standardize_reference_glossary.py.
--
-- v2 has its OWN status (concept_status) so the v1 gate stays exactly as it was:
-- the vocabulary keeps using every term whose standard_status = 'standardized';
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- The restandardize trigger, now also watching the v2 fields: an outside change to a v1 field sends the
-- term back to 'pending' exactly as before (and its v2 status too); an outside change to a v2 field sends
-- only its v2 status back to 'pending' (the term stays usable by the vocabulary). The standardizer is
-- still recognised by setting a new standardized_at in the same UPDATE.
CREATE OR REPLACE FUNCTION byod_reference_term_restandardize() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.standardized_at IS NOT DISTINCT FROM OLD.standardized_at THEN
        IF (NEW.term, NEW.definition, NEW.synonyms, NEW.name_aliases, NEW.data_kind, NEW.applies_to)
             IS DISTINCT FROM
           (OLD.term, OLD.definition, OLD.synonyms, OLD.name_aliases, OLD.data_kind, OLD.applies_to) THEN
            NEW.standard_status := 'pending';
            NEW.standard_issues := NULL;
            NEW.standardized_at := NULL;
            NEW.concept_status := 'pending';
        ELSIF (NEW.concept_kind, NEW.system_aliases, NEW.signature, NEW.code_list, NEW.conditions, NEW.relationships)
                IS DISTINCT FROM
              (OLD.concept_kind, OLD.system_aliases, OLD.signature, OLD.code_list, OLD.conditions, OLD.relationships) THEN
            NEW.concept_status := 'pending';
            NEW.concept_issues := NULL;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

-- =============================================================================
-- LLM-implementation visibility -- two tenant-facing views
-- over everything the suggestion pipeline can produce (glossary terms, glossary
-- links, metrics, business rules, analytical facts). Application code filters
-- by tenant_id like every other query in this project (principle #7); the
-- views themselves are cross-tenant, same posture as any other table.
-- One row shape (UNION ALL) so a person can see the whole pipeline's state in
-- one query instead of five separate ones -- direct answer to the user's
-- "why is my implementation not producing what I expect" class of question
-- (own lesson: real output should be visible, not inferred).
-- =============================================================================
CREATE OR REPLACE VIEW v_implementation_unresolved AS
SELECT g.tenant_id, 'glossary_term'::text AS item_type, g.glossary_id AS item_id,
       NULL::text AS table_id, NULL::text AS table_name, NULL::text AS column_name,
       g.term AS name, g.definition AS detail, g.term_source AS source,
       'pending'::text AS status, NULL::numeric AS confidence, g.created_at
FROM business_glossary g
WHERE g.is_reviewed = FALSE
UNION ALL
SELECT m.tenant_id, 'glossary_link', m.mapping_id,
       m.table_id, t.table_name, m.column_name,
       g.term, COALESCE(m.reason, g.definition), m.source,
       m.status, m.confidence, m.created_at
FROM glossary_term_mapping m
JOIN business_glossary g ON g.glossary_id = m.glossary_id
JOIN table_metadata t ON t.table_id = m.table_id
WHERE m.status = 'pending'
UNION ALL
SELECT mt.tenant_id, 'metric', mt.metric_id,
       mt.base_table_id, t.table_name, NULL::text,
       mt.metric_name, COALESCE(mt.business_description, mt.sql_expression), NULL::text,
       'pending'::text, NULL::numeric, mt.created_at
FROM metric_metadata mt
LEFT JOIN table_metadata t ON t.table_id = mt.base_table_id
WHERE mt.is_reviewed = FALSE
UNION ALL
SELECT r.tenant_id, 'business_rule', r.rule_id,
       r.table_id, t.table_name, NULL::text,
       r.rule_name, COALESCE(r.description, r.conditions), NULL::text,
       'pending'::text, NULL::numeric, r.created_at
FROM business_rule_metadata r
JOIN table_metadata t ON t.table_id = r.table_id
WHERE r.is_reviewed = FALSE
UNION ALL
SELECT f.tenant_id, 'analytical_fact', f.fact_id,
       s.table_id, t.table_name, s.column_name,
       f.fact_text, f.fact_text, NULL::text,
       'pending'::text, NULL::numeric, f.created_at
FROM intelligence_fact f
LEFT JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'profile_source'
LEFT JOIN table_metadata t ON t.table_id = s.table_id
WHERE f.fact_type = 'analytical' AND f.is_reviewed = FALSE;

CREATE OR REPLACE VIEW v_implementation_approved AS
SELECT g.tenant_id, 'glossary_term'::text AS item_type, g.glossary_id AS item_id,
       NULL::text AS table_id, NULL::text AS table_name, NULL::text AS column_name,
       g.term AS name, g.definition AS detail, g.term_source AS source,
       CASE WHEN g.active_flag THEN 'confirmed' ELSE 'rejected' END AS status,
       NULL::numeric AS confidence, g.reviewed_by, g.reviewed_at
FROM business_glossary g
WHERE g.is_reviewed = TRUE
UNION ALL
SELECT m.tenant_id, 'glossary_link', m.mapping_id,
       m.table_id, t.table_name, m.column_name,
       g.term, COALESCE(m.reason, g.definition), m.source,
       m.status, m.confidence, m.reviewed_by, m.reviewed_at
FROM glossary_term_mapping m
JOIN business_glossary g ON g.glossary_id = m.glossary_id
JOIN table_metadata t ON t.table_id = m.table_id
WHERE m.status IN ('confirmed', 'rejected')
UNION ALL
SELECT mt.tenant_id, 'metric', mt.metric_id,
       mt.base_table_id, t.table_name, NULL::text,
       mt.metric_name, COALESCE(mt.business_description, mt.sql_expression), NULL::text,
       CASE WHEN mt.active_flag THEN 'confirmed' ELSE 'rejected' END,
       NULL::numeric, mt.reviewed_by, mt.reviewed_at
FROM metric_metadata mt
LEFT JOIN table_metadata t ON t.table_id = mt.base_table_id
WHERE mt.is_reviewed = TRUE
UNION ALL
SELECT r.tenant_id, 'business_rule', r.rule_id,
       r.table_id, t.table_name, NULL::text,
       r.rule_name, COALESCE(r.description, r.conditions), NULL::text,
       CASE WHEN r.is_active THEN 'confirmed' ELSE 'rejected' END,
       NULL::numeric, r.reviewed_by, r.reviewed_at
FROM business_rule_metadata r
JOIN table_metadata t ON t.table_id = r.table_id
WHERE r.is_reviewed = TRUE
UNION ALL
SELECT f.tenant_id, 'analytical_fact', f.fact_id,
       s.table_id, t.table_name, s.column_name,
       f.fact_text, f.fact_text, NULL::text,
       CASE WHEN f.active_flag THEN 'confirmed' ELSE 'rejected' END,
       NULL::numeric, f.reviewed_by, f.reviewed_at
FROM intelligence_fact f
LEFT JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'profile_source'
LEFT JOIN table_metadata t ON t.table_id = s.table_id
WHERE f.fact_type = 'analytical' AND f.is_reviewed = TRUE;

-- (Enterprise table 'reference_pack_instructions' omitted)
-- (Enterprise table 'reference_metric' omitted)
-- (statement referencing an Enterprise table/column omitted)
CREATE OR REPLACE FUNCTION byod_reference_metric_authored(
    p_name TEXT, p_definition TEXT, p_synonyms TEXT, p_unit TEXT, p_expr TEXT, p_terms TEXT[]
) RETURNS JSONB LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_build_object('name', p_name, 'definition', p_definition, 'synonyms', p_synonyms,
        'unit_of_measure', p_unit, 'expression_template', p_expr, 'required_term_ids', to_jsonb(p_terms))
$$;

CREATE OR REPLACE FUNCTION byod_reference_metric_restandardize() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.name, NEW.definition, NEW.synonyms, NEW.unit_of_measure, NEW.expression_template, NEW.required_term_ids)
         IS DISTINCT FROM
       (OLD.name, OLD.definition, OLD.synonyms, OLD.unit_of_measure, OLD.expression_template, OLD.required_term_ids)
       AND NEW.standardized_at IS NOT DISTINCT FROM OLD.standardized_at THEN
        NEW.standard_status := 'pending';
        NEW.standard_issues := NULL;
        NEW.standardized_at := NULL;
    END IF;
    RETURN NEW;
END;
$$;
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'reference_analysis' omitted)
-- (statement referencing an Enterprise table/column omitted)
CREATE OR REPLACE FUNCTION byod_reference_analysis_authored(
    p_name TEXT, p_definition TEXT, p_synonyms TEXT, p_dim TEXT, p_measure TEXT, p_agg TEXT, p_phrasings TEXT[]
) RETURNS JSONB LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_build_object('name', p_name, 'definition', p_definition, 'synonyms', p_synonyms,
        'dimension_term_id', p_dim, 'measure_term_id', p_measure, 'aggregation', COALESCE(p_agg, 'count'),
        'question_phrasings', to_jsonb(COALESCE(p_phrasings, ARRAY[]::TEXT[])))
$$;

CREATE OR REPLACE FUNCTION byod_reference_analysis_restandardize() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.name, NEW.definition, NEW.synonyms, NEW.dimension_term_id, NEW.measure_term_id, NEW.aggregation, NEW.question_phrasings)
         IS DISTINCT FROM
       (OLD.name, OLD.definition, OLD.synonyms, OLD.dimension_term_id, OLD.measure_term_id, OLD.aggregation, OLD.question_phrasings)
       AND NEW.standardized_at IS NOT DISTINCT FROM OLD.standardized_at THEN
        NEW.standard_status := 'pending';
        NEW.standard_issues := NULL;
        NEW.standardized_at := NULL;
    END IF;
    RETURN NEW;
END;
$$;
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- Forward columns for Part 2's binder, added now so the design is documented
-- in the schema itself (same precedent as business_glossary.reference_term_id,
-- UNUSED until Part 2 wires suggest_metrics.py / the binder to set them.
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS metric_source TEXT NOT NULL DEFAULT 'human'
    CHECK (metric_source IN ('human', 'llm', 'reference'));
-- (foreign key to the full-version table 'reference_metric' omitted; the column stays, always empty)
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS reference_metric_id TEXT;
-- (foreign key to the full-version table 'reference_analysis' omitted; the column stays, always empty)
ALTER TABLE intelligence_fact ADD COLUMN IF NOT EXISTS reference_analysis_id TEXT;
ALTER TABLE intelligence_fact ADD COLUMN IF NOT EXISTS recommended BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS ix_intelligence_fact_recommended
    ON intelligence_fact (tenant_id) WHERE recommended;

-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- An outside change to a template (hand-written SQL, psql) sends it back to 'pending'; the tool is
-- recognised by setting a new template_at in the same UPDATE (the same pattern as the term trigger).
CREATE OR REPLACE FUNCTION byod_reference_template_repending() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.template IS DISTINCT FROM OLD.template AND NEW.template_at IS NOT DISTINCT FROM OLD.template_at THEN
        NEW.template_status := 'pending';
        NEW.template_issues := NULL;
    END IF;
    RETURN NEW;
END;
$$;
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (statement referencing an Enterprise table/column omitted)
-- =============================================================================
-- Job 3b, minimal viable cross-table metrics. A metric may
-- join AT MOST one other table, and only across a relationship someone has
-- CONFIRMED (table_relationship_metadata.is_reviewed = TRUE) -- never an
-- inferred one. Both columns are nullable; a metric with joined_table_id NULL
-- is the single-table metric this schema has always supported, unchanged.
-- =============================================================================
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS joined_table_id TEXT
    REFERENCES table_metadata (table_id) ON DELETE CASCADE;
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS join_relationship_id TEXT
    REFERENCES table_relationship_metadata (relationship_id) ON DELETE CASCADE;

-- =============================================================================
-- answer narration mode. A direct fact_bypass match
-- (similarity >= fact_bypass_similarity) used to always return the fact's
-- own stored fact_text verbatim -- correct, but a fixed sentence, never
-- adapted to the actual question and never combined with other relevant
-- facts, while a WEAKER (adjudicated) match got real LLM narration with
-- every number checked. This column lets a tenant choose how a direct
-- match is presented; NULL (the default row-less state, like every other
-- fact_routing_config column) means 'auto'.
-- =============================================================================
ALTER TABLE fact_routing_config ADD COLUMN IF NOT EXISTS narration_mode TEXT
    CHECK (narration_mode IS NULL OR narration_mode IN ('auto', 'llm', 'template'));

-- =============================================================================
-- a script step whose post_check finds real work was
-- produced NOTHING (e.g. check_facts_produced.py, total facts == 0) is now
-- recorded as 'success_empty', distinct from an ordinary 'success' -- so a
-- later resume can warn every time instead of silently treating an empty
-- result as done forever, indistinguishable from a real one.
-- =============================================================================
ALTER TABLE implementation_run_state DROP CONSTRAINT IF EXISTS implementation_run_state_status_check;
ALTER TABLE implementation_run_state ADD CONSTRAINT implementation_run_state_status_check
    CHECK (status IN ('pending', 'in_progress', 'awaiting_human', 'success', 'success_empty', 'failed'));

-- =============================================================================
-- glossary clarification questions. When the reference
-- glossary linker cannot bind a column (or table) to a pre-built term with
-- confidence -- the LLM says so itself, or its own confidence is below the
-- linker's bar -- it records a QUESTION for a person instead of proposing a
-- guess. The implementation run pauses on these (in human AND LLM mode) until
-- the answers come back through the review template.
--   options: JSON array [{"key":"A","cand_id":..,"kind":"reference"|"workspace",
--            "term":..,"definition":..}] -- the only terms an answer may pick.
--   status:  open -> applied (answer processed) | dismissed (question withdrawn)
--   answer:  an option key, 'none' (none of these fit) or 'skip' (can't say).
-- =============================================================================
CREATE TABLE IF NOT EXISTS glossary_clarification (
    clarification_id  TEXT PRIMARY KEY,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id          TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name       TEXT,  -- NULL: a table-level question
    proposed_cand_id  TEXT,  -- the linker's best guess, if it had one
    proposed_term     TEXT,
    proposed_confidence NUMERIC(4,3) CHECK (proposed_confidence IS NULL OR proposed_confidence BETWEEN 0 AND 1),
    options           JSONB NOT NULL DEFAULT '[]'::jsonb,
    reason            TEXT NOT NULL,
    question          TEXT NOT NULL,
    answer_format     TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'applied', 'dismissed')),
    answer            TEXT,
    answer_note       TEXT,
    applied_result    TEXT,
    source            TEXT NOT NULL DEFAULT 'llm' CHECK (source IN ('llm', 'low_confidence', 'deterministic')),
    asked_by          TEXT,
    answered_by       TEXT,
    answered_at       TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- at most one OPEN question per (table, column)
CREATE UNIQUE INDEX IF NOT EXISTS ux_glossary_clarification_open
    ON glossary_clarification (table_id, COALESCE(column_name, '')) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS ix_glossary_clarification_tenant ON glossary_clarification (tenant_id, status);

-- =============================================================================
-- LLM Consultant, Phase 1 -- "understand the
-- business". One row per consultant run on one connection: the schema
-- dossier it read (stored, with its hash and measured token size), the
-- model/settings used, and the structured business model it returned after
-- code validation. History is kept; the newest row per connection is the
-- current one. A run whose dossier hash and model match the newest 'ok' row
-- is not repeated unless forced (stored, not regenerated).
-- =============================================================================
CREATE TABLE IF NOT EXISTS consultant_business_model (
    model_run_id      TEXT PRIMARY KEY,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id     TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    dossier_hash      TEXT NOT NULL,
    dossier           JSONB NOT NULL,
    dossier_tokens    INTEGER,
    status            TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'dossier_only')),
    business_model    JSONB,
    validation        JSONB,        -- what code dropped from the model's answer, and why
    model             TEXT,
    reasoning_effort  TEXT,
    tokens            INTEGER,
    cost_usd          NUMERIC(12,6),
    error             TEXT,         -- for 'failed': the cause and what to fix
    created_by        TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_consultant_business_model_latest
    ON consultant_business_model (tenant_id, connection_id, created_at DESC);

-- =============================================================================
-- the workspace chat model's reasoning effort. NULL = not a
-- reasoning setting (a non-reasoning model, or let the model decide). When set,
-- chat_llm treats the model as a reasoning model from the first call: the
-- request uses max_completion_tokens with thinking HEADROOM added on top of the
-- answer length each caller asks for, so short answers are not starved.
-- =============================================================================
ALTER TABLE chat_provider_config ADD COLUMN IF NOT EXISTS reasoning_effort TEXT;
SELECT byod_add_constraint_if_missing(
    'chat_provider_config', 'ck_chat_provider_config_reasoning_effort',
    'ALTER TABLE chat_provider_config ADD CONSTRAINT ck_chat_provider_config_reasoning_effort ' ||
    'CHECK (reasoning_effort IS NULL OR reasoning_effort IN (''none'', ''low'', ''medium'', ''high'', ''xhigh'', ''max''))'
);

-- =============================================================================
-- the consultant asks the BUSINESS. After understanding a
-- connection, the consultant may ask a few material questions about the source
-- and schema that the data cannot answer (current vs history, what codes mean,
-- units, which of two overlapping tables to use, what a word means here). The
-- run pauses on them (human AND LLM mode); answers are confirmed facts that the
-- consultant re-reads ("refine" pass) and that travel on into later prompts.
--   options:    JSON array of short answer texts, keyed A, B, C... in order
--   best_guess: the consultant's own pick -- an option key, or free text
--   status:     open -> answered (a person answered) | assumed (person said
--               "don't know": the best guess is kept, marked unconfirmed) |
--               dismissed (superseded by a newer understanding)
-- =============================================================================
CREATE TABLE IF NOT EXISTS consultant_question (
    question_id    TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id  TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    model_run_id   TEXT REFERENCES consultant_business_model (model_run_id) ON DELETE SET NULL,
    topic          TEXT NOT NULL CHECK (topic IN ('source', 'history', 'codes', 'units', 'overlap', 'definition', 'other')),
    subject        TEXT,          -- NULL (the connection), 'table' or 'table.column' -- validated against the schema
    question       TEXT NOT NULL,
    why            TEXT NOT NULL, -- what the answer changes
    options        JSONB NOT NULL DEFAULT '[]'::jsonb,
    best_guess     TEXT,
    status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'assumed', 'dismissed')),
    answer         TEXT,          -- as given: an option key, free text, or 'dont_know'
    answer_text    TEXT,          -- what it means, in words (option text / free text / the best guess)
    answered_by    TEXT,
    answered_at    TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_consultant_question_open ON consultant_question (tenant_id, status);

ALTER TABLE consultant_business_model ADD COLUMN IF NOT EXISTS pass TEXT NOT NULL DEFAULT 'understand';
ALTER TABLE consultant_business_model ADD COLUMN IF NOT EXISTS answers_used JSONB;  -- question ids already taken into account

-- a new question topic, 'link' -- "does this column here refer to that table in ANOTHER
-- connection?" (cross-connection links the consultant can't confirm from the data alone).
-- this earlier re-definition must carry the FULL list too -- schema.sql runs top to bottom on every
-- apply, so once rows with the topics ('vocabulary', 'conflict') exist, a narrower list here fails the whole apply
-- One list, kept identical in both places (a test checks it).
ALTER TABLE consultant_question DROP CONSTRAINT IF EXISTS consultant_question_topic_check;
ALTER TABLE consultant_question ADD CONSTRAINT consultant_question_topic_check
    CHECK (topic IN ('source', 'history', 'codes', 'units', 'overlap', 'definition', 'link', 'other', 'vocabulary', 'conflict'));

-- =============================================================================
-- (designs): the ENGAGEMENT JOURNAL -- one
-- continuous record of the implementation: what each step produced, decided,
-- asked and was told, what went wrong, what changed. PERMANENT and APPEND-ONLY:
-- no reset, re-run, rebuild or upgrade removes it (a trigger refuses UPDATE and
-- DELETE; only deleting the whole tenant removes its journal). connection_id is
-- deliberately NOT a foreign key, so nothing cascades into the journal.
--   kind:       outcome | decision | answer | rejection | problem | handover | reset | phase_change | note
--   source_key: unique identity of the event (e.g. 'consultant_run:cbm_x') -- makes every write and the
--               backfill from existing history idempotent
-- =============================================================================
CREATE TABLE IF NOT EXISTS engagement_journal (
    entry_id       TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id  TEXT,
    stage          TEXT,
    step_id        TEXT,
    kind           TEXT NOT NULL CHECK (kind IN ('outcome', 'decision', 'answer', 'rejection', 'problem',
                                                 'handover', 'reset', 'phase_change', 'note')),
    summary        TEXT NOT NULL,
    details        JSONB,
    source_key     TEXT NOT NULL,
    actor          TEXT,
    happened_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, source_key)
);
CREATE INDEX IF NOT EXISTS ix_engagement_journal_time ON engagement_journal (tenant_id, happened_at DESC);

CREATE OR REPLACE FUNCTION byod_engagement_journal_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'engagement_journal is append-only (DECISIONS.md #257): entries are never changed';
    END IF;
    -- DELETE: allowed only when the whole tenant is being deleted (the ON DELETE CASCADE from tenant_metadata)
    IF EXISTS (SELECT 1 FROM tenant_metadata WHERE tenant_id = OLD.tenant_id) THEN
        RAISE EXCEPTION 'engagement_journal is permanent (DECISIONS.md #257): entries are never deleted';
    END IF;
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_engagement_journal_append_only ON engagement_journal;
CREATE TRIGGER trg_engagement_journal_append_only BEFORE UPDATE OR DELETE ON engagement_journal
    FOR EACH ROW EXECUTE FUNCTION byod_engagement_journal_append_only();

-- (Phase 2 Block 1, Tiers A + B): what the customer's SOURCE database already says about
-- itself -- view definitions, table/column comments, check/unique constraints, allowed (enum) values, and patterns
-- from its query history (literals stripped, aggregate only). EVIDENCE for the consultant, never automatic truth.
-- Re-collected per connection (replaced wholesale -- it is read from the source, not given by a person).
CREATE TABLE IF NOT EXISTS source_evidence (
    evidence_id    TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id  TEXT NOT NULL,
    table_name     TEXT,             -- NULL = about the whole connection (e.g. query-history status)
    column_name    TEXT,
    kind           TEXT NOT NULL,    -- view_definition | table_comment | column_comment | check_constraint |
                                     -- unique_key | allowed_values | table_usage | join_pattern | filter_pattern |
                                     -- query_example | history_status | reader_status
    content        TEXT NOT NULL,
    source         TEXT NOT NULL,    -- where it came from, shown to the consultant ("view definition", "query history: 214 calls")
    weight         NUMERIC,          -- e.g. how many times a query pattern ran
    collected_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_source_evidence_conn ON source_evidence (tenant_id, connection_id, table_name);
-- query history is provided by the USER (the consultant-questions workbook, sheet "Query History",
-- each query with why it was used). Such rows are people's input: never replaced by a re-collection from the source.
ALTER TABLE source_evidence ADD COLUMN IF NOT EXISTS provided_by TEXT;   -- NULL = read from the source database

-- (Phase 2 Block 2): the business VOCABULARY DRAFT -- built on the consultant's own key measures and
-- dimensions: each gets a business term, a definition (required), synonyms, structured filters, and optionally the
-- pre-built pack term whose meaning truly matches; plus reusable business CONDITIONS ("Active Employee"). Every
-- formula is TEST-RUN on the source by code. A draft only: nothing here is used for answering until it is signed off
-- (Block 4). Re-drafting a connection replaces its draft (machine output; no person has signed anything here yet).
CREATE TABLE IF NOT EXISTS vocabulary_draft (
    draft_id       TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id  TEXT NOT NULL,
    run_id         TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('measure', 'dimension', 'condition')),
    term           TEXT NOT NULL,
    definition     TEXT,
    synonyms       TEXT,             -- comma-separated
    table_name     TEXT,
    column_name    TEXT,
    expression     TEXT,             -- a measure's formula (when not a single column)
    aggregation    TEXT,
    filters        JSONB,            -- [{"column": .., "op": .., "value": ..}] -- structured, never raw SQL
    pack_term_id   TEXT,             -- the reference term borrowed, when its meaning truly matches
    source_ref     TEXT,             -- "measure:<consultant name>" | "dimension:<name>" | "condition"
    status         TEXT NOT NULL CHECK (status IN ('ok', 'check_failed', 'needs_definition', 'not_tested')),
    check_sql      TEXT,
    check_result   TEXT,
    check_error    TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_vocabulary_draft_conn ON vocabulary_draft (tenant_id, connection_id);
-- a measure over a history table can take "the latest row per key" (e.g. each employee's latest
-- pay rate); and code-found warnings for the Block 3 questions (definition_mismatch, not_a_grouping, single_value).
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS latest_per JSONB;   -- {"key": <column>, "order_by": <column>}
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS flags TEXT;         -- comma-separated warnings

-- (Phase 2 Block 3, the question rules point 4): questions carry their IMPACT (only 'high'
-- pauses a run; 'low' proceeds on the best guess as ASSUMED), where they came from, a rank (most important first),
-- and a fingerprint of the evidence behind them -- never the same question twice unless the evidence is new.
ALTER TABLE consultant_question ADD COLUMN IF NOT EXISTS impact TEXT NOT NULL DEFAULT 'high';
ALTER TABLE consultant_question ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'consultant';  -- consultant | vocabulary
ALTER TABLE consultant_question ADD COLUMN IF NOT EXISTS draft_ref TEXT;      -- the vocabulary item it is about
ALTER TABLE consultant_question ADD COLUMN IF NOT EXISTS rank NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE consultant_question ADD COLUMN IF NOT EXISTS evidence_key TEXT;
CREATE INDEX IF NOT EXISTS ix_consultant_question_evidence ON consultant_question (tenant_id, evidence_key);
ALTER TABLE consultant_question DROP CONSTRAINT IF EXISTS consultant_question_topic_check;
ALTER TABLE consultant_question ADD CONSTRAINT consultant_question_topic_check
    CHECK (topic IN ('source', 'history', 'codes', 'units', 'overlap', 'definition', 'link', 'other', 'vocabulary', 'conflict'));

-- (Phase 2 Block 4): the business's sign-off of the vocabulary draft -- per item: confirmed or
-- rejected (with a reason), who and when, any edit to the term/definition/synonyms (the original kept), and what it
-- was published as. Published only through the existing glossary / link / metric / rule functions.
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS decision TEXT;           -- confirmed | rejected | NULL = not yet
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS decision_reason TEXT;
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS decided_by TEXT;
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ;
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS original_text JSONB;     -- {"term","definition","synonyms"} before an edit
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ;
ALTER TABLE vocabulary_draft ADD COLUMN IF NOT EXISTS published_ref JSONB;     -- {"glossary_id","metric_id","rule_id","mapping"}

-- (Phase 2 Block 5b): a metric can use only the LATEST row per key (e.g. each employee's latest
-- pay rate) -- signed off in the vocabulary; now computed by the facts layer as a window over its own table.
ALTER TABLE metric_metadata ADD COLUMN IF NOT EXISTS latest_per JSONB;   -- {"key": <column>, "order_by": <column>}

-- =============================================================================
-- the admin's decision on a question the workspace could not answer
-- (unanswered.py). The questions themselves stay in fact_answer_log; repeats share
-- question_key (lower case, single spaces, no trailing punctuation). 'handled' that is
-- declined again later shows as 'reopened' (computed, not stored).
CREATE TABLE IF NOT EXISTS unanswered_question_review (
    tenant_id     TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    question_key  TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('open', 'handled', 'dismissed')),
    note          TEXT,
    decided_by    TEXT NOT NULL,
    decided_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, question_key)
);

-- =============================================================================
-- FILES, block 1: the file layout (the catalog of a file connection) and the file
-- ledger (every file seen, processed once). A file connection is a connection_metadata row with type 'files';
-- its options hold the location, folder, file pattern, the TARGET it lands into and the landing schema.
-- =============================================================================
CREATE TABLE IF NOT EXISTS file_layout (
    layout_id      TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id  TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    table_name     TEXT NOT NULL,              -- the landed table's name (confirmed)
    version        INTEGER NOT NULL,           -- 1, 2, ... per (connection, table)
    status         TEXT NOT NULL CHECK (status IN ('draft', 'confirmed', 'retired')),
    layout         JSONB NOT NULL,             -- source, format, mode, key, columns (name, type, why), questions
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_by   TEXT,                       -- the named person who confirmed it (app_user email)
    confirmed_at   TIMESTAMPTZ,
    UNIQUE (connection_id, table_name, version)
);
CREATE INDEX IF NOT EXISTS ix_file_layout_conn ON file_layout (connection_id, status);

CREATE TABLE IF NOT EXISTS file_ledger (
    file_id        TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id  TEXT NOT NULL REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    file_name      TEXT NOT NULL,
    size_bytes     BIGINT NOT NULL,
    modified_at    TIMESTAMPTZ NOT NULL,
    content_hash   TEXT NOT NULL,              -- SHA-256 of the bytes
    status         TEXT NOT NULL CHECK (status IN ('landed', 'held', 'quarantined', 'duplicate', 'undone')),
    table_name     TEXT,
    layout_id      TEXT REFERENCES file_layout (layout_id) ON DELETE SET NULL,
    rows_read      INTEGER,
    rows_landed    INTEGER,
    reason         TEXT,                       -- plain words: why held / quarantined / a duplicate of what
    archive_path   TEXT,                       -- where the original now is (archive/ or quarantine/)
    processed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_by   TEXT
);
CREATE INDEX IF NOT EXISTS ix_file_ledger_conn ON file_ledger (connection_id, content_hash);
CREATE INDEX IF NOT EXISTS ix_file_ledger_name ON file_ledger (connection_id, file_name);

-- (files block 2): a held or quarantined file can be PUT BACK into the inbox by an admin (after
-- the layout is fixed) -- its ledger row becomes 'returned'. The inline CHECK is replaced (same values + one).
ALTER TABLE file_ledger DROP CONSTRAINT IF EXISTS file_ledger_status_check;
SELECT byod_add_constraint_if_missing(
    'file_ledger', 'ck_file_ledger_status',
    'ALTER TABLE file_ledger ADD CONSTRAINT ck_file_ledger_status ' ||
    'CHECK (status IN (''landed'', ''held'', ''quarantined'', ''duplicate'', ''undone'', ''returned''))'
);

-- (Enterprise table 'file_remote_seen' omitted)
-- (Enterprise table 'api_sync_log' omitted)
-- (phase 3a) -- a column's type, role and aggregation from EVIDENCE (declared, then measured,
-- then the name), computed by code (column_evidence.py, pure) and stored with its labelled evidence.
-- Word lists and thresholds are SETTINGS DATA: platform rows (tenant_id NULL) plus a workspace's own rows
-- (a workspace word ADDS to a list; a workspace setting REPLACES the platform value).
CREATE TABLE IF NOT EXISTS semantic_word_list (
    word_id      TEXT PRIMARY KEY,                -- 'platform:<list>:<word>' for the seeded rows
    tenant_id    TEXT REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,   -- NULL = platform default
    list_name    TEXT NOT NULL,                   -- identifier_suffix | identifier_phrase | code | nonadditive | currency |
                                                  -- additive | percentage | year | exception
    word         TEXT NOT NULL,
    language     TEXT NOT NULL DEFAULT 'en',
    active_flag  BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_semantic_word_list_tenant ON semantic_word_list (tenant_id, list_name);

CREATE TABLE IF NOT EXISTS semantic_evidence_setting (
    setting_id     TEXT PRIMARY KEY,              -- 'platform:<name>' for the seeded rows
    tenant_id      TEXT REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,  -- NULL = platform default
    setting_name   TEXT NOT NULL,                 -- measured_min_rows | key_min_rows | code_max_ratio |
                                                  -- free_text_avg_length | year_min | year_max
    setting_value  NUMERIC,
    description    TEXT,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS column_evidence (
    table_id            TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    column_name         TEXT NOT NULL,
    tenant_id           TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,            -- key | reference | date | flag | code | year | rate | nonadditive |
                                                  -- amount | quantity | measure | label | free_text | binary
    semantic_type       TEXT,
    data_role           TEXT,
    aggregation_method  TEXT,
    basis               TEXT NOT NULL,            -- the rule that decided: declared | measured | name | type
    evidence            JSONB NOT NULL,           -- [{signal, strength (declared | measured | name), detail}]
    rules_version       TEXT NOT NULL,
    computed_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (table_id, column_name)
);
CREATE INDEX IF NOT EXISTS ix_column_evidence_tenant ON column_evidence (tenant_id);

INSERT INTO semantic_word_list (word_id, tenant_id, list_name, word)
SELECT 'platform:' || l || ':' || w, NULL, l, w FROM (VALUES
    ('identifier_suffix', 'id'), ('identifier_suffix', 'key'), ('identifier_suffix', 'uuid'), ('identifier_suffix', 'guid'),
    ('identifier_phrase', 'primary key'), ('identifier_phrase', 'foreign key'), ('identifier_phrase', 'identifier'),
    ('identifier_phrase', 'identification number'),
    ('code', 'code'), ('code', 'status'), ('code', 'type'), ('code', 'category'), ('code', 'class'), ('code', 'flag'),
    ('code', 'indicator'),
    ('nonadditive', 'price'), ('nonadditive', 'rate'), ('nonadditive', 'ratio'), ('nonadditive', 'pct'),
    ('nonadditive', 'percent'), ('nonadditive', 'percentage'), ('nonadditive', 'average'), ('nonadditive', 'avg'),
    ('nonadditive', 'mean'), ('nonadditive', 'balance'), ('nonadditive', 'score'), ('nonadditive', 'rating'),
    ('currency', 'amount'), ('currency', 'amt'), ('currency', 'price'), ('currency', 'cost'), ('currency', 'revenue'),
    ('currency', 'fee'), ('currency', 'tax'), ('currency', 'salary'), ('currency', 'wage'), ('currency', 'bonus'),
    ('currency', 'income'), ('currency', 'budget'), ('currency', 'freight'),
    ('additive', 'qty'), ('additive', 'quantity'), ('additive', 'count'), ('additive', 'cnt'), ('additive', 'total'),
    ('additive', 'sum'), ('additive', 'units'),
    ('percentage', 'pct'), ('percentage', 'percent'), ('percentage', 'percentage'),
    ('year', 'year'), ('year', 'yr'),
    ('exception', 'discount'), ('exception', 'account'), ('exception', 'corporate'), ('exception', 'separate'),
    ('exception', 'moderate'), ('exception', 'accurate'), ('exception', 'summary')
) AS v(l, w)
ON CONFLICT (word_id) DO NOTHING;

INSERT INTO semantic_evidence_setting (setting_id, tenant_id, setting_name, setting_value, description) VALUES
    ('platform:measured_min_rows', NULL, 'measured_min_rows', 20, 'Fewest rows before few distinct values are read as a code'),
    ('platform:key_min_rows', NULL, 'key_min_rows', 20, 'Fewest rows before a unique, never-empty whole number is read as a key'),
    ('platform:code_max_ratio', NULL, 'code_max_ratio', 0.5, 'A code has at most this share of distinct values per row'),
    ('platform:free_text_avg_length', NULL, 'free_text_avg_length', 40, 'Average text length from which text is free text, not a label'),
    ('platform:year_min', NULL, 'year_min', 1900, 'Lowest value a year column may hold'),
    ('platform:year_max', NULL, 'year_max', 2100, 'Highest value a year column may hold')
ON CONFLICT (setting_id) DO NOTHING;

-- (phase 3b) -- one row per table per profiling run: duplicate rows, rows identical except their
-- key, an order-independent content fingerprint and the change since the previous run, and whether every table of
-- the run was read in ONE snapshot (consistent). Computed by row_checks.py (pure), run inside profiling's own read.
CREATE TABLE IF NOT EXISTS table_profile (
    profile_id                 BIGSERIAL PRIMARY KEY,
    run_id                     TEXT NOT NULL,
    tenant_id                  TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id                   TEXT NOT NULL REFERENCES table_metadata (table_id) ON DELETE CASCADE,
    row_count                  BIGINT,
    duplicate_rows             BIGINT,          -- NULL = not checked (see notes); 0 when a key makes them impossible
    duplicate_rows_except_key  BIGINT,          -- rows identical in every comparable column except the key columns
    key_columns                TEXT,            -- the key columns left out for the count above
    fingerprint                TEXT,            -- 16 hex characters; the same rows in any order give the same value
    changed                    BOOLEAN,         -- fingerprint differs from the previous run's (NULL: nothing to compare)
    row_delta                  BIGINT,          -- rows now minus rows at the previous run
    consistent                 BOOLEAN NOT NULL DEFAULT FALSE,   -- read in the run's one read-only snapshot
    notes                      TEXT,            -- plain sentences: what was not checked and why
    profiled_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_table_profile_table ON table_profile (table_id, profiled_at DESC);

INSERT INTO semantic_evidence_setting (setting_id, tenant_id, setting_name, setting_value, description) VALUES
    ('platform:row_checks_max_rows', NULL, 'row_checks_max_rows', 10000000,
     'Largest table (rows) on which profiling counts duplicate rows and computes the content fingerprint')
ON CONFLICT (setting_id) DO NOTHING;

-- (phase 3c) -- relationships found by matching values (find_value_links.py, value_links.py):
-- proposals are stored in table_relationship_metadata as relationship_type 'value match', NOT active and not
-- reviewed, until a person confirms one (which activates it). The thresholds are settings data.
INSERT INTO semantic_evidence_setting (setting_id, tenant_id, setting_name, setting_value, description) VALUES
    ('platform:value_link_min_distinct_share', NULL, 'value_link_min_distinct_share', 0.8,
     'A column links to a key when at least this share of its distinct values is found there ...'),
    ('platform:value_link_min_row_share', NULL, 'value_link_min_row_share', 0.9,
     '... or at least this share of its rows'),
    ('platform:value_link_stem_min', NULL, 'value_link_stem_min', 3,
     'Shortest name stem two whole-number columns may share to be compared'),
    ('platform:value_link_min_text_distinct', NULL, 'value_link_min_text_distinct', 20,
     'Fewest distinct values a text key needs before other columns are compared with it'),
    ('platform:value_link_timeout_seconds', NULL, 'value_link_timeout_seconds', 300,
     'The counting statement stops after this many seconds')
ON CONFLICT (setting_id) DO NOTHING;

-- (phase 3d) -- descriptions built from evidence (evidence_description.py): how many values a
-- description may list, and how many words a database comment needs (after key boilerplate) to settle it.
INSERT INTO semantic_evidence_setting (setting_id, tenant_id, setting_name, setting_value, description) VALUES
    ('platform:description_max_values', NULL, 'description_max_values', 12,
     'Most values a description lists (only through the two value gates; never for personal data)'),
    ('platform:comment_min_words', NULL, 'comment_min_words', 2,
     'Words a database comment needs, beyond key boilerplate, to be used as the description')
ON CONFLICT (setting_id) DO NOTHING;

-- =============================================================================
-- (phase 4a.2): DOCUMENT VERSIONS -- every generated lifecycle document (SAR-00..27) as its
-- structured JSON master (doc_model.py), one row per version, never edited: generating again on unchanged evidence
-- keeps the version; changed evidence adds the next one. fact_hash ties a version to the exact evidence it used.
-- =============================================================================
CREATE TABLE IF NOT EXISTS document_version (
    document_version_id  BIGSERIAL PRIMARY KEY,
    tenant_id            TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    connection_id        TEXT REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,   -- NULL: workspace-wide
    document_id          TEXT NOT NULL,          -- SAR-00 .. SAR-27
    version              TEXT NOT NULL,          -- 0.1, 0.2 ... (1.0 = first approved baseline, needs an approval record)
    status               TEXT NOT NULL,
    readiness            TEXT NOT NULL,
    fact_hash            TEXT NOT NULL,
    template_version     TEXT NOT NULL,
    body                 JSONB NOT NULL,         -- the whole document (doc_model.to_dict)
    created_by           TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, connection_id, document_id, version)
);
CREATE INDEX IF NOT EXISTS ix_document_version_latest ON document_version (tenant_id, document_id, created_at DESC);

-- =============================================================================
-- the ONE consolidated question register (Part A). Every stored document's "What to
-- confirm" items are collected here; equivalent questions merge by an explicit topic key written in the templates
-- (never by a model), keeping every origin (document, version, sections, local Q-id, connection). Scope 'tenant'
-- questions (policy, jurisdictions ...) are one entry per tenant; scope 'connection' ones one per connection.
-- Nothing is invented: no owner name, deadline, priority or rating -- the roles are those the templates name.
-- Answers (Part B) are append-only in question_answer; this part only creates the table.
-- =============================================================================
CREATE TABLE IF NOT EXISTS question_register (
    register_key    TEXT PRIMARY KEY,                       -- tenant id + '/' + QR-0001
    tenant_id       TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    question_ref    TEXT NOT NULL,                          -- QR-0001 .. stable per tenant, never reused
    topic_key       TEXT NOT NULL,                          -- e.g. ownership.table_owners (doc_templates)
    scope           TEXT NOT NULL CHECK (scope IN ('tenant', 'connection')),
    connection_id   TEXT REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,  -- NULL for scope tenant
    question        TEXT NOT NULL,                          -- the first origin's wording; every origin keeps its own
    why             TEXT,
    best_guess      TEXT,                                   -- NULL = no best guess is justified by the evidence
    best_guess_note TEXT NOT NULL DEFAULT 'No best guess is justified by the evidence.',
    priority        TEXT,                                   -- NULL = not set (never invented)
    review_required BOOLEAN NOT NULL DEFAULT TRUE,
    status          TEXT NOT NULL DEFAULT 'open',           -- open | not_raised (Part B adds answered states)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, question_ref)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_question_register_topic
    ON question_register (tenant_id, topic_key, COALESCE(connection_id, ''));

CREATE TABLE IF NOT EXISTS question_origin (
    origin_id         BIGSERIAL PRIMARY KEY,
    register_key      TEXT NOT NULL REFERENCES question_register (register_key) ON DELETE CASCADE,
    tenant_id         TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    document_id       TEXT NOT NULL,
    connection_id     TEXT REFERENCES connection_metadata (connection_id) ON DELETE CASCADE,
    local_question_id TEXT NOT NULL,                        -- Q-001 inside that document
    document_version  TEXT NOT NULL,                        -- the latest version that was collected
    sections          JSONB NOT NULL DEFAULT '[]'::jsonb,   -- affected sections (the item's 'affects' + claims)
    fact_keys         JSONB NOT NULL DEFAULT '[]'::jsonb,   -- related fact-store keys
    question          TEXT NOT NULL,
    why               TEXT,
    owner_role        TEXT,
    raised            BOOLEAN NOT NULL DEFAULT TRUE,        -- FALSE: the latest version no longer asks it
    first_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (register_key, document_id, connection_id, local_question_id)
);
CREATE INDEX IF NOT EXISTS ix_question_origin_doc ON question_origin (tenant_id, document_id, connection_id);

CREATE TABLE IF NOT EXISTS question_answer (
    answer_id     BIGSERIAL PRIMARY KEY,
    register_key  TEXT NOT NULL REFERENCES question_register (register_key) ON DELETE CASCADE,
    tenant_id     TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    answer_kind   TEXT NOT NULL CHECK (answer_kind IN ('option', 'custom', 'dont_know')),
    answer_value  TEXT,
    answer_text   TEXT,
    answered_by   TEXT NOT NULL,
    answered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    provenance    JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_question_answer_register ON question_answer (register_key, answered_at DESC);

-- (question register Part B): answering. A question may offer fixed options (from its template);
-- an answer is an option, the person's own words, or "don't know" -- one row per answer in question_answer, which is
-- APPEND-ONLY (a newer answer supersedes, the history stays; only deleting the whole tenant removes rows).
-- register status: open | answered | dont_know (still unresolved: never a confirmation) | not_raised.
ALTER TABLE question_register ADD COLUMN IF NOT EXISTS options JSONB NOT NULL DEFAULT '[]'::jsonb;
CREATE OR REPLACE FUNCTION byod_question_answer_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'question_answer is append-only (DECISIONS.md #484): an answer is never changed, a newer one supersedes it';
    END IF;
    IF EXISTS (SELECT 1 FROM tenant_metadata WHERE tenant_id = OLD.tenant_id)
       AND EXISTS (SELECT 1 FROM question_register WHERE register_key = OLD.register_key) THEN
        RAISE EXCEPTION 'question_answer is permanent (DECISIONS.md #484): answers are never deleted';
    END IF;
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_question_answer_append_only ON question_answer;
CREATE TRIGGER trg_question_answer_append_only BEFORE UPDATE OR DELETE ON question_answer
    FOR EACH ROW EXECUTE FUNCTION byod_question_answer_append_only();

-- (Enterprise table 'raid_entry' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- (Enterprise table 'raid_question_link' omitted)
-- (Enterprise table 'raid_event' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- consultant questions as another origin of the one register
ALTER TABLE question_register ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'document';
ALTER TABLE question_register ADD COLUMN IF NOT EXISTS source_ref TEXT;   -- consultant_question.question_id
-- a workspace-wide document (SAR-08) has origins with no connection: uniqueness must treat NULL as one value
CREATE UNIQUE INDEX IF NOT EXISTS ux_question_origin_key
    ON question_origin (register_key, document_id, COALESCE(connection_id, ''), local_question_id);

-- (F5): a person's review of a personal-data finding, kept with the finding reviewed
-- confirmed, changed or REJECTED -- so a rejection is evidence too (P2.3 counts suggestions confirmed or rejected by a
-- person). Append-only by use; written by semantic.update_semantic_column / mark_reviewed.
CREATE TABLE IF NOT EXISTS pii_review_event (
    event_id     BIGSERIAL PRIMARY KEY,
    tenant_id    TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    table_id     TEXT NOT NULL,
    column_name  TEXT NOT NULL,
    finding      TEXT,                                   -- the personal-data category that was reviewed (NULL: none)
    decision     TEXT NOT NULL CHECK (decision IN ('confirmed', 'rejected', 'changed', 'added')),
    new_value    TEXT,
    reviewed_by  TEXT NOT NULL,
    reviewed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_pii_review_event_col ON pii_review_event (tenant_id, table_id, column_name, reviewed_at);

-- every SAR-17 assessment, stored once and never changed: the evidence cut-off
-- and the generation time (separate fields, F3), the rubric version + fingerprint, the evaluator version, the scope,
-- the inputs the evaluator received, the snapshot of mutable facts, and every result. A newer assessment is a new row.
CREATE TABLE IF NOT EXISTS readiness_assessment (
    assessment_id       BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    evidence_cutoff_at  TIMESTAMPTZ NOT NULL,
    generated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    rubric_version      TEXT NOT NULL,
    rubric_fingerprint  TEXT NOT NULL,
    evaluator           TEXT NOT NULL,
    fingerprint         TEXT NOT NULL,          -- over scope + inputs + results (no times): same evidence, same value
    scope               JSONB NOT NULL,
    inputs              JSONB NOT NULL,
    snapshot            JSONB NOT NULL,
    results             JSONB NOT NULL,
    generated_by        TEXT
);
CREATE INDEX IF NOT EXISTS ix_readiness_assessment_tenant ON readiness_assessment (tenant_id, generated_at DESC);
CREATE OR REPLACE FUNCTION byod_readiness_immutable() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'readiness_assessment is immutable (DECISIONS.md #489): a newer assessment is a new row';
    END IF;
    IF EXISTS (SELECT 1 FROM tenant_metadata WHERE tenant_id = OLD.tenant_id) THEN
        RAISE EXCEPTION 'readiness_assessment is permanent (DECISIONS.md #489)';
    END IF;
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_readiness_immutable ON readiness_assessment;
CREATE TRIGGER trg_readiness_immutable BEFORE UPDATE OR DELETE ON readiness_assessment
    FOR EACH ROW EXECUTE FUNCTION byod_readiness_immutable();

-- which relationships Ask may join tables on -- 'confirmed_and_suggested' (default, the user's decision)
-- or 'confirmed_only'. Rejected relationships are never used. Changed on the AI Configuration page (audited).
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS ask_join_policy TEXT NOT NULL DEFAULT 'confirmed_and_suggested';

-- open-source model downloads on this installation -- one row per model (Ollama tag);
-- progress while downloading, the REAL size once installed (the catalogue's sizes are approximate).
CREATE TABLE IF NOT EXISTS local_model_install (
    tag              TEXT PRIMARY KEY,
    status           TEXT NOT NULL,          -- downloading | installed | failed
    completed_bytes  BIGINT,
    total_bytes      BIGINT,
    size_bytes       BIGINT,
    message          TEXT,
    started_by       TEXT,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- a model measured on this installation -- a question set with known answers; the score
-- decides "recommended" (the best measured model that fits, at or above local_models.RECOMMEND_MIN).
CREATE TABLE IF NOT EXISTS local_model_measurement (
    measurement_id   TEXT PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    tag              TEXT NOT NULL,          -- the catalogue tag, or "<provider>/<model>" for the workspace's cloud model
    role             TEXT NOT NULL,          -- answers | search
    question_set     TEXT NOT NULL,
    passed           INTEGER NOT NULL,
    total            INTEGER NOT NULL,
    score            NUMERIC NOT NULL,
    details          JSONB,
    duration_s       NUMERIC,
    machine          JSONB,
    measured_by      TEXT,
    measured_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_local_model_measurement_tag ON local_model_measurement (tag, role, measured_at DESC);

-- (F2-F6): classified data in Ask. What the MODEL may see of classified columns, per
-- workspace -- 'nothing' (default), 'names_and_types', 'names_and_types_no_restricted'.
ALTER TABLE tenant_metadata ADD COLUMN IF NOT EXISTS classified_model_view TEXT NOT NULL DEFAULT 'nothing';
-- Users an administrator approved for classified data in a workspace (administrators need no approval);
-- (Enterprise table 'classified_access_grant' omitted)
-- (statement referencing an Enterprise table/column omitted)
-- the Explorer workbench's QUERY HISTORY and SAVED QUERIES -- both PRIVATE to the person
-- (user_id = the app_user who ran / saved it; 'local' when sign-in is switched off). History keeps the SQL, the
-- table, when, rows, duration and outcome -- never result rows -- and only the newest explorer_history_keep per person.
CREATE TABLE IF NOT EXISTS explorer_query_history (
    history_id   BIGSERIAL PRIMARY KEY,
    tenant_id    TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    user_id      TEXT NOT NULL,
    table_id     TEXT,                        -- kept as text: the history outlives a removed table
    table_name   TEXT,
    sql_text     TEXT NOT NULL,
    status       TEXT NOT NULL,
    row_count    INTEGER,                     -- NULL when the query did not run
    duration_ms  INTEGER,
    message      TEXT,                        -- a plain sentence when it did not run
    ran_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_explorer_query_history_status CHECK (status IN ('success', 'error'))
);
CREATE INDEX IF NOT EXISTS ix_explorer_query_history_person ON explorer_query_history (tenant_id, user_id, ran_at DESC);

CREATE TABLE IF NOT EXISTS explorer_saved_query (
    query_id     TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,
    user_id      TEXT NOT NULL,
    name         TEXT NOT NULL,
    sql_text     TEXT NOT NULL,
    table_id     TEXT,
    table_name   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_explorer_saved_query_name UNIQUE (tenant_id, user_id, name)
);

INSERT INTO semantic_evidence_setting (setting_id, tenant_id, setting_name, setting_value, description) VALUES
    ('platform:explorer_history_keep', NULL, 'explorer_history_keep', 200,
     'Explorer query history: how many of the newest runs to keep per person (older ones are removed when a new run is recorded)')
ON CONFLICT (setting_id) DO NOTHING;

-- ---------------------------------------------------------------------------
-- the Platform Knowledge Base: data types (built-in configuration)
-- Built-in rows are REPLACED from knowledge_base/*.csv by apply_schema.py on every install / upgrade
-- (platform_types.load_builtin); overrides and verification results are never touched by a load.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS kb_release (
    release_id   BIGSERIAL PRIMARY KEY,
    domain       TEXT NOT NULL,
    kb_version   TEXT NOT NULL,
    row_counts   TEXT,
    loaded_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS platform_canonical_type (
    canonical_type TEXT PRIMARY KEY,
    grp            TEXT,
    params         TEXT,
    meaning        TEXT,
    kb_version     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_type_rule (
    canonical_type TEXT NOT NULL,
    platform       TEXT NOT NULL,
    priority       INTEGER NOT NULL,
    condition      TEXT,
    native_type    TEXT NOT NULL,
    fidelity       TEXT NOT NULL CHECK (fidelity IN ('exact', 'widened', 'lossy', 'unsupported')),
    note           TEXT,
    kb_version     TEXT NOT NULL,
    PRIMARY KEY (canonical_type, platform, priority)
);
CREATE TABLE IF NOT EXISTS platform_type_alias (
    platform       TEXT NOT NULL,
    priority       INTEGER NOT NULL,
    pattern        TEXT NOT NULL,
    canonical_type TEXT NOT NULL,
    params         TEXT,
    needs_profile  TEXT,
    note           TEXT,
    kb_version     TEXT NOT NULL,
    PRIMARY KEY (platform, priority)
);
CREATE TABLE IF NOT EXISTS platform_limit (
    limit_key  TEXT NOT NULL,
    platform   TEXT NOT NULL,
    value      TEXT,
    note       TEXT,
    kb_version TEXT NOT NULL,
    PRIMARY KEY (limit_key, platform)
);
CREATE TABLE IF NOT EXISTS platform_type_override (
    override_id    TEXT PRIMARY KEY,
    tenant_id      TEXT REFERENCES tenant_metadata (tenant_id) ON DELETE CASCADE,  -- NULL = the whole installation
    canonical_type TEXT NOT NULL,
    platform       TEXT NOT NULL,
    native_type    TEXT NOT NULL,
    fidelity       TEXT NOT NULL CHECK (fidelity IN ('exact', 'widened', 'lossy', 'unsupported')),
    note           TEXT,
    reason         TEXT NOT NULL,
    created_by     TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    active_flag    BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE INDEX IF NOT EXISTS ix_platform_type_override_cell ON platform_type_override (canonical_type, platform, active_flag);
CREATE TABLE IF NOT EXISTS platform_type_verification (
    verification_id BIGSERIAL PRIMARY KEY,
    canonical_type  TEXT NOT NULL,
    params          TEXT,
    source_platform TEXT NOT NULL,
    target_platform TEXT NOT NULL,
    source_type     TEXT,
    target_type     TEXT,
    passed          BOOLEAN NOT NULL,
    detail          TEXT,
    kb_version      TEXT,
    ran_by          TEXT,
    ran_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_platform_type_verification_pair
    ON platform_type_verification (canonical_type, source_platform, target_platform, ran_at);
