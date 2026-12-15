<#
.SYNOPSIS
    Stops the BYOD stack. Use -Wipe to also delete the Postgres data volume.

.PARAMETER Wipe
    DESTRUCTIVE. Also removes the byod_pgdata volume, deleting all metadata.

.EXAMPLE
    .\scripts\teardown.ps1
    .\scripts\teardown.ps1 -Wipe
#>
[CmdletBinding()]
param(
    [switch]$Wipe
)

$ErrorActionPreference = 'Stop'

if ($Wipe) {
    Write-Host "This will STOP the stack AND DELETE all data in the byod_pgdata volume." -ForegroundColor Red
    $confirm = Read-Host "Type 'yes' to confirm"
    if ($confirm -ne "yes") {
        Write-Host "Aborted."
        exit 0
    }
    docker compose down -v
}
else {
    docker compose down
}

if ($LASTEXITCODE -eq 0) {
    Write-Host "Stack stopped." -ForegroundColor Green
}
else {
    Write-Host "docker compose down reported an error. See output above." -ForegroundColor Red
    exit 1
}
