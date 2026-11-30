"""Validated strategy settings and completed-bar support retests."""
import os
import tomllib
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

D = Decimal
DEFAULT_FILE = Path(__file__).with_name("strategy.toml")


def settings():
    with DEFAULT_FILE.open("rb") as f:
        cfg = tomllib.load(f, parse_float=D)
    if override := os.getenv("BROKER_STRATEGY_FILE"):
        with open(override, "rb") as f:
            values = tomllib.load(f, parse_float=D)
        if values.keys() - cfg.keys():
            raise ValueError("Unknown strategy setting")
        cfg.update(values)
    ranges = {"take_profit_pct": (0, 1000), "stop_loss_pct": (0, 100),
              "touch_tolerance_pct": (0, 20), "approach_distance_pct": (0, 30),
              "max_entry_spread_pct": (0, 200), "max_entries_per_session": (1, 100),
              "reentry_cooldown_minutes": (0, 390), "signal_valid_seconds": (1, 900),
              "entry_timeout_seconds": (1, 3600), "min_contract_score": (0, 100),
              "min_volume": (0, 1000000), "min_dte": (0, 730), "max_dte": (0, 730),
              "quote_max_age_seconds": (1, 900), "flatten_before_close_minutes": (1, 180)}
    for key, (lo, hi) in ranges.items():
        v = cfg[key]
        fractional = key.endswith("_pct")
        if type(v) not in ((int, D) if fractional else (int,)) or not D(v).is_finite() or not lo <= v <= hi:
            raise ValueError(f"Invalid {key}")
    if not (0 < cfg["stop_loss_pct"] < 100 and cfg["take_profit_pct"] > 0
            and cfg["approach_distance_pct"] > cfg["touch_tolerance_pct"]
            and cfg["min_dte"] <= cfg["max_dte"]):
        raise ValueError("Invalid exit, retest band or DTE settings")
    if type(cfg["bar_minutes"]) is not int or cfg["bar_minutes"] not in (5, 15):
        raise ValueError("bar_minutes must be 5 or 15")
    if cfg["support_field"] not in ("twentyDayLow", "fiftyTwoWeekLow", "sma20", "sma50"):
        raise ValueError("Invalid Wolfdesk support field")
    if cfg["entry_limit_at"] not in ("bid", "ask"):
        raise ValueError("entry_limit_at must be bid or ask")
    for key in ("allow_reentry", "require_retest", "allow_watchlist", "take_profit_enabled", "stop_loss_enabled"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"Invalid {key}")
    return cfg


def retest(bars, level, bias, now, cfg, after=None):
    duration = timedelta(minutes=cfg["bar_minutes"])
    start = datetime.combine(now.date(), time(9, 30), now.tzinfo)
    candles = {}
    for bar in bars:
        t = datetime.fromisoformat(bar["timestamp"].replace("Z", "+00:00"))
        if start <= t and t + duration <= now:
            candles[t] = bar
    if len(candles) < 2 or level <= 0:
        return None
    prev, touch = sorted(candles)[-2:]
    end = touch + duration
    if (touch-prev != duration or (now-end).total_seconds() > cfg["signal_valid_seconds"]
            or (after and prev < after)):
        return None
    prior = D(str(candles[prev]["close"]))
    bar = candles[touch]
    close, low, high = (D(str(bar[k])) for k in ("close", "low", "high"))
    band = level * D(cfg["touch_tolerance_pct"]) / 100
    approach = level * D(cfg["approach_distance_pct"]) / 100
    if bias == "call":
        confirmed = prior > level + approach and abs(low-level) <= band and close > level
    else:
        confirmed = prior < level - approach and abs(high-level) <= band and close < level
    if confirmed:
        return {"bar_end": end.isoformat(), "level": str(level), "field": cfg["support_field"],
                "close": str(close), "approach_close": str(prior)}
    return None
