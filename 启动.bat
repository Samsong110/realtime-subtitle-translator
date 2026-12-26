@echo off
rem  realtime subtitle window launcher  (ASCII only, no chinese in this file)
cd /d "%~dp0"
set "PY=C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python310\pythonw.exe"
if not exist "%PY%" (
  echo [ERROR] python not found: %PY%
  pause
  exit /b 1
)
start "" "%PY%" main.py
exit /b 0
