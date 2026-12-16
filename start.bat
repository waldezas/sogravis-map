@echo off
setlocal
cd /d "%~dp0"
if not exist "runtime\venv\Scripts\python.exe" (
  echo Windows Python environment is missing. See runtime\README.md for setup.
  pause
  exit /b 1
)
"runtime\venv\Scripts\python.exe" -m app.backend.launcher
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" pause
endlocal & exit /b %RESULT%
