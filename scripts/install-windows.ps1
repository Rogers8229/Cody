# Start the paper desk at logon on Windows, and restart it if it stops.
# Run once in PowerShell:  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1
# Undo with:               powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Remove
param([switch]$Remove)
$name = "Cody Paper Desk"
if ($Remove) {
  Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
  Write-Host "Removed. The paper desk will no longer start at logon."
  exit 0
}
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not (Test-Path (Join-Path $repo ".env"))) { Write-Error "Create .env first: copy .env.example .env" }
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$repo\scripts\run-paper.ps1`"" `
  -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Installed. The paper desk is running and will start again at every logon."
Write-Host "Keep the PC from sleeping: Settings > System > Power > Sleep = Never (while plugged in)."
Write-Host "Check on it any time:  `$env:PYTHONPATH='src'; .venv\Scripts\python -m cody paper-status"
