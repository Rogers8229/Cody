# Run the paper desk forever on Windows: restart it if it stops.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\run-paper.ps1
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

if (-not (Test-Path ".env")) {
  Write-Error "No .env file. Copy .env.example to .env and put your RPC key in it."
}
foreach ($line in Get-Content ".env") {
  $l = ($line -replace "#.*$", "").Trim()
  if ($l -match "^\s*([A-Z_]+)\s*=\s*(.*)$") {
    [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim(), "Process")
  }
}
if (-not $env:SOLANA_RPC_URL -or $env:SOLANA_RPC_URL -like "*YOUR_KEY*") {
  Write-Error "SOLANA_RPC_URL is not set in .env"
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
  Write-Host "First run: creating .venv and installing requirements"
  if (Get-Command py -ErrorAction SilentlyContinue) { py -3 -m venv .venv }
  elseif (Get-Command python -ErrorAction SilentlyContinue) { python -m venv .venv }
  else { Write-Error "Python not found. Install it from python.org (tick 'Add python.exe to PATH')." }
  .venv\Scripts\pip install -q -r requirements.txt
}
$py = ".venv\Scripts\python.exe"
$rules = if ($env:CODY_RULES) { $env:CODY_RULES } else { "config/desk.yaml" }
$tick = if ($env:CODY_TICK) { $env:CODY_TICK } else { "5" }
$out = if ($env:CODY_OUT) { $env:CODY_OUT } else { "paper" }
New-Item -ItemType Directory -Force -Path $out | Out-Null
$env:PYTHONPATH = "src"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
$ErrorActionPreference = "Continue"

while ($true) {
  Add-Content "$out\runner.log" "$((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm')) starting paper desk"
  & $py -m cody paper --rules $rules --tick $tick --out $out *>> "$out\console.log"
  Add-Content "$out\runner.log" "$((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm')) desk exited ($LASTEXITCODE), restarting in 30s"
  Start-Sleep -Seconds 30
}
