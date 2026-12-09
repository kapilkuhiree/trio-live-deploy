@echo off
setlocal EnableExtensions
REM ===========================================================================
REM  TRIO weekday LIVE options session - 2026-12-02 - Zerodha NFO
REM  REAL ORDERS.  ORB only | ladder 12/15/20/25 | +30% target
REM  Max 2 entries/day | 2 slots | hard flat 15:10 IST
REM
REM  What this does:
REM    1) read-only preflight (date lock, token, NFO, cash, flat book, chain)
REM    2) aborts if preflight reports BLOCKED / BELOW FLOOR / FAILED / MISSING
REM    3) starts the live loop and appends everything to the log files
REM
REM  Logs:
REM    output\preflight_20261202_live.log
REM    output\session_20261202_live.log
REM    output\trade_log.jsonl                      (trade/exit events)
REM    %LOCALAPPDATA%\TRIO\options_intraday\live_2026-12-02.json  (state)
REM
REM  Refresh the Kite token first if the day changed:
REM    "C:\Python314\python.exe" scripts\kite_token_refresh.py
REM
REM  If the session dies while a position is still open, do NOT just re-run
REM  this file (the flat-account guard refuses).  Either resume:
REM    "C:\Python314\python.exe" scripts\weekday_live.py --resume --weekday-live 2026-12-02 --confirm WEEKDAY-LIVE
REM  or square off manually:
REM    "C:\Python314\python.exe" scripts\weekday_live.py --flatten
REM ===========================================================================
title TRIO LIVE 2026-12-02 (Zerodha NFO)
cd /d "C:\Users\Kapil Kuhire\Downloads\TRIO_IMPLEMENTATION-main"

set PYTHONIOENCODING=utf-8
set TRIO_MARKET_DATA_PROVIDER=zerodha
set TRADING_MODE=options_intraday
set TRIO_OPTIONS_SCAN_UNDERLYINGS=NIFTY

set "PY=C:\Python314\python.exe"
set "SESSION=2026-12-02"
set "LOGDIR=output"
set "PRELOG=%LOGDIR%\preflight_20261202_live.log"
set "LIVELOG=%LOGDIR%\session_20261202_live.log"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"

echo ===========================================================================
echo  TRIO LIVE SESSION - %SESSION% - Zerodha NFO (REAL ORDERS)
echo  started %DATE% %TIME%
echo ===========================================================================
echo.

echo [1/2] Preflight (read-only, no orders)...
"%PY%" -u scripts\weekday_live.py --preflight --weekday-live %SESSION% --underlyings NIFTY > "%PRELOG%" 2>&1
type "%PRELOG%"
findstr /I /C:"BLOCKED" /C:"BELOW FLOOR" /C:"FAILED" /C:"MISSING" "%PRELOG%" >nul
if not errorlevel 1 goto :preflight_failed
echo.
echo Preflight OK.
echo.

echo [2/2] Starting LIVE trading - REAL Zerodha NFO orders will be placed.
echo       Press Ctrl+C to stop; the runner will try to flatten on exit.
echo.
"%PY%" -u scripts\weekday_live.py --weekday-live %SESSION% --underlyings NIFTY --interval 10 --confirm WEEKDAY-LIVE >> "%LIVELOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo.
echo Session ended (exit code %RC%).
echo Log: %LIVELOG%
if not "%RC%"=="0" (
  echo.
  echo WARNING: non-zero exit - verify the account is flat:
  echo   "%PY%" scripts\weekday_live.py --flatten
)
echo.
pause
endlocal & exit /b %RC%

:preflight_failed
echo.
echo ===========================================================================
echo  PREFLIGHT FAILED - live trading was NOT started.
echo ===========================================================================
echo  Fix the items flagged above, then run this file again.
echo  If the Kite token is stale, refresh it first:
echo    "%PY%" scripts\kite_token_refresh.py
echo.
pause
endlocal & exit /b 1
