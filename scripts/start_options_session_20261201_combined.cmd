@echo off
REM Four-sleeve paper check; up to 3 lots for single legs, long stays 1 lot
cd /d "C:\Users\Kapil Kuhire\Downloads\TRIO_IMPLEMENTATION-main"
set TRIO_MARKET_DATA_PROVIDER=zerodha
set PAPER_TRADING=true
set TRADING_MODE=options_intraday
set TRIO_OPTIONS_SCAN_UNDERLYINGS=NIFTY
set TRIO_PAPER_COMBINED=1
set TRIO_PAPER_ORB_LONG=0
set TRIO_PAPER_LONG_STRUCTURES_ONLY=0
set TRIO_PAPER_ALL_STRATEGIES=0
set TRIO_PAPER_LONG_STRUCTURES=
"C:\Python314\python.exe" -u scripts/session.py --trading-mode options_intraday --interval 10 >> "session_20261201_combined.log" 2>&1
