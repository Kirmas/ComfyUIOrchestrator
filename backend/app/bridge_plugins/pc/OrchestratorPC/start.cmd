@echo off
rem Starts the Orchestrator companion. The first run downloads Python and Claude
rem into this folder (runtime\ and data\); nothing is installed into Windows.
setlocal
cd /d "%~dp0"
title Orchestrator PC
set "PY=runtime\python.exe"
if exist "%PY%" goto run
echo Downloading Python (11 MB, once)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0get_python.ps1"
if errorlevel 1 goto failed
if not exist "%PY%" goto failed
:run
set "ORCHESTRATOR_PC_LOOP=1"
set ARGS=%*
:again
"%PY%" -X utf8 companion.py %ARGS%
if errorlevel 76 goto ended
if errorlevel 75 goto updated
:ended
if errorlevel 1 pause
exit /b
:updated
rem It put a newer version of itself in place: run that one.
set ARGS=
goto again
:failed
echo Could not download Python. Check the internet connection and run start.cmd again.
pause
