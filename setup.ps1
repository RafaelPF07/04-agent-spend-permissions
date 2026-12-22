# Idempotent project setup. Run from the project folder: ./setup.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "uv is not installed. Install it with:"
    Write-Host '  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"'
    exit 1
}

uv sync
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    Write-Host "Created .env from .env.example (fake payment provider, no keys needed)."
}

if (-not (Test-Path .git)) {
    git init
    git add -A
    git commit -m "chore: initial scaffold"
}

uv run pytest -q
exit $LASTEXITCODE
