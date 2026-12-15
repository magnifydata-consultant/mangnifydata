<#
.SYNOPSIS
    Dumps the BYOD Postgres database to a timestamped .sql file.

.PARAMETER OutputDir
    Folder to write the backup into. Created if it doesn't exist. Defaults to .\backups.

.EXAMPLE
    .\scripts\backup.ps1
    .\scripts\backup.ps1 -OutputDir D:\byod-backups
#>
[CmdletBinding()]
param(
    [string]$OutputDir = ".\backups"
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

if (-not (Test-Path $OutputDir)) {
    New-Item -ItemType Directory -Path $OutputDir | Out-Null
}

$envVars = Read-DotEnv ".\.env"
$dbUser = if ($envVars.ContainsKey("BYOD_DB_USER")) { $envVars["BYOD_DB_USER"] } else { "byod" }
$dbName = if ($envVars.ContainsKey("BYOD_DB_NAME")) { $envVars["BYOD_DB_NAME"] } else { "byod_metadata" }

$timestamp = Get-Date -Format "yyyy-MM-dd_HHmmss"
$outFile = Join-Path $OutputDir "byod_$timestamp.sql"

Write-Host "Backing up database '$dbName' (user: $dbUser) to $outFile ..." -ForegroundColor Cyan

docker compose exec -T postgres pg_dump -U $dbUser $dbName | Out-File -FilePath $outFile -Encoding utf8

if ($LASTEXITCODE -eq 0 -and (Test-Path $outFile) -and (Get-Item $outFile).Length -gt 0) {
    Write-Host "Backup complete: $outFile" -ForegroundColor Green
}
else {
    Write-Host "Backup failed or produced an empty file." -ForegroundColor Red
    if (Test-Path $outFile) { Remove-Item $outFile }
    exit 1
}
