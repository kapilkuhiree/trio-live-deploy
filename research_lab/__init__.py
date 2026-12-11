"""TRIO research lab.

    python -m research_lab status
    python -m research_lab sync
    python -m research_lab download --symbols NIFTY BANKNIFTY --days 1825
    python -m research_lab sweep --symbol NIFTY --templates all --configs 400
    python -m research_lab verify --symbol NIFTY
    python -m research_lab digest

Nothing here can place an order.  The lab writes a leaderboard and a digest;
promotion to live is a separate, human decision.
"""
from . import blackscholes, data, engine, judge, metrics, options, report  # noqa: F401
from .lab import digest, status, sweep, sync_spot, verify  # noqa: F401

__all__ = ["blackscholes", "data", "engine", "judge", "metrics", "options",
           "report", "status", "sweep", "verify", "digest", "sync_spot"]
