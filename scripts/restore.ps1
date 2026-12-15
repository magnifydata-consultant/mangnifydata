<#
.SYNOPSIS
    Restores a .sql dump into the BYOD Postgres database. DESTRUCTIVE: existing
    rows can be overwritten/duplicated depending on the dump's contents.

.PARAMETER BackupFile
    Path to a .sql file previously produced by scripts\backup.ps1.

.EXAMPLE
    .\scripts\restore.ps1 -BackupFile .\backups\byod_2026-09-06_120000.sql
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupFile
)

$ErrorActionPreference = 'Stop'

function Read-DotEnv {
    param([string]$Path)
    $result = @{}
    if (Test-Path $Path) {
        Get-Content $Path | ForEach-Object {
            if ($_ -match '^\s*([^#=\s][^=]*)\s*=\s*(.*)\s*$') {
                $result[$matches[1].Trim()] = $matches[2].Trim()
            }
        }
    }
    return $result
}

if (-not (Test-Path $BackupFile)) {
    Write-Host "Backup file not found: $BackupFile" -ForegroundColor Red
    exit 1
}

$envVars = Read-DotEnv ".\.env"
$dbUser = if ($envVars.ContainsKey("BYOD_DB_USER")) { $envVars["BYOD_DB_USER"] } else { "byod" }
$dbName = if ($envVars.ContainsKey("BYOD_DB_NAME")) { $envVars["BYOD_DB_NAME"] } else { "byod_metadata" }

Write-Host "This will restore '$BackupFile' into database '$dbName'." -ForegroundColor Yellow
Write-Host "Existing data may be overwritten or duplicated depending on the dump's contents." -ForegroundColor Yellow
$confirm = Read-Host "Type 'yes' to continue"
if ($confirm -ne "yes") {
    Write-Host "Aborted."
    exit 0
}

Get-Content $BackupFile | docker compose exec -T postgres psql -U $dbUser -d $dbName

if ($LASTEXITCODE -eq 0) {
    Write-Host "Restore complete." -ForegroundColor Green
}
else {
    Write-Host "Restore failed. Check the output above." -ForegroundColor Red
    exit 1
}
