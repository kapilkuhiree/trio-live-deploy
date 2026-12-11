"""Black-Scholes pricing used to put a price on an index-based signal.

The options archive holds 22 sessions of real premiums.  That is enough to
*verify* a strategy, not enough to *discover* one.  For discovery the lab needs
to price an option on any day the index traded, so it reprices the contract with
Black-Scholes using a per-day implied vol taken from the archive where possible.

This is a model, and the report labels every row that used it.  It captures
delta, gamma and theta properly because the option is repriced bar by bar
instead of being approximated by a fixed delta.
"""
from __future__ import annotations

import math

RISK_FREE = 0.065
DAYS = 365.0


def ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def price(spot: float, strike: float, tau: float, sigma: float,
          kind: str, rate: float = RISK_FREE) -> float:
    """Theoretical premium.  tau in years; sigma annualised (0.14 = 14%)."""
    intrinsic = max(0.0, spot - strike) if kind == "CE" else max(0.0, strike - spot)
    if tau <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        return intrinsic
    vol_t = sigma * math.sqrt(tau)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * tau) / vol_t
    d2 = d1 - vol_t
    disc = math.exp(-rate * tau)
    if kind == "CE":
        return spot * ncdf(d1) - strike * disc * ncdf(d2)
    return strike * disc * ncdf(-d2) - spot * ncdf(-d1)


def delta(spot: float, strike: float, tau: float, sigma: float,
          kind: str, rate: float = RISK_FREE) -> float:
    if tau <= 0 or sigma <= 0:
        if kind == "CE":
            return 1.0 if spot > strike else 0.0
        return -1.0 if spot < strike else 0.0
    vol_t = sigma * math.sqrt(tau)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * tau) / vol_t
    return ncdf(d1) if kind == "CE" else ncdf(d1) - 1.0


def implied_vol(target: float, spot: float, strike: float, tau: float,
                kind: str, lo: float = 0.02, hi: float = 3.0,
                steps: int = 60) -> float:
    """Bisection.  Returns lo when the price is below intrinsic (stale quote)."""
    if tau <= 0 or target <= 0:
        return lo
    if price(spot, strike, tau, lo, kind) > target:
        return lo
    if price(spot, strike, tau, hi, kind) < target:
        return hi
    for _ in range(steps):
        mid = 0.5 * (lo + hi)
        if price(spot, strike, tau, mid, kind) < target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def strike_for_delta(spot: float, tau: float, sigma: float, kind: str,
                     want_delta: float, step: float) -> float:
    """Listed strike whose |delta| is closest to `want_delta`.

    Long calls use positive delta, puts negative, so the caller passes the
    absolute target and the sign comes from `kind`.
    """
    target = abs(want_delta)
    lo = spot * 0.80
    hi = spot * 1.20
    # price delta is monotone in strike: calls fall, puts rise in |delta|
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        got = abs(delta(spot, mid, tau, sigma, kind))
        if kind == "CE":
            if got > target:
                lo = mid
            else:
                hi = mid
        else:
            if got > target:
                hi = mid
            else:
                lo = mid
    raw = 0.5 * (lo + hi)
    return max(step, round(raw / step) * step)
