@echo off
rem WatchParty launcher — runs the web server + Discord bot
setlocal
cd /d "%~dp0"
set WATCHPARTY_DEV=0

rem project venv ONLY — ambient PATH python may lack discord.py
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo ERROR: project venv missing at %PY%
    echo Fix:  py -3.13 -m venv "%~dp0.venv"
    echo       "%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
    pause
    exit /b 1
)

"%PY%" watchparty.py
pause
