@echo off
rem Re-arm the paper desk after its kill switch stopped new trades.
cd /d "%~dp0\.."
if not exist ".venv-trenches\Scripts\python.exe" (echo Start the paper trader first with start-trenches.bat & pause & goto :eof)
echo The kill switch stops new trades after a deep drop from the equity peak.
echo Read the brief first (brief.bat). Resuming trades at half size until a new high.
set /p ok=Type YES to resume: 
if /i "%ok%"=="YES" (set "PYTHONPATH=%cd%\src" & ".venv-trenches\Scripts\python.exe" -m cody trenches resume) else (echo Nothing changed.)
pause
