# Cody paper trading on Windows WITHOUT Docker.
#
# Python and Freqtrade go into a private folder, Cody\.venv. Nothing else is
# installed, except Python itself when this PC has no Python 3.11-3.13: then
# Python 3.13 is installed for this user only, through winget.
#
#   START-WITHOUT-DOCKER.bat            first run: install, test both strategies
#                                       on 30 days of Kraken prices, then start
#                                       both paper bots. Later runs just start
#                                       the bots. Keeps password and history.
#   paper\backtest-without-docker.bat   re-test on the newest prices
#   paper\report-without-docker.bat     scoreboard
#   paper\stop-without-docker.bat       stop both bots
param([ValidateSet("start", "backtest", "report", "stop")][string]$Action = "start")
# "Continue", not "Stop": Windows PowerShell 5.1 turns anything a program
# writes to stderr into a fatal error under "Stop". Exit codes are checked.
$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$FreqtradeVersion = "2026.11"   # the version Cody was tested with
$OnWindows = ($env:OS -eq "Windows_NT")
$Venv = Join-Path $Root ".venv"
$PidFile = Join-Path $Root "freqtrade_user_data/bots-without-docker.pids"
$Bots = @(
  @{ Name = "gambler";    Strategy = "CodyGambler";   Port = 8080 },
  @{ Name = "gambler-ta"; Strategy = "CodyGamblerTA"; Port = 8081 }
)
$script:VPy = $null
$script:BacktestOk = $false

# Freqtrade loads Cody's rules from src/ and its settings from config/exchange.yaml.
$env:PYTHONPATH = Join-Path $Root "src"
$env:CODY_CONFIG = Join-Path $Root "config/exchange.yaml"
# Freqtrade prints tables with box-drawing characters: never let a narrow
# Windows code page turn them into a crash.
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

function Find-Python {
  # A Python that Freqtrade supports, never the Microsoft Store placeholder.
  if (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($v in "3.13", "3.12", "3.11") {
      $exe = & py "-$v" -c "import sys; print(sys.executable)" 2>$null
      if ($LASTEXITCODE -eq 0 -and $exe) { return ("$($exe | Select-Object -Last 1)").Trim() }
    }
  }
  foreach ($name in "python", "python3") {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") {
      $ver = & $cmd.Source -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
      if ($LASTEXITCODE -eq 0 -and (@("3.11", "3.12", "3.13") -contains "$ver".Trim())) {
        return $cmd.Source
      }
    }
  }
  if ($env:LOCALAPPDATA) {
    $local = Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"
    if (Test-Path $local) { return $local }
  }
  return $null
}

function Get-VenvPython {
  foreach ($rel in "Scripts\python.exe", "bin/python") {
    $p = Join-Path $Venv $rel
    if (Test-Path $p) { return $p }
  }
  return $null
}

function Install-Everything {
  # Sets $script:VPy to the bot's private Python, or leaves it $null on failure.
  $vpy = Get-VenvPython
  if (-not $vpy) {
    $py = Find-Python
    if (-not $py -and (Get-Command winget -ErrorAction SilentlyContinue)) {
      Write-Host "Python is not installed. Installing Python 3.13 for this user (official build, through winget)..."
      winget install --id Python.Python.3.13 -e --scope user --silent --accept-package-agreements --accept-source-agreements
      $py = Find-Python
    }
    if (-not $py) {
      Write-Host ""
      Write-Host "Please install Python 3.13 from the page that just opened. On its first"
      Write-Host "screen, tick 'Add python.exe to PATH'. Then run START-WITHOUT-DOCKER again."
      Start-Process "https://www.python.org/downloads/windows/"
      return
    }
    Write-Host "Using Python: $py"
    Write-Host "Creating the bot's private Python folder (Cody\.venv)..."
    & $py -m venv $Venv
    $vpy = Get-VenvPython
    if (-not $vpy) { Write-Host "Could not create Cody\.venv (see above)."; return }
  }
  $marker = Join-Path $Venv "cody-freqtrade-version.txt"
  $have = ""
  if (Test-Path $marker) { $have = (Get-Content $marker -Raw).Trim() }
  if ($have -ne $FreqtradeVersion) {
    Write-Host ""
    Write-Host "Installing Freqtrade $FreqtradeVersion and TA-Lib. The first time, this downloads about 200 MB."
    & $vpy -m pip install --disable-pip-version-check --upgrade pip
    & $vpy -m pip install --disable-pip-version-check "freqtrade==$FreqtradeVersion" pyyaml
    if ($LASTEXITCODE -ne 0) { Write-Host "Installing Freqtrade failed (see above). Run this again to retry."; return }
    Write-Host "Installing the Freqtrade dashboard..."
    & $vpy -m freqtrade install-ui
    if ($LASTEXITCODE -eq 0) {
      Set-Content -Path $marker -Value $FreqtradeVersion
    } else {
      Write-Host "The dashboard pages could not be downloaded right now. The bots still run;"
      Write-Host "this is retried the next time you start."
    }
  }
  $script:VPy = $vpy
}

function New-Secret([int]$n) {
  $b = New-Object byte[] $n
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  ([Convert]::ToBase64String($b)) -replace '[/+=]', ''
}

function Initialize-Secrets {
  # The same paper\.env the Docker version uses: one password for both.
  $envFile = Join-Path $Root "paper/.env"
  if (-not (Test-Path $envFile)) {
    $text = @"
# Created by Cody's start scripts. Keep this file private; it is git-ignored.
FREQTRADE__API_SERVER__PASSWORD=$(New-Secret 18)
FREQTRADE__API_SERVER__JWT_SECRET_KEY=$(New-Secret 32)
FREQTRADE__API_SERVER__WS_TOKEN=$(New-Secret 24)

# Optional: trade alerts on your phone through Telegram. Create a bot with
# @BotFather, get your chat id from @userinfobot, fill these in, remove the #,
# and start again.
# FREQTRADE__TELEGRAM__ENABLED=true
# FREQTRADE__TELEGRAM__TOKEN=
# FREQTRADE__TELEGRAM__CHAT_ID=
"@
    # LF line endings: Docker, PowerShell and Notepad all read them the same way.
    [IO.File]::WriteAllText($envFile, ($text -replace "`r", "") + "`n")
    Write-Host "Created paper\.env with a new dashboard password."
  }
  foreach ($line in Get-Content $envFile) {
    if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') {
      Set-Item -Path "env:$($Matches[1])" -Value $Matches[2]
    }
  }
}

function Invoke-Backtest {
  # Sets $script:BacktestOk.
  $script:BacktestOk = $false
  Write-Host ""
  Write-Host "Testing both strategies on recent Kraken prices before any paper trading."
  Write-Host "Kraken only hands out its price history trade by trade, so the first download"
  Write-Host "takes roughly 10-20 minutes. Later tests only fetch what is new."
  Write-Host ""
  # config.webui.json too: the dashboard password is in the environment, and
  # Freqtrade rejects it unless the file that switches the dashboard on is loaded.
  & $script:VPy -m freqtrade download-data --userdir freqtrade_user_data -c freqtrade_user_data/config.paper.json -c freqtrade_user_data/config.webui.json --timeframes 5m --days 30 --dl-trades
  if ($LASTEXITCODE -ne 0) { Write-Host "Downloading Kraken prices failed (see above). Run this again to retry."; return }
  & $script:VPy -m freqtrade backtesting --userdir freqtrade_user_data -c freqtrade_user_data/config.paper.json -c freqtrade_user_data/config.webui.json --strategy-list CodyGambler CodyGamblerTA --timeframe 5m --cache none
  if ($LASTEXITCODE -ne 0) { Write-Host "The backtest failed (see above)."; return }
  Write-Host ""
  Write-Host "Test done: the STRATEGY SUMMARY table above compares the two strategies."
  Write-Host "Read 'Tot Profit' and 'Drawdown'. Fees (0.40% a side) are included."
  $script:BacktestOk = $true
}

function Get-BotProcesses {
  $found = @()
  if (Test-Path $PidFile) {
    foreach ($line in Get-Content $PidFile) {
      $parts = "$line".Trim() -split '\s+'
      if ($parts.Count -ge 2) {
        $p = Get-Process -Id ([int]$parts[1]) -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -like "python*") { $found += $p }
      }
    }
  }
  return $found
}

function Start-Bots {
  New-Item -ItemType Directory -Force (Join-Path $Root "freqtrade_user_data/logs") | Out-Null
  # Dashboards answer on this computer only, never on the network.
  $env:FREQTRADE__API_SERVER__LISTEN_IP_ADDRESS = "127.0.0.1"
  $lines = @()
  foreach ($b in $Bots) {
    $env:FREQTRADE__API_SERVER__LISTEN_PORT = "$($b.Port)"
    $env:FREQTRADE__BOT_NAME = "cody-paper-$($b.Name)"
    $ftArgs = @("-m", "freqtrade", "trade", "--strategy", $b.Strategy,
      "--userdir", "freqtrade_user_data",
      "-c", "freqtrade_user_data/config.paper.json",
      "-c", "freqtrade_user_data/config.webui.json",
      "--db-url", "sqlite:///freqtrade_user_data/paper-$($b.Name).sqlite",
      "--logfile", "freqtrade_user_data/logs/paper-$($b.Name).log")
    $opts = @{ FilePath = $script:VPy; ArgumentList = $ftArgs; WorkingDirectory = $Root; PassThru = $true }
    if ($OnWindows) {
      $opts.WindowStyle = "Minimized"
    } else {
      $opts.RedirectStandardOutput = Join-Path $Root "freqtrade_user_data/logs/$($b.Name).stdout.log"
      $opts.RedirectStandardError = Join-Path $Root "freqtrade_user_data/logs/$($b.Name).stderr.log"
    }
    $p = Start-Process @opts
    $lines += "$($b.Name) $($p.Id)"
    Write-Host "Started bot $($b.Name) ($($b.Strategy)) on http://127.0.0.1:$($b.Port)"
  }
  Set-Content -Path $PidFile -Value $lines
}

function Stop-Bots {
  $procs = @(Get-BotProcesses)
  foreach ($p in $procs) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
  if ($OnWindows) {
    # The .venv python.exe starts the real Python as a child: stop those too.
    try {
      Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
        Where-Object { $_.CommandLine -like "*freqtrade*trade*paper-gambler*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    } catch { }
  }
  Remove-Item $PidFile -ErrorAction SilentlyContinue
  Write-Host "Stopped $($procs.Count) bot(s). Trade history is kept; START-WITHOUT-DOCKER starts them again."
}

function Wait-Api([int]$Port, [int]$Seconds = 120) {
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    try {
      $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$Port/api/v1/ping"
      if ($r.StatusCode -eq 200) { return $true }
    } catch { }
    Start-Sleep -Seconds 3
  }
  return $false
}

function Show-Login {
  Write-Host ""
  Write-Host "Paper trading is running (dry run: pretend money, real Kraken prices)."
  Write-Host ""
  Write-Host "  Gambler            http://127.0.0.1:8080"
  Write-Host "  Gambler + TA-Lib   http://127.0.0.1:8081"
  Write-Host "  Log in with        username: cody   password: $env:FREQTRADE__API_SERVER__PASSWORD"
  Write-Host ""
  Write-Host "The two bots run in two small minimized windows on the taskbar. Leave them"
  Write-Host "open: closing one stops that bot. After the PC restarts, run START-WITHOUT-DOCKER again."
  Write-Host ""
  Write-Host "In the paper folder:  report-without-docker (scoreboard)   backtest-without-docker (re-test)"
  Write-Host "                      stop-without-docker (stop both bots)"
}

# --- main ----------------------------------------------------------------
Write-Host "Cody paper trading, no Docker. Keep this window open: it shows what is happening."
Write-Host ""

if ($Action -eq "stop") { Stop-Bots; exit 0 }

Install-Everything
if (-not $script:VPy) { exit 1 }

if ($Action -eq "report") {
  & $script:VPy (Join-Path $Root "paper/report.py")
  exit 0
}
if ($Action -eq "backtest") {
  Invoke-Backtest
  if ($script:BacktestOk) { exit 0 } else { exit 1 }
}

Initialize-Secrets
$running = @(Get-BotProcesses)
if ($running.Count -ge $Bots.Count) {
  Write-Host "The bots are already running."
  Show-Login
  Start-Process "http://127.0.0.1:8080"
  exit 0
}
if ($running.Count -gt 0) { Stop-Bots }   # restart a half-running pair cleanly

if (-not (Test-Path "freqtrade_user_data/backtest_results/.last_result.json")) {
  Write-Host ""
  Write-Host "Step 1 of 2: test both strategies before any paper trading."
  Invoke-Backtest
  if (-not $script:BacktestOk) { exit 1 }
  Write-Host ""
  Write-Host "Step 2 of 2: paper trading. Pretend money, so a losing test costs nothing here;"
  Write-Host "it shows whether live prices agree with the test."
}

Write-Host ""
Start-Bots
Write-Host "Waiting for the dashboard to answer (up to 2 minutes)..."
if (Wait-Api 8080) {
  Show-Login
  Start-Process "http://127.0.0.1:8080"
} else {
  Show-Login
  Write-Host ""
  Write-Host "The dashboard has not answered yet. Open http://127.0.0.1:8080 in a minute. If it"
  Write-Host "never does, the reason is in freqtrade_user_data\logs\paper-gambler.log"
}
