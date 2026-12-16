@echo off
rem WatchParty launcher - starts the web server + Discord bot from this folder.
rem Guard: refuse to double-start if :8090 is already held.
netstat -ano | findstr /R /C:":8090 .*LISTENING" >nul
if %errorlevel%==0 (
  echo WatchParty already listening on :8090 - not starting again.
  exit /b 1
)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo ERROR: project venv missing. Run:
  echo   py -3.13 -m venv ".venv"
  echo   ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  pause
  exit /b 1
)
start "WatchParty" /min ".venv\Scripts\python.exe" watchparty.py
echo Started. Log: %~dp0logs\watchparty.log
