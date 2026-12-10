@echo off
echo Building the scoreboard, one moment...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0native.ps1" report
pause
