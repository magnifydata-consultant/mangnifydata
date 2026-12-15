# =============================================================================
# MagnifyData OPEN-SOURCE EDITION -- one-command setup for Windows. Run from this folder in PowerShell:
#   .\open_setup.ps1              the database and the app
#   .\open_setup.ps1 -LocalAI     also the local model service (Ollama)
# Writes .env.open once (random passwords and keys -- never shown; KEEP the file: stored connection passwords can
# only be read with the key in it), starts everything, prepares the database and, when sign-in is on, creates the
# first administrator. Running it again is safe: nothing is overwritten.
# =============================================================================
param([switch]$LocalAI)
$ErrorActionPreference = 'Stop'
Set-Location -Path $PSScriptRoot

function New-Secret([int]$bytes) {
    $b = New-Object byte[] $bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    return [Convert]::ToBase64String($b)
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host 'Docker is not installed or not running. Install Docker Desktop, start it, then run this again.'
    exit 2
}
if (-not (Test-Path '.env.open')) {
    $fernet = (New-Secret 32).Replace('+', '-').Replace('/', '_')     # the key format the app expects
    $lines = @(
        '# MagnifyData open edition settings -- written by open_setup.ps1. Keep this file; never send it to anyone.',
        'BYOD_DB_USER=magnifydata',
        'BYOD_DB_NAME=magnifydata',
        ('BYOD_DB_PASSWORD=' + (New-Secret 24).Replace('+', 'A').Replace('/', 'B').Replace('=', '')),
        ('BYOD_CREDENTIAL_KEY=' + $fernet),
        ('SECRET_KEY=' + (New-Secret 32)),
        '# The web port on this machine (the full MagnifyData uses 5000).',
        'MAGNIFYDATA_OPEN_PORT=5001',
        '# true = no sign-in: single user, this machine only (the port is published on 127.0.0.1). Sign-in for the',
        '# open edition is not usable yet (DECISIONS.md #608) -- keep true until a release says otherwise.',
        'BYOD_AUTH_DISABLED=true',
        'BYOD_UI_EXPLORER=true'
    )
    [System.IO.File]::WriteAllLines((Join-Path $PSScriptRoot '.env.open'), $lines)    # no byte-order mark
    Write-Host 'Wrote .env.open (random passwords and keys).'
}
New-Item -ItemType Directory -Force -Path 'exports' | Out-Null
New-Item -ItemType Directory -Force -Path 'byod_data' | Out-Null   # landed data

$compose = @('compose', '--env-file', '.env.open')
if ($LocalAI) { $compose += @('--profile', 'local-ai') }

Write-Host 'Starting the MagnifyData open edition (the first time builds the image -- several minutes) ...'
& docker @compose up -d --build
if ($LASTEXITCODE -ne 0) { Write-Host 'Docker could not start the services -- see the messages above.'; exit 1 }

Write-Host 'Preparing the database ...'
& docker @compose exec -T app python apply_schema.py
if ($LASTEXITCODE -ne 0) { Write-Host 'The database could not be prepared -- see the messages above.'; exit 1 }

$authOff = (Select-String -Path '.env.open' -Pattern '^BYOD_AUTH_DISABLED=true' -Quiet)
if (-not $authOff) {
    & docker @compose exec -T app python docker/has_admin.py
    if ($LASTEXITCODE -ne 0) {
        $email = Read-Host 'The first administrator -- your e-mail address'
        & docker @compose exec app python ui/auth.py create-admin $email
    }
}

$port = ((Select-String -Path '.env.open' -Pattern '^MAGNIFYDATA_OPEN_PORT=(\d+)').Matches.Groups[1].Value)
if (-not $port) { $port = '5001' }
Write-Host ''
Write-Host ('The MagnifyData open edition is running: open http://localhost:' + $port)
if ($LocalAI) { Write-Host 'The local model service is running; choose a model under AI Configuration.' }
