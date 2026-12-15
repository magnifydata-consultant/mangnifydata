-- implementation runner state, in the DATABASE rather
-- than a JSON file on the host disk. diagnosed a whole class of bug
-- from run_implementation.ps1's state living OUTSIDE the database: a SQL
-- reset (or reset_metadata.py) can never keep that file in sync, because
-- it has no way to reach it. Tracking state here means a tenant reset and
-- a run's state are the SAME source of truth by construction -- there is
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
