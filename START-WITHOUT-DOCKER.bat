@echo off
rem Cody paper trading without Docker: Python + Freqtrade in Cody\.venv.
echo Starting Cody paper trading (no Docker), one moment...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0paper\native.ps1" start
pause
