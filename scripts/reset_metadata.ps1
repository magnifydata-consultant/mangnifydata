#Requires -Version 5.1
<#
.SYNOPSIS
    Wipes discovered/generated metadata for one connection, then optionally
    re-runs the full pipeline from a clean slate.

.DESCRIPTION
    Run from the BYOD project folder (where docker-compose.yml lives), with
    the stack already up (see deploy.ps1). Calls reset_metadata.py inside
    the running `app` container -- see that script's own module docstring
    for exactly what is and isn't deleted (short version: table_metadata and
    everything that CASCADEs from it, plus run_metadata/byod_table_catalog/
    scoped metric_metadata; tenant_metadata, connection_metadata, data_layer,
    and business_glossary term definitions are always kept).

.PARAMETER ConnectionId
    connection_id to wipe. Required -- there is no built-in connection.

.PARAMETER TenantId
    tenant_id to scope to. Required.

.PARAMETER DryRun
    Show what would be deleted without deleting anything.

.PARAMETER WipeGlossaryTerms
    Also delete business_glossary term definitions for this tenant (default:
    keep them, only the table-link mapping is wiped -- see reset_metadata.py).

.PARAMETER RunFresh
    After a successful wipe, immediately invoke run_pipeline.ps1 for the same
    connection/tenant so you end up with freshly discovered metadata in one
    step. Skipped on -DryRun (there's nothing to run fresh against).

.EXAMPLE
    .\scripts\reset_metadata.ps1 -ConnectionId <connection> -TenantId <tenant> -DryRun
    .\scripts\reset_metadata.ps1 -ConnectionId <connection> -TenantId <tenant>
    .\scripts\reset_metadata.ps1 -ConnectionId <connection> -TenantId <tenant> -RunFresh
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConnectionId,
    [Parameter(Mandatory)][string]$TenantId,
    [switch]$DryRun,
    [switch]$WipeGlossaryTerms,
    [switch]$RunFresh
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

Assert-DockerRunning
if (-not (Test-Path ".\docker-compose.yml")) {
    Write-Host "docker-compose.yml not found in the current directory." -ForegroundColor Red
    Write-Host "Run this script from the BYOD project folder, e.g.: .\scripts\reset_metadata.ps1" -ForegroundColor Red
    exit 1
}

$resetArgs = @("reset_metadata.py", "--tenant-id", $TenantId, "--connection-id", $ConnectionId)
if ($DryRun) { $resetArgs += "--dry-run" }
if ($WipeGlossaryTerms) { $resetArgs += "--wipe-glossary-terms" }

Write-Step "Wiping metadata for connection '$ConnectionId' (tenant '$TenantId')"
Write-Host "This is interactive -- reset_metadata.py will ask you to type 'yes' before deleting anything." -ForegroundColor Yellow

# NOT run with -T: the confirmation prompt inside reset_metadata.py needs a
# real interactive TTY, unlike run_pipeline.ps1's other steps which are all
# non-interactive.
docker compose exec app python @resetArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "`nreset_metadata.py exited non-zero (aborted or failed) -- see output above." -ForegroundColor Red
    exit 1
}

if ($DryRun) {
    Write-Step "Dry run complete. Nothing was deleted."
    exit 0
}

if ($RunFresh) {
    Write-Step "Wipe complete -- running the pipeline fresh (-RunFresh was passed)"
    & "$PSScriptRoot\run_pipeline.ps1" -ConnectionId $ConnectionId -TenantId $TenantId
    if ($LASTEXITCODE -ne 0) {
        Write-Host "`nrun_pipeline.ps1 failed after the wipe -- see output above." -ForegroundColor Red
        exit 1
    }
}
else {
    Write-Step "Wipe complete"
    Write-Host "Run .\scripts\run_pipeline.ps1 (or pass -RunFresh next time) to repopulate metadata." -ForegroundColor Green
}
