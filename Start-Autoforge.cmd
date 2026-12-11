@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
for /f "usebackq delims=" %%K in (`powershell.exe -NoProfile -NonInteractive -Command "[Environment]::GetEnvironmentVariable('WQ_TIANXICODE_API_KEY','User')"`) do set "WQ_TIANXICODE_API_KEY=%%K"
if not defined WQ_TIANXICODE_API_KEY (
  echo Missing user environment variable WQ_TIANXICODE_API_KEY.
  exit /b 1
)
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
