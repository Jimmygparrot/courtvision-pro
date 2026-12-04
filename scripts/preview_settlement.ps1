<#
.SYNOPSIS
  Read-only preview of the pending CourtVision Pro predictions that could be settled.

.DESCRIPTION
  Runs scripts\settle_predictions.py WITHOUT --apply, so nothing is written to
  the database, the repository or any file other than an optional JSON report.
  The password is prompted for (hidden; never echoed, written to disk or kept in
  command history) and exists only in this process's environment until the
  script ends. The database role (courtvision_app) can only read predictions
  and set a result on an unresolved row; this script never asks it to.

  To settle for real, run scripts\settle_predictions.py --apply (or the
  "Settle predictions" workflow with apply=true) only after approving the preview.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\preview_settlement.ps1 -ProjectRef abcdefghijklmnop -Since 2026-12-02
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[a-z0-9]+$')]
    [string]$ProjectRef,
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')]
    [string]$Since = '2026-12-02',
    [string]$DbHost = 'aws-1-us-east-1.pooler.supabase.com',
    [int]$Port = 5432,
    [string]$Database = 'postgres',
    [string]$CaCertificate = (Join-Path $env:USERPROFILE 'Downloads\prod-ca-2021.crt'),
    [string]$JsonReport,
    [string]$Python
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if (-not (Test-Path -LiteralPath $CaCertificate -PathType Leaf)) {
    throw "CA certificate not found: $CaCertificate"
}
if (-not $Python) {
    $venv = Join-Path $repo '.venv\Scripts\python.exe'
    $Python = if (Test-Path $venv) { $venv } else { 'python' }
}

$arguments = @((Join-Path $repo 'scripts\settle_predictions.py'), '--since', $Since)
if ($JsonReport) { $arguments += @('--json', $JsonReport) }

$secure = Read-Host -Prompt "Password for courtvision_app.$ProjectRef" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $env:COURTVISION_DB_PASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    $env:COURTVISION_DB_HOST = $DbHost
    $env:COURTVISION_DB_PORT = "$Port"
    $env:COURTVISION_DB_NAME = $Database
    $env:COURTVISION_DB_USER = "courtvision_app.$ProjectRef"
    $env:COURTVISION_DB_SSLROOTCERT = $CaCertificate

    & $Python @arguments
    exit $LASTEXITCODE
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    $secure.Dispose()
    Remove-Item Env:COURTVISION_DB_PASSWORD, Env:COURTVISION_DB_HOST, Env:COURTVISION_DB_PORT, `
        Env:COURTVISION_DB_NAME, Env:COURTVISION_DB_USER, Env:COURTVISION_DB_SSLROOTCERT `
        -ErrorAction SilentlyContinue
}
