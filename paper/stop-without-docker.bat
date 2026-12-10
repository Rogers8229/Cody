@echo off
echo Stopping the bots, one moment...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0native.ps1" stop
pause
