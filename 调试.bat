@echo off
rem  debug launcher: keeps a console window open to see tracebacks
cd /d "%~dp0"
set "PY=C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python310\python.exe"
if not exist "%PY%" (
  echo [ERROR] python not found: %PY%
  pause
  exit /b 1
)
"%PY%" main.py
pause
