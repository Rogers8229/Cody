@echo off
cd /d "%~dp0"
docker compose down
echo Stopped. Start again with start.bat; trade history is kept.
pause
