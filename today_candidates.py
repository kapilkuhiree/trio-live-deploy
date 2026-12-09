from datetime import datetime
import pytz
from src.options_intraday_runtime import OptionsIntradayRuntime
from src.options_intraday_plan import _cfg

IST = pytz.timezone('Asia/Kolkata')
now = datetime(2026, 11, 25, 9, 35, tzinfo=IST)

cfg = _cfg(["NIFTY"])
print("Config strategies:", cfg["options_intraday"]["strategies"])
print("Today's date:", now)

# Initialize runtime
runtime = OptionsIntradayRuntime(
    cfg=cfg,
    cache_dir="",
)

# Run a scan
print("\nRunning scan...")
result = runtime.scan_and_execute(now=now)
print("\nScan result:")
print(f"  requested: {result.get('requested', 'N/A')}")
print(f"  data_ok: {result.get('data_ok', 'N/A')}")
print(f"  no_signal: {result.get('no_signal', 'N/A')}")
print(f"  contract_rejection: {result.get('contract_rejection', 'N/A')}")
print(f"  fetch_errors: {result.get('fetch_errors', 'N/A')}")
print(f"  selected: {result.get('selected', 'N/A')}")
print(f"  shadow_signals: {result.get('shadow_signals', 'N/A')}")

# Check placed trades
print(f"\nPlaced trades: {len(runtime.placed_trades)}")
for trade in runtime.placed_trades[-3:]:  # Show last 3
    print(f"  - {trade}")
PYEOF