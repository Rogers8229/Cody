@echo off
rem Cody Trenches paper trader. Pretend money, real Kraken prices, no keys, no Docker.
rem Double-click to start. Leave the window open; it updates every hour.
cd /d "%~dp0\.."
set "PY="
where py >nul 2>nul
if not errorlevel 1 (set "PY=py -3" & goto havepy)
where python >nul 2>nul
if not errorlevel 1 (set "PY=python" & goto havepy)
goto nopython
:havepy
if not exist ".venv-trenches\Scripts\python.exe" (
  echo First run: installing numpy, pandas and pyyaml into .venv-trenches ^(about 1 minute^)...
  %PY% -m venv .venv-trenches || goto nopython
  ".venv-trenches\Scripts\python.exe" -m pip install --quiet --upgrade pip
  ".venv-trenches\Scripts\python.exe" -m pip install --quiet numpy pandas pyyaml || goto pipfail
)
set "PYTHONPATH=%cd%\src"
echo Starting the paper trader. The first run takes about 5 minutes to load prices.
".venv-trenches\Scripts\python.exe" -m cody trenches paper %*
pause
goto :eof
:nopython
echo.
echo Python is not installed. Install Python 3.11 or newer from https://www.python.org/downloads/
echo IMPORTANT: on the first installer screen, tick "Add python.exe to PATH".
echo Then double-click start-trenches.bat again.
start "" https://www.python.org/downloads/
pause
goto :eof
:pipfail
echo.
echo Could not install the Python packages. Check your internet connection and try again.
rmdir /s /q .venv-trenches
pause
