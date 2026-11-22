@echo off
rem WatchParty launcher for PC1 (D:\AISHIT\hermesworkspace\projects\watchparty)
rem Guard: refuse to double-start if :8090 is already held.
netstat -ano | findstr /R /C:":8090 .*LISTENING" >nul
if %errorlevel%==0 (
  echo WatchParty already listening on :8090 - not starting again.
  exit /b 1
)
cd /d "D:\AISHIT\hermesworkspace\projects\watchparty"
start "WatchParty" /min ".venv\Scripts\python.exe" watchparty.py
echo Started. Log: D:\AISHIT\hermesworkspace\projects\watchparty\logs\watchparty.log
