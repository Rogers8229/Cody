# Show how the paper desk is doing.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\status.ps1
Set-Location (Join-Path $PSScriptRoot "..")
$env:PYTHONPATH = "src"
$env:PYTHONIOENCODING = "utf-8"
$out = "paper"
if (Test-Path ".env") {
  foreach ($line in Get-Content ".env") {
    if (($line -replace "#.*$", "").Trim() -match "^CODY_OUT\s*=\s*(.+)$") { $out = $Matches[1].Trim() }
  }
}
& .venv\Scripts\python.exe -m cody paper-status --out $out
