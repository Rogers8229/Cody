# Cody paper trading on Windows: test first, then trade with pretend money.
#
#   START.bat     first run: test both strategies on the last 30 days of
#                 Kraken prices, then start both paper bots. Later runs just
#                 (re)start the bots. Keeps your password and trade history.
#                 Opens Docker Desktop and waits for it if it is not running.
#   backtest.bat  re-test both strategies on the newest prices at any time.
#                 Running bots are not touched.
param([switch]$BacktestOnly, [int]$DockerWaitSeconds = 300)
# "Continue", not "Stop": Windows PowerShell 5.1 turns anything a program
# writes to stderr into a fatal error under "Stop", and docker writes
# progress there. Every docker call is checked through $LASTEXITCODE instead.
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot

Write-Host "Cody paper trading. Keep this window open: it shows what is happening."
Write-Host ""

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
  Write-Host "Docker Desktop is not installed. Opening its download page: install it,"
  Write-Host "then double-click START again."
  Start-Process "https://www.docker.com/products/docker-desktop/"
  exit 1
}

# "docker info" can hang while Docker Desktop is starting, so it runs as a job
# with a time limit instead of being allowed to freeze this window.
function Test-Docker([int]$TimeoutSeconds) {
  $job = Start-Job -ScriptBlock { docker info *> $null; $LASTEXITCODE }
  $finished = Wait-Job $job -Timeout $TimeoutSeconds
  $ok = $false
  if ($finished) {
    $out = @(Receive-Job $job)
    $ok = ($out.Count -gt 0 -and $out[-1] -eq 0)
  }
  Remove-Job $job -Force
  return $ok
}

Write-Host "Checking Docker Desktop..."
$ready = Test-Docker ([Math]::Min(30, $DockerWaitSeconds))
if (-not $ready) {
  $exe = $null
  if ($env:ProgramFiles) { $exe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe" }
  if ($exe -and (Test-Path $exe)) {
    Write-Host "Docker Desktop is not running yet, so I am starting it."
    Start-Process $exe
  } else {
    Write-Host "Docker Desktop is not running. Please open it from the Start menu; I will wait."
  }
  Write-Host "Waiting for it to say 'Engine running' (up to $([int]($DockerWaitSeconds / 60)) minutes)."
  Write-Host "If its window asks you to accept terms, sign in (you can skip that) or update WSL, do that now."
  $started = Get-Date
  $deadline = $started.AddSeconds($DockerWaitSeconds)
  $poll = [Math]::Min(10, [Math]::Max(1, [int]($DockerWaitSeconds / 10)))
  while (-not $ready -and (Get-Date) -lt $deadline) {
    Start-Sleep -Seconds $poll
    $elapsed = [int](((Get-Date) - $started).TotalSeconds)
    Write-Host ("  still waiting... {0}:{1:d2}" -f [int][Math]::Floor($elapsed / 60), [int]($elapsed % 60))
    $left = [int](($deadline - (Get-Date)).TotalSeconds)
    $ready = Test-Docker ([Math]::Max(5, [Math]::Min(20, $left)))
  }
  if (-not $ready) {
    Write-Host ""
    Write-Host "Docker Desktop is still not ready. Look at its window:"
    Write-Host "  - if it asks you to accept its terms, accept them"
    Write-Host "  - if it asks you to sign in, you can skip that"
    Write-Host "  - if it says WSL needs updating, or asks you to restart the PC, do that"
    Write-Host "When it says 'Engine running', double-click START again."
    exit 1
  }
}
Write-Host "Docker Desktop is running."

function New-Secret([int]$n) {
  $b = New-Object byte[] $n
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  ([Convert]::ToBase64String($b)) -replace '[/+=]', ''
}

if (-not (Test-Path .env)) {
  $text = @"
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
"@
  # LF line endings: Docker, PowerShell and Notepad all read them the same way.
  [IO.File]::WriteAllText((Join-Path $PSScriptRoot ".env"), ($text -replace "`r", "") + "`n")
  Write-Host "Created paper\.env with a new dashboard password."
}

New-Item -ItemType Directory -Force ..\freqtrade_user_data\logs | Out-Null
Write-Host ""
Write-Host "Getting the bot ready. The first time, this downloads about 1 GB and takes a few minutes."
docker compose build
if ($LASTEXITCODE -ne 0) { Write-Host "Docker could not build the bot image (see above)."; exit 1 }

$lastResult = "..\freqtrade_user_data\backtest_results\.last_result.json"
if ($BacktestOnly -or -not (Test-Path $lastResult)) {
  Write-Host ""
  Write-Host "Step 1 of 2: test both strategies on recent Kraken prices before any paper trading."
  Write-Host "Kraken only hands out its price history trade by trade, so the first download"
  Write-Host "takes roughly 10-20 minutes. Later tests only fetch what is new."
  Write-Host ""
  docker compose run --rm --no-deps gambler download-data --config /freqtrade/user_data/config.paper.json --config /freqtrade/user_data/config.webui.json --timeframes 5m --days 30 --dl-trades
  if ($LASTEXITCODE -ne 0) { Write-Host "Downloading Kraken prices failed (see above). Run this again to retry."; exit 1 }
  docker compose run --rm --no-deps gambler backtesting --config /freqtrade/user_data/config.paper.json --config /freqtrade/user_data/config.webui.json --strategy-list CodyGambler CodyGamblerTA --timeframe 5m --cache none
  if ($LASTEXITCODE -ne 0) { Write-Host "The backtest failed (see above)."; exit 1 }
  Write-Host ""
  Write-Host "Test done: the STRATEGY SUMMARY table above compares the two strategies."
  Write-Host "Read 'Tot Profit USD' and 'Drawdown'. Fees (0.40% a side) are included."
  if ($BacktestOnly) { exit 0 }
  Write-Host ""
  Write-Host "Step 2 of 2: paper trading. Pretend money, so a losing test costs nothing here;"
  Write-Host "it shows whether live prices agree with the test."
}

# Bots from the previous version of this package used these names and ports.
foreach ($old in "cody-paper-defaults", "cody-paper-winner") {
  docker container inspect $old *> $null
  if ($LASTEXITCODE -eq 0) { docker rm -f $old *> $null; Write-Host "Removed old bot $old." }
}
docker compose up -d --remove-orphans
if ($LASTEXITCODE -ne 0) { Write-Host "Docker could not start the bots (see above)."; exit 1 }

$pw = ((Get-Content .env | Where-Object { $_ -like 'FREQTRADE__API_SERVER__PASSWORD=*' }) -split '=', 2)[1]
Write-Host ""
Write-Host "Paper trading is running (dry run: pretend money, real Kraken prices)."
Write-Host ""
Write-Host "  Gambler            http://127.0.0.1:8080"
Write-Host "  Gambler + TA-Lib   http://127.0.0.1:8081"
Write-Host "  Log in with        username: cody   password: $pw"
Write-Host ""
Write-Host "Each bot loads a day of candles first, then checks every 5 minutes. They keep"
Write-Host "running while Docker Desktop is open, so set Docker Desktop to start when you"
Write-Host "sign in and keep the PC awake."
Write-Host ""
Write-Host "In the paper folder:  report.bat (scoreboard)   backtest.bat (re-test)"
Write-Host "                      logs.bat (live log)       stop.bat (stop the bots)"
Start-Process "http://127.0.0.1:8080"
