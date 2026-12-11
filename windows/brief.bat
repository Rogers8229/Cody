@echo off
rem Print the latest morning brief from the paper trader.
cd /d "%~dp0\.."
if exist paper_trenches\brief.md (type paper_trenches\brief.md) else (echo No brief yet: start the paper trader first with start-trenches.bat)
pause
