"""Unit tests for the shadow-only SMT-trap sleeve.

These guard the two things that would quietly break the shadow evidence:

* the live path must plan on a *partial* session (at 11:45 there are only ~31
  bars, so the 60-bar backfill floor must not apply); and
* a plan may only fire on the CHoCH bar that produced it, never on later bars.

They also pin the inert registration so a future refactor cannot silently make
the sleeve tradable or drop its canonical key.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import strategies.smt_trap_strategy as smt
from strategies.smt_trap_strategy import (
    MIN_SESSION_BARS,
    RESEARCH_SCAN_START_BAR,
    SmtTrapStrategy,
)

IST = smt.IST


def _candles(count: int, *, day: datetime, start_minute: int = 0):
    """Flat candles from 09:15, one every five minutes."""
    base = day.replace(hour=9, minute=15) + timedelta(minutes=start_minute)
    out = []
    price = 23_000.0
    for i in range(count):
        stamp = base + timedelta(minutes=5 * i)
        out.append({
            "timestamp": stamp.isoformat(),
            "open": price,
            "high": price + 10.0,
            "low": price - 10.0,
            "close": price,
        })
    return out


def _plan(choch_index: int) -> dict:
    return {
        "variant": "bullish",
        "option_type": "CE",
        "entry_price": 23_010.0,
        "choch_close": 23_005.0,
        "trigger_price": 22_990.0,
        "trigger_time": "2026-01-05T11:45:00+05:30",
        "stop_loss": 22_980.0,
        "target": 23_080.0,
        "sweep_count": 2,
        "swept_zones": [],
        "extreme_zone": {"index": 20, "lo": 22_990.0, "hi": 23_000.0,
                         "direction": -1, "bos_index": 24},
        "atr": 12.0,
        "risk_points": 30.0,
        "risk_reward": 2.33,
        "entry_rule": "close",
        "choch_index": choch_index,
        "reasoning": "synthetic test plan",
    }


def _spy(strategy: SmtTrapStrategy, returns):
    """Replace ``_plan_session`` with a recorder returning ``returns``."""
    calls = []

    def fake(session, atr_ref, *, entry_mode, funnel=None, min_bars=smt.MIN_SESSION_BARS):
        calls.append({"bars": len(session["close"]), "entry_mode": entry_mode,
                      "min_bars": min_bars})
        return returns(calls)

    strategy._plan_session = fake  # type: ignore[assignment]
    return calls


def test_live_path_plans_on_a_partial_session():
    strategy = SmtTrapStrategy()
    candles = _candles(31, day=datetime(2026, 1, 5, tzinfo=IST))
    calls = _spy(strategy, lambda calls: _plan(choch_index=len(candles) - 1))

    signal = strategy.evaluate_signal(candles, len(candles) - 1, {}, "NIFTY")

    assert calls and calls[0]["min_bars"] == 0
    assert calls[0]["bars"] == 31
    assert calls[0]["entry_mode"] == "close"
    assert signal.allowed is True
    assert signal.choch_index == 30
    assert signal.entry_price == pytest.approx(23_010.0)
    assert signal.stop_loss == pytest.approx(22_980.0)
    assert signal.target == pytest.approx(23_080.0)


def test_signal_only_fires_on_the_plan_bar():
    strategy = SmtTrapStrategy()
    candles = _candles(31, day=datetime(2026, 1, 5, tzinfo=IST))
    _spy(strategy, lambda calls: _plan(choch_index=len(candles) - 2))

    signal = strategy.evaluate_signal(candles, len(candles) - 1, {}, "NIFTY")

    assert signal.allowed is False
    assert signal.choch_index == -1


def test_scan_signals_keeps_the_backfill_data_floor():
    strategy = SmtTrapStrategy()
    candles = _candles(MIN_SESSION_BARS, day=datetime(2026, 1, 5, tzinfo=IST))
    calls = _spy(strategy, lambda calls: None)

    signals, funnel = strategy.scan_signals(candles, "NIFTY", entry_mode="next_open")

    assert signals == {}
    assert funnel["sessions"] == 1
    assert calls and {call["min_bars"] for call in calls} == {MIN_SESSION_BARS}


def test_research_gate_is_bar_30_not_0945():
    assert RESEARCH_SCAN_START_BAR == 30
    assert smt.HONEST_SCAN_START_BAR == 6
    assert SmtTrapStrategy().scan_start_bar == RESEARCH_SCAN_START_BAR


def test_inert_registration():
    from src.options_intraday_plan import ALLOWED_STRATEGIES
    from src.options_live_scan import _CANONICAL_STRATEGY_NAMES

    assert "smt_trap" in ALLOWED_STRATEGIES
    assert _CANONICAL_STRATEGY_NAMES["smttrap"] == "smt_trap"
