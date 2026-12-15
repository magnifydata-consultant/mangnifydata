#Requires -Version 5.1
<#
.SYNOPSIS
    Runs the full backend pipeline for one connection: schema, discovery,
    pii_category/ai_description/classification backfills, profiling, then
    ingestion -- in the order that actually matters (see step comments
    below for why).

.DESCRIPTION
    Run from the BYOD project folder (where docker-compose.yml lives), with
    the stack already up (see deploy.ps1). Each step is a `docker compose
    exec` call into the running `app` container; the script stops at the
    first failure rather than plowing ahead with a partially-migrated
    database -- see CLAUDE.md's testing discipline (never swallow a partial
    failure silently).

.PARAMETER ConnectionId
    connection_id from connection_metadata to discover/profile/ingest.
    Required -- there is no built-in connection.

.PARAMETER TenantId
    tenant_id to scope the pii_category backfill to. Required (no built-in
    tenant).

.PARAMETER SkipIngestion
    Run schema + discovery + backfill + profiling only, without moving any
    real data. Useful when you just want metadata/governance refreshed.

.PARAMETER DryRunBackfill
    Pass --dry-run to backfill_pii_category.py, backfill_ai_descriptions.py,
    and migrate_classification.py -- reports what each would change without
    writing anything. Good for a first look, especially before the
    classification migration touches live access-policy data.

.PARAMETER RunRules
    After profiling, also suggest DQ rules from the fresh profile and
    evaluate every ACTIVE Business Rule and DQ rule for the tenant. Off by
    default: suggesting/running rules is meaningful even without a fresh
    ingest, and this keeps the default pipeline focused on metadata +
    data movement, matching how it worked before rules existed.

.EXAMPLE
    .\scripts\run_pipeline.ps1 -ConnectionId <connection> -TenantId <tenant>
    .\scripts\run_pipeline.ps1 -ConnectionId <connection> -TenantId <tenant> -DryRunBackfill
    .\scripts\run_pipeline.ps1 -ConnectionId <connection> -TenantId <tenant> -SkipIngestion
    .\scripts\run_pipeline.ps1 -ConnectionId <connection> -TenantId <tenant> -RunRules
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConnectionId,
    [Parameter(Mandatory)][string]$TenantId,
    [switch]$SkipIngestion,
    [switch]$DryRunBackfill,
    [switch]$RunRules
)

$ErrorActionPreference = 'Stop'

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Assert-DockerRunning {
    try {
        docker version --format '{{.Server.Version}}' | Out-Null
    }
    catch {
        Write-Host "Docker does not appear to be running. Start Docker Desktop and try again." -ForegroundColor Red
        exit 1
    }
}

function Invoke-InApp {
    <#
    Runs a python command inside the `app` container and exits the whole
    script non-zero on failure -- this pipeline is sequential (schema must
    succeed before discovery, discovery before backfill, etc.), so
    continuing past a failed step would just compound it.
    #>
    param(
        [string]$StepName,
        [string[]]$PythonArgs
    )
    Write-Step $StepName
    docker compose exec -T app python @PythonArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Host "`n'$StepName' failed (exit $LASTEXITCODE). Stopping -- see output above." -ForegroundColor Red
        Write-Host "Fix the issue and re-run; every step here is safe to re-run (idempotent schema, is_reviewed-frozen upserts, NULL-only backfill)." -ForegroundColor Yellow
        exit 1
    }
}

# --- 0. Sanity checks --------------------------------------------------------
Assert-DockerRunning
if (-not (Test-Path ".\docker-compose.yml")) {
    Write-Host "docker-compose.yml not found in the current directory." -ForegroundColor Red
    Write-Host "Run this script from the BYOD project folder, e.g.: .\scripts\run_pipeline.ps1" -ForegroundColor Red
    exit 1
}

# --- 1. Schema ----------------------------------------------------------------
# Must run first: adds pii_category (and anything else pending) before any
# code that reads/writes it runs. Idempotent -- safe even if already applied.
Invoke-InApp -StepName "Applying schema changes" -PythonArgs @("apply_schema.py")

# --- 2. Discovery + semantic + relationships -----------------------------------
# Runs semantic.populate_semantic_defaults(), which now also suggests
# pii_category for any not-yet-reviewed column. Reviewed rows stay frozen
# (WHERE is_reviewed = FALSE), same as every other auto-suggested field.
Invoke-InApp -StepName "Running discovery + semantic + relationships for $ConnectionId" `
    -PythonArgs @("metadata_populate.py", "--connection-id", $ConnectionId)

# --- 3. Backfill pii_category for pre-existing rows ----------------------------
# Catches rows step 2's freeze guard skips -- specifically already-REVIEWED
# rows, which are exactly the rows most likely to have a human-corrected
# business_name worth inferring from. Only ever writes pii_category; never
# touches sensitivity_class/is_reviewed/reviewed_by (see).
$backfillArgs = @("backfill_pii_category.py", "--tenant-id", $TenantId)
if ($DryRunBackfill) { $backfillArgs += "--dry-run" }
Invoke-InApp -StepName "Backfilling pii_category for tenant $TenantId" -PythonArgs $backfillArgs

# --- 3b. Backfill ai_business_description/ai_tags for pre-existing rows --------
# Same "catches rows the freeze guard skips" logic as step 3, for the
# system-generated (never frozen) side AI/human split.
$aiDescArgs = @("backfill_ai_descriptions.py", "--tenant-id", $TenantId)
if ($DryRunBackfill) { $aiDescArgs += "--dry-run" }
Invoke-InApp -StepName "Backfilling ai_business_description/ai_tags for tenant $TenantId" -PythonArgs $aiDescArgs

# --- 3c. Migrate sensitivity_class/pii_category/policies to classification -----
# Phase 1. Only touches rows where
# classification/max_classification isn't already set -- safe to re-run.
# Read before assuming this is "just a relabeling": a
# column's own PII tag maps to Confidential, but an existing POLICY's PII
# ceiling maps to Restricted, deliberately, to avoid silently narrowing
# what a role could already see.
$classifyArgs = @("migrate_classification.py", "--tenant-id", $TenantId)
if ($DryRunBackfill) { $classifyArgs += "--dry-run" }
Invoke-InApp -StepName "Migrating classification/sensitivity_category for tenant $TenantId" -PythonArgs $classifyArgs

# --- 4. Profiling ---------------------------------------------------------------
# Real data-quality metrics from sampled source rows -- needed for the
# Quality tab and completeness percentages.
Invoke-InApp -StepName "Running profiling for $ConnectionId" `
    -PythonArgs @("profiling.py", "--connection-id", $ConnectionId)

# --- 5. Ingestion -----------------------------------------------------------------
if ($SkipIngestion) {
    Write-Step "Skipping ingestion (-SkipIngestion was passed)"
}
else {
    # Moves the actual data. Prints its own per-table status table and exits
    # non-zero on partial failure (ingestion.py's own CLI already does this,
    # per) -- Invoke-InApp's check on top of that just stops
    # this script from claiming overall success when it wasn't.
    Invoke-InApp -StepName "Running ingestion for $ConnectionId" `
        -PythonArgs @("ingestion.py", "--connection-id", $ConnectionId)
}

# --- 6. DQ suggest + run, and Business Rules run (optional) -----------------------
# Off by default -- see -RunRules in the header docs. Exit codes from both
# CLIs only reflect EVALUATION failures, never "a rule found bad data" (see
# so a clean run here can still print failing rule results;
# read the printed table, don't just trust the exit code for data quality itself.
if ($RunRules) {
    Invoke-InApp -StepName "Suggesting DQ rules from the fresh profile" `
        -PythonArgs @("data_quality.py", "suggest", "--tenant-id", $TenantId)
    Invoke-InApp -StepName "Running active DQ rules for $TenantId" `
        -PythonArgs @("data_quality.py", "run", "--tenant-id", $TenantId)
    Invoke-InApp -StepName "Running active Business Rules for $TenantId" `
        -PythonArgs @("business_rules.py", "--tenant-id", $TenantId)
}
else {
    Write-Step "Skipping DQ/Business Rule suggest+run (pass -RunRules to include them)"
}

Write-Step "Pipeline complete"
Write-Host "All steps succeeded. Spot-check in BYOD_UI: acting-as field, Columns tab Category field, Governance policy form." -ForegroundColor Green
