@echo off
rem Delete the paper account and start over (prices are downloaded again).
cd /d "%~dp0\.."
echo This deletes the paper account in paper_trenches (journal, trades, equity).
set /p ok=Type YES to delete it: 
if /i "%ok%"=="YES" (rmdir /s /q paper_trenches & echo Deleted. Run start-trenches.bat to open a new account.) else (echo Nothing deleted.)
pause
