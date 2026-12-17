@echo off
setlocal
for %%I in ("%~dp0..") do set "PAW_DIR=%%~fI"
set "PAW_PYTHON=%PAW_DIR%\paw_env\python.exe"
if not exist "%PAW_PYTHON%" (
  echo Paw: paw_env\python.exe was not found. See README.md to prepare it.
  exit /b 1
)
"%PAW_PYTHON%" "%PAW_DIR%\paw.py" %*
