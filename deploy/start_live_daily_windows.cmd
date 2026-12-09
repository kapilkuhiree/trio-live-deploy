@echo off
setlocal EnableExtensions
REM start_live_daily_windows.cmd - server/laptop entrypoint (Windows)
REM Safe by default: preflight only unless you pass --live.
REM
REM Usage:
REM   deploy\start_live_daily_windows.cmd --preflight-only
REM   deploy\start_live_daily_windows.cmd --dry-run --once
REM   deploy\start_live_daily_windows.cmd --live              (REAL ORDERS)

cd /d "%~dp0\.."
set "ROOT=%CD%"
set PYTHONIOENCODING=utf-8
set TRIO_MARKET_DATA_PROVIDER=zerodha
set TRADING_MODE=options_intraday
set TRIO_OPTIONS_SCAN_UNDERLYINGS=NIFTY

if not defined PY set "PY=C:\Python314\python.exe"
if not exist "%ROOT%\.env" (
  echo FATAL: %ROOT%\.env missing. Copy .env.example and fill Zerodha keys.
  exit /b 2
)

for /f %%i in ('powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd')"') do set "DATE_IST=%%i"
set "LOGDIR=%ROOT%\output"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
set "LOG=%LOGDIR%\session_%DATE_IST%_server.log"
set "PRELOG=%LOGDIR%\preflight_%DATE_IST%_server.log"

echo === TRIO daily start %DATE% %TIME% ===>> "%LOG%"

"%PY%" -u scripts\weekday_live.py --preflight --weekday-live %DATE_IST% --underlyings NIFTY > "%PRELOG%" 2>&1
type "%PRELOG%"
findstr /I /C:"BLOCKED" /C:"BELOW FLOOR" /C:"FAILED" /C:"MISSING" "%PRELOG%" >nul
if not errorlevel 1 (
  echo PREFLIGHT FAILED - not starting. See %PRELOG%
  exit /b 1
)

set "MODE=--preflight-only"
set "EXTRA="
:args
if "%~1"=="" goto run
if /I "%~1"=="--live" (set "MODE=--live") else (set "EXTRA=%EXTRA% %~1")
shift
goto args

:run
echo Preflight OK. Mode=%MODE%
"%PY%" -u deploy\run_daily.py --date %DATE_IST% --underlyings NIFTY %MODE% %EXTRA% >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo exit %RC%>> "%LOG%"
exit /b %RC%
