@echo off
setlocal
echo Sogravis Map - Create the online Essentia + CLAP setup ZIP
echo No runtimes, models, or installer tools are downloaded on this PC.
set "LOCAL_PY=%~dp0..\runtime\venv\Scripts\python.exe"
if exist "%LOCAL_PY%" (
  "%LOCAL_PY%" -B -E -s "%~dp0tools\build_online.py"
) else (
  py.exe -3 -B -E -s "%~dp0tools\build_online.py"
)
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo Setup export failed. A working Python 3.11+ is required on the build PC.
pause
exit /b %RESULT%
