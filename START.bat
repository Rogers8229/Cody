@echo off
rem Start Cody paper trading. Same as paper\start.bat; it is up here so it is easy to find.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0paper\start.ps1"
pause
