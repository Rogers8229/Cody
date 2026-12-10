@echo off
rem Scoreboard. Uses Python inside the bot image, so you don't need Python installed.
cd /d "%~dp0.."
docker run --rm -v "%cd%:/w" -w /w --entrypoint python cody-freqtrade:latest paper/report.py %*
pause
