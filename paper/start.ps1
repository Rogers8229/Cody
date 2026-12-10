# Start both Cody paper-trading bots on Windows. Safe to run again:
# it keeps your dashboard password and your paper trade history.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
  Write-Host "Docker is not installed. Get Docker Desktop: https://www.docker.com/products/docker-desktop/"
  Start-Process "https://www.docker.com/products/docker-desktop/"
  exit 1
}
docker info *> $null
if ($LASTEXITCODE -ne 0) {
  Write-Host "Docker Desktop is installed but not running. Open Docker Desktop, wait for it to say 'Engine running', then run this again."
  exit 1
}

function New-Secret([int]$n) {
  $b = New-Object byte[] $n
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  ([Convert]::ToBase64String($b)) -replace '[/+=]', ''
}

if (-not (Test-Path .env)) {
  @"
# Created by paper/start.ps1. Keep this file private; it is git-ignored.
FREQTRADE__API_SERVER__PASSWORD=$(New-Secret 18)
FREQTRADE__API_SERVER__JWT_SECRET_KEY=$(New-Secret 32)
FREQTRADE__API_SERVER__WS_TOKEN=$(New-Secret 24)

# Optional: trade alerts on your phone through Telegram. Create a bot with
# @BotFather, get your chat id from @userinfobot, fill these in, remove the #,
# and run start.bat again.
# FREQTRADE__TELEGRAM__ENABLED=true
# FREQTRADE__TELEGRAM__TOKEN=
# FREQTRADE__TELEGRAM__CHAT_ID=
"@ | Set-Content -Encoding ascii .env
  Write-Host "Created paper\.env with a new dashboard password."
}

New-Item -ItemType Directory -Force ..\freqtrade_user_data\logs | Out-Null
docker compose up -d --build
if ($LASTEXITCODE -ne 0) { Write-Host "Docker could not start the bots (see above)."; exit 1 }

$pw = ((Get-Content .env | Where-Object { $_ -like 'FREQTRADE__API_SERVER__PASSWORD=*' }) -split '=', 2)[1]
Write-Host ""
Write-Host "Paper trading is running (dry run: pretend money, real Kraken prices)."
Write-Host ""
Write-Host "  Default settings   http://127.0.0.1:8080"
Write-Host "  Sweep winner       http://127.0.0.1:8081"
Write-Host "  Log in with        username: cody   password: $pw"
Write-Host ""
Write-Host "The bots need about 5 minutes to load candles before they can trade."
Write-Host "Expect a handful of trades a day. They keep running while Docker Desktop"
Write-Host "is open, so set Docker Desktop to start when you sign in and keep the PC awake."
Write-Host ""
Write-Host "  Scoreboard:  report.bat     Live log:  logs.bat     Stop:  stop.bat"
Start-Process "http://127.0.0.1:8080"
