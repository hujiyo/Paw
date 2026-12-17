@echo off
setlocal
set "PAW_PYTHON=%~dp0paw_env\python.exe"
if not exist "%PAW_PYTHON%" (
  echo Paw: paw_env\python.exe was not found. See README.md to prepare it.
  exit /b 1
)
"%PAW_PYTHON%" "%~dp0src\backend\paw.py" %*
