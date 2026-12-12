"""Deterministic intent router for the Telegram assistant.

The owner types anything: a casual hello, an India VIX question, a
position-sizing question, a Python traceback.  Instead of always waking the
most expensive model, we classify the message with cheap keyword scoring and
pick a capability tier:

    vision    a multimodal model (chart screenshots)
    deep      the reasoning flagship (risk, greeks, math, code, strategy)
    fast      the small fast model (greetings, acks, quick ops chatter)
    balanced  the normal provider chain, first available wins

There is no network call and no token spend here - a wrong guess is cheap
because ``LLM.chat`` still walks the whole provider chain as a fallback.
Routing is deliberately explainable: every decision comes back with the
keywords that produced it, so ``/router`` can show the owner why a model was
chosen.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

# score -> (tier, intent label).  Weights are tuned so a single strong term
# ("greeks", "traceback") outweighs a pile of weak ones ("premium").
_DEEP: Dict[str, Tuple[int, str]] = {
    # --- risk and position management
    "drawdown": (3, "risk"), "expectancy": (3, "risk"), "sharpe": (3, "risk"),
    "sortino": (3, "risk"), "position siz": (3, "risk"), "sizing": (2, "risk"),
    "stop loss": (2, "risk"), "stop-loss": (2, "risk"), "stoploss": (2, "risk"),
    "risk reward": (2, "risk"), "risk-reward": (2, "risk"), "r:r": (2, "risk"),
    "margin": (2, "risk"), "leverage": (2, "risk"), "exposure": (1, "risk"),
    "allocation": (2, "risk"), "portfolio": (2, "risk"),
    "kelly": (3, "risk"), "ruin": (3, "risk"), "hedge": (2, "risk"),
    # --- derivatives maths
    "greeks": (3, "quant"), "implied vol": (3, "quant"), "iv ": (2, "quant"),
    "volatility": (2, "quant"), "delta": (1, "quant"), "gamma": (1, "quant"),
    "theta": (1, "quant"), "vega": (1, "quant"), "rho": (1, "quant"),
    "probability": (2, "quant"), "expected value": (2, "quant"),
    "ev ": (2, "quant"), "black scholes": (4, "quant"),
    "monte carlo": (4, "quant"), "distribution": (2, "quant"),
    "skew": (2, "quant"), "term structure": (2, "quant"),
    "correlation": (2, "quant"), "regression": (3, "quant"),
    # --- strategy and structure selection
    "strategy": (2, "strategy"), "backtest": (3, "strategy"),
    "optimise": (3, "strategy"), "optimize": (3, "strategy"),
    "walk-forward": (3, "strategy"), "walk forward": (3, "strategy"),
    "strangle": (2, "strategy"), "straddle": (2, "strategy"),
    "iron condor": (3, "strategy"), "butterfly": (3, "strategy"),
    "calendar spread": (3, "strategy"), "diagonal": (2, "strategy"),
    "rollover": (2, "strategy"), "expiry day": (2, "strategy"),
    "edge": (2, "strategy"), "thesis": (3, "strategy"),
    "slippage": (2, "strategy"), "liquidity": (1, "strategy"),
    # --- reasoning verbs
    "analyse": (2, "analysis"), "analyze": (2, "analysis"),
    "compare": (2, "analysis"), "evaluate": (2, "analysis"),
    "explain": (2, "analysis"), "why": (2, "analysis"),
    "how does": (2, "analysis"), "how do": (2, "analysis"),
    "should i": (2, "analysis"), "recommend": (2, "analysis"),
    "outlook": (2, "analysis"), "forecast": (2, "analysis"),
    "project": (2, "analysis"), "plan": (2, "analysis"),
    "review": (1, "analysis"), "step by step": (3, "analysis"),
    # --- code and debugging
    "python": (3, "code"), "traceback": (4, "code"), "exception": (2, "code"),
    "syntax error": (4, "code"), "bug": (2, "code"), "regex": (2, "code"),
    "bash": (2, "code"), "sql": (2, "code"), "script": (2, "code"),
    "refactor": (3, "code"), "function": (1, "code"), "class ": (1, "code"),
    "stack trace": (4, "code"), "null pointer": (3, "code"),
}

_FAST: Dict[str, Tuple[int, str]] = {
    "hi": (3, "greeting"), "hello": (3, "greeting"), "hey": (3, "greeting"),
    "yo ": (3, "greeting"), "namaste": (3, "greeting"),
    "good morning": (4, "greeting"), "good night": (4, "greeting"),
    "gm ": (3, "greeting"), "gn ": (3, "greeting"),
    "thanks": (4, "ack"), "thank you": (4, "ack"), "thx": (4, "ack"),
    "ok": (3, "ack"), "okay": (3, "ack"), "cool": (2, "ack"),
    "got it": (4, "ack"), "sure": (2, "ack"), "nice": (2, "ack"),
    "great": (2, "ack"), "perfect": (2, "ack"),
    "ping": (4, "probe"), "test": (3, "probe"),
    "yes": (3, "ack"), "no": (3, "ack"),
    "hmm": (2, "ack"), "lol": (2, "ack"),
}

_VISION: Dict[str, Tuple[int, str]] = {
    "screenshot": (4, "vision"), "see attached": (5, "vision"),
    "attached": (3, "vision"), "this image": (4, "vision"),
    "this chart": (3, "vision"), "photo": (3, "vision"),
    "picture": (3, "vision"), "chart image": (5, "vision"),
    "look at this": (3, "vision"),
}


@dataclass
class Route:
    tier: str                      # vision | deep | fast | balanced
    intent: str                    # risk | quant | strategy | code | greeting ...
    score: int
    reasons: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.tier}/{self.intent}"


def _compile(table: Dict[str, Tuple[int, str]]) -> Dict[str, Tuple[int, str, "re.Pattern[str]"]]:
    """Bind each phrase to a word-boundary pattern.

    Plain ``in`` matching is wrong here: "test" fires on "latest" and "hi"
    fires on "this"/"which".  Lookarounds on alphanumerics keep "r:r" and
    "iv" working while making single words match as words.
    """
    out: Dict[str, Tuple[int, str, "re.Pattern[str]"]] = {}
    for phrase, (weight, intent) in table.items():
        body = re.escape(phrase.strip()).replace(r"\ ", r"\s+")
        out[phrase.strip()] = (weight, intent,
                               re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])"))
    return out


_DEEP_RX = _compile(_DEEP)
_FAST_RX = _compile(_FAST)
_VISION_RX = _compile(_VISION)


def _score(text: str, table: Dict[str, Tuple[int, str, "re.Pattern[str]"]]
           ) -> Tuple[int, Dict[str, int]]:
    low = (text or "").lower()
    total = 0
    per_intent: Dict[str, int] = {}
    for _phrase, (weight, intent, pattern) in table.items():
        if pattern.search(low):
            total += weight
            per_intent[intent] = per_intent.get(intent, 0) + weight
    return total, per_intent


def classify(text: str) -> Route:
    """Pick a model tier for one user message.

    Ties and empty matches fall back to ``balanced`` so an unclassifiable
    message never gets promoted to the expensive model by accident.
    """
    body = (text or "").strip()
    if not body:
        return Route("fast", "empty", 0, ["empty message"])

    deep, deep_parts = _score(body, _DEEP_RX)
    fast, fast_parts = _score(body, _FAST_RX)
    vision, _ = _score(body, _VISION_RX)

    reasons: List[str] = []

    # Structural hints.  Long, multi-question messages are almost always
    # analysis; a two-word greeting never is.
    if len(body) > 600:
        deep += 3
        reasons.append("long message")
    questions = body.count("?")
    if questions >= 3:
        deep += 2
        reasons.append(f"{questions} questions")
    if body.count("\n") >= 6:
        deep += 1
        reasons.append("multi-line")

    top = max(deep_parts.items(), key=lambda kv: kv[1], default=("general", 0))
    reasons += [f"{k}({v})" for k, v in
                sorted(deep_parts.items(), key=lambda kv: -kv[1])[:3]]

    if vision >= 4:
        return Route("vision", "vision", vision, ["image language"])

    if deep == 0 and fast == 0:
        tier = "balanced" if len(body) > 24 else "fast"
        return Route(tier, "general", 0, ["no keywords"])

    if deep > fast:
        return Route("deep", top[0], deep, reasons)
    if fast > deep:
        intent = max(fast_parts.items(), key=lambda kv: kv[1])[0]
        return Route("fast", intent, fast, ["short ack/greeting"])
    return Route("balanced", top[0], deep, ["mixed signals"])
