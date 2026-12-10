@echo off
echo Starting the backtest, one moment...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" -BacktestOnly
pause
