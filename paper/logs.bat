@echo off
cd /d "%~dp0"
echo Live bot log. Close this window (or press Ctrl+C) to stop watching; the bots keep running.
docker compose logs -f --tail 50
