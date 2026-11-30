"""Strategy defaults and deployment overrides."""
import os
import tomllib
from decimal import Decimal as D
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STRATEGY = """
# Percent values are percentage points. Order limits refer to one Alpaca paper account.
take_profit_pct = 5.0
stop_loss_pct = 10.0
require_retest = true
# Enable after the Signalbot gauntlet endpoint and data are available.
require_gauntlet = false
allow_reentry = true
max_entries_per_session = 4
reentry_cooldown_minutes = 5
# Wolfdesk snapshot fields: twentyDayLow, fiftyTwoWeekLow, sma20, sma50
support_field = "twentyDayLow"
bar_minutes = 5
touch_tolerance_pct = 0.25
approach_distance_pct = 0.35
signal_valid_seconds = 180
entry_timeout_seconds = 120
min_contract_score = 65
min_volume = 10
min_dte = 7
max_dte = 45
max_entry_spread_pct = 5.0
quote_max_age_seconds = 120
flatten_before_close_minutes = 30
allow_watchlist = true
take_profit_enabled = true
stop_loss_enabled = true
# "ask" favors entry execution, "bid" posts a resting limit.
entry_limit_at = "bid"
"""


def settings():
    cfg = tomllib.loads(DEFAULT_STRATEGY, parse_float=D)
    paths = [PROJECT_ROOT / "strategy.toml"]
    if override := os.getenv("BROKER_STRATEGY_FILE"):
        paths.append(Path(override))
    for index, path in enumerate(paths):
        if index == 0 and not path.exists():
            continue
        with path.open("rb") as f:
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
    for key in ("allow_reentry", "require_retest", "require_gauntlet", "allow_watchlist", "take_profit_enabled", "stop_loss_enabled"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"Invalid {key}")
    return cfg
