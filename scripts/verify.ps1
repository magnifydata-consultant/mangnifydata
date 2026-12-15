<#
.SYNOPSIS
    Checks the BYOD stack's container status and app -> database connectivity.

.EXAMPLE
    .\scripts\verify.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

Write-Host "Container status:" -ForegroundColor Cyan
docker compose ps

Write-Host ""
Write-Host "Checking app -> database connectivity..." -ForegroundColor Cyan
docker compose exec -T app python -c "import database; print('OK' if database.ping() else 'FAIL')"

if ($LASTEXITCODE -ne 0) {
    Write-Host "Could not run the check inside the app container. Is it running? (docker compose ps)" -ForegroundColor Red
    exit 1
}
