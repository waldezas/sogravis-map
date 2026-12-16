@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\setup\start.ps1"
if errorlevel 1 (
  echo.
  echo Sogravis did not start. See the message above, then run this file again.
  pause
  exit /b 1
)
