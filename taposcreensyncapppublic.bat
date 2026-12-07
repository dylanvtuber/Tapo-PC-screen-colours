@echo off
cd /d "%~dp0"
set PY=python
where py >nul 2>nul
if %errorlevel%==0 set PY=py
echo Installing what the app needs (first run only takes a minute)...
%PY% -m pip install --quiet tapo mss numpy
if errorlevel 1 (
  echo.
  echo Install failed. Is Python installed with "Add Python to PATH" ticked?
  pause
  exit /b 1
)
%PY% -m pip install --quiet pyaudiowpatch
if errorlevel 1 echo Note: sound sync could not be installed. Everything else will still work.
%PY% tapo_screen_sync.py
if errorlevel 1 pause
