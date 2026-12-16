@echo off
setlocal
rem WatchParty launcher - starts the web server + Discord bot from this folder.
cd /d "%~dp0"

rem project venv ONLY - ambient PATH python may lack discord.py
if not exist ".venv\Scripts\python.exe" (
  echo ERROR: project venv missing. Run:
  echo   py -3.13 -m venv ".venv"
  echo   ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  pause
  exit /b 1
)

rem Scrub inherited env BEFORE using the venv python: PYTHONPATH/PYTHONHOME can
rem shadow or break it, and the dev-only endpoint must stay off for a launch.
set "PYTHONPATH="
set "PYTHONHOME="
set "VIRTUAL_ENV="
set "WATCHPARTY_DEV=0"

rem Read the configured port (default 8090) so the double-start guard covers it.
set "PORT=8090"
if exist "config.json" (
  for /f "usebackq delims=" %%P in (`".venv\Scripts\python.exe" -c "import json;print(int(json.load(open('config.json',encoding='utf-8')).get('port',8090)))" 2^>nul`) do set "PORT=%%P"
)

rem Guard: refuse to double-start if the configured port is already held.
netstat -ano | findstr /R /C:":%PORT% .*LISTENING" >nul
if not errorlevel 1 (
  echo WatchParty already listening on :%PORT% - not starting again.
  exit /b 1
)

start "WatchParty" /min ".venv\Scripts\python.exe" watchparty.py
echo Started on :%PORT%. Log: %~dp0logs\watchparty.log
