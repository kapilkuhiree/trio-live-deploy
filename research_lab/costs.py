"""Indian F&O cost model, in premium rupees.

Everything is derived from premium turnover, not notional, because that is how
option charges actually work.  Defaults are the published Zerodha/NSE/BSE
rates for 2026; every one is a parameter so a rate change is a config edit,
not a code change.

A round trip is SELL + BUY (or BUY + SELL): brokerage is charged per order, STT
only on the sell side, stamp duty only on the buy side.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict


@dataclass(frozen=True)
class CostModel:
    brokerage_per_order: float = 20.0     # Zerodha flat, per executed order
    stt_sell: float = 0.001               # 0.1% of sell premium turnover
    exch_pct: float = 0.0003503           # NSE options: 0.03503% of premium
    sebi_pct: float = 0.000001            # Rs 10 per crore
    gst: float = 0.18                     # on brokerage + exchange + SEBI
    stamp_buy: float = 0.00003            # 0.003% of buy premium turnover
    slippage_ticks: float = 1.0           # per leg, in ticks
    tick_size: float = 0.05

    def entry_exit(self, entry_premium: float, exit_premium: float,
                   lot_size: int, lots: int = 1,
                   direction: str = "long") -> Dict[str, float]:
        """Full charge breakdown for one round trip of `lots` lot(s)."""
        qty = max(1, int(lot_size)) * max(1, int(lots))
        buy_prem, sell_prem = ((entry_premium, exit_premium)
                               if direction == "long"
                               else (exit_premium, entry_premium))
        buy_turn = buy_prem * qty
        sell_turn = sell_prem * qty

        brokerage = self.brokerage_per_order * 2
        stt = sell_turn * self.stt_sell
        exchange = (buy_turn + sell_turn) * self.exch_pct
        sebi = (buy_turn + sell_turn) * self.sebi_pct
        gst = (brokerage + exchange + sebi) * self.gst
        stamp = buy_turn * self.stamp_buy
        slip = self.slippage_ticks * self.tick_size * qty * 2
        total = brokerage + stt + exchange + sebi + gst + stamp + slip
        gross = (sell_prem - buy_prem) * qty
        return {
            "gross": round(gross, 2),
            "brokerage": round(brokerage, 2),
            "stt": round(stt, 2),
            "exchange": round(exchange, 2),
            "sebi": round(sebi, 2),
            "gst": round(gst, 2),
            "stamp": round(stamp, 2),
            "slippage": round(slip, 2),
            "charges": round(total, 2),
            "net": round(gross - total, 2),
        }

    def breakeven_points(self, premium: float, lot_size: int,
                         lots: int = 1) -> float:
        """Premium move needed just to pay the charges (same entry/exit)."""
        qty = max(1, int(lot_size)) * max(1, int(lots))
        charge = self.entry_exit(premium, premium, lot_size, lots)["charges"]
        return round(charge / qty, 3)


DEFAULT = CostModel()
