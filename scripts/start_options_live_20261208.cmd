@echo off
setlocal EnableExtensions
REM ===========================================================================
REM  TRIO weekday LIVE options session - 2026-12-08 (Tuesday) - Zerodha NFO
REM  REAL ORDERS.  ORB only | ladder 10/15/20/25/30 + 30% target | +30% exit
REM  Max 1 entry/day | hard flat 15:10 IST | Rs 23,000 premium cap/position
REM
REM  *** 2026-12-08 IS THE NIFTY WEEKLY EXPIRY (Tuesday). ***
REM  The scanner prefers the nearest weekly, so the selected contract will be
REM  same-day (0-DTE) expiry.  Expect small premiums, fast decay and a much
REM  wider % swing than a normal day: the 20% stop can be hit by noise alone.
REM  The Rs 23,000 premium cap still binds, so this is a sizing check as much
REM  as an entry check.
REM
REM  Policy is pinned in scripts\weekday_live.py (LIVE_STRATEGIES,
REM  LIVE_PROFIT_LOCK_RUNGS, LIVE_TARGET_FRACTION, LIVE_MAX_DAILY_ENTRIES,
REM  LIVE_EARLIEST_ENTRY_BY_STRATEGY, LIVE_SECOND_ENTRY_DELAY_BY_STRATEGY).
REM  Edit those constants only if this session should run a different book -
REM  the options_intraday.yaml overlay does NOT override them for live sessions.
REM
REM  What this does:
REM    1) read-only preflight (date lock, token, NFO, cash, flat book, chain)
REM    2) aborts if preflight reports BLOCKED / BELOW FLOOR / FAILED / MISSING
REM    3) starts the live loop and appends everything to the log files
REM
REM  Logs:
REM    output\preflight_20261208_live.log
REM    output\session_20261208_live.log
REM    output\trade_log.jsonl                                        (events)
REM    %LOCALAPPDATA%\TRIO\options_intraday\live_2026-12-08.json     (state)
REM
REM  Refresh the Kite token FIRST (it expires at midnight IST every day):
REM    "C:\Python314\python.exe" scripts\kite_token_refresh.py
REM
REM  If the session dies while a position is still open, do NOT just re-run
REM  this file (the flat-account guard refuses).  Either resume:
REM    "C:\Python314\python.exe" scripts\weekday_live.py --resume --weekday-live 2026-12-08 --confirm WEEKDAY-LIVE
REM  or square off manually:
REM    "C:\Python314\python.exe" scripts\weekday_live.py --flatten
REM ===========================================================================
title TRIO LIVE 2026-12-08 (Zerodha NFO)
cd /d "C:\Users\Kapil Kuhire\Downloads\TRIO_IMPLEMENTATION-main"

set PYTHONIOENCODING=utf-8
set TRIO_MARKET_DATA_PROVIDER=zerodha
set TRADING_MODE=options_intraday
set TRIO_OPTIONS_SCAN_UNDERLYINGS=NIFTY

set "PY=C:\Python314\python.exe"
set "SESSION=2026-12-08"
REM Compact date used in log names (2026-12-08 -> 20261208).
set "STAMP=%SESSION:-=%"
set "LOGDIR=output"
set "PRELOG=%LOGDIR%\preflight_%STAMP%_live.log"
set "LIVELOG=%LOGDIR%\session_%STAMP%_live.log"
set "STATEFILE=%LOCALAPPDATA%\TRIO\options_intraday\live_%SESSION%.json"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"

echo ===========================================================================
echo  TRIO LIVE SESSION - %SESSION% - Zerodha NFO (REAL ORDERS)
echo  started %DATE% %TIME%
echo ===========================================================================
echo.

if not exist "%PY%" (
  echo ERROR: python not found at %PY%
  goto :abort
)

REM A token issued yesterday expires at midnight IST. Preflight proves the
REM current one works (kite profile + segments + cash); if it fails, this file
REM stops before any order is sent.
echo If the token is stale, Ctrl+C now and run:
echo   "%PY%" scripts\kite_token_refresh.py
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
echo       Max ONE ORB entry today. Press Ctrl+C to stop; the runner will
echo       try to flatten on exit.
echo.
"%PY%" -u scripts\weekday_live.py --weekday-live %SESSION% --underlyings NIFTY --interval 10 --confirm WEEKDAY-LIVE >> "%LIVELOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo.
echo Session ended (exit code %RC%).
echo Log : %LIVELOG%
echo State: %STATEFILE%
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

:abort
pause
endlocal & exit /b 2
