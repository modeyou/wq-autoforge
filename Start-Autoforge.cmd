@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Missing .venv\Scripts\python.exe. Install the project dependencies first.
  exit /b 1
)
if "%~1"=="" goto both
if /i "%~1"=="--web-only" goto web
if /i "%~1"=="--worker-only" goto worker
echo Usage: Start-Autoforge.cmd [--web-only ^| --worker-only]
exit /b 2

:both
start "Autoforge Web - 127.0.0.1:8899" "%PY%" -X utf8 -m wq_autoforge.cli web
goto worker

:web
start "Autoforge Web - 127.0.0.1:8899" "%PY%" -X utf8 -m wq_autoforge.cli web
exit /b %errorlevel%

:worker
start "Autoforge Worker" "%PY%" -X utf8 -m wq_autoforge.cli worker
exit /b %errorlevel%
