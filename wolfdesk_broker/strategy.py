"""Identify support retests and select aligned Wolfdesk contracts."""
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from urllib.parse import urlencode

from .market import stamp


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


GAUNTLET_STEPS = {"thesis", "positioning", "surface", "events"}
GAUNTLET_MAX_AGE_SECONDS = 180


def qualified_gauntlet(api, root, bias, exit_at):
    direction = "bullish" if bias == "call" else "bearish"
    query = urlencode({"direction": direction, "setup": "trend", "exitAt": exit_at.isoformat()})
    envelope = api.research(f"analyze/gauntlet/{root}?{query}")
    report = envelope.get("gauntlet") if isinstance(envelope, dict) else None
    if (not isinstance(report, dict) or type(report.get("version")) is not int or report["version"] != 1
            or report.get("symbol") != root or report.get("direction") != direction
            or report.get("setup") != "trend" or report.get("scope") != "all" or report.get("verdict") != "pass"):
        return None
    gates = report.get("gates")
    if (not isinstance(gates, list) or len(gates) != len(GAUNTLET_STEPS)
            or not all(isinstance(g, dict) and g.get("status") == "pass" and isinstance(g.get("step"), str) for g in gates)
            or {g["step"] for g in gates} != GAUNTLET_STEPS):
        return None
    try:
        report_exit = datetime.fromisoformat(report["exitAt"])
        observed = datetime.fromisoformat(report["asOf"])
    except (KeyError, TypeError, ValueError):
        return None
    if report_exit != exit_at or observed.utcoffset() is None or observed >= exit_at:
        return None
    return report


def candidates(api, target, previous, excluded, now, cfg, after, exit_at):
    screen = api.research("data/screener?tier=tier1&sort=premiumBuyingScore&direction=desc&limit=25")
    for row in screen["rows"]:
        root, bias = row["symbol"], row["optionsDirectionalBias"]
        if bias not in ("call", "put") or not re.fullmatch("[A-Z]{1,6}", root):
            continue
        asof = stamp(row["asOf"]).date()
        if asof not in (previous.date(), target):
            continue
        packet = api.research(f"data/symbol/{root}?seriesLimit=20")["packet"]
        snapshot = packet["snapshot"]
        if packet["symbol"] != root or stamp(snapshot["asOf"]).date() != asof:
            continue
        signal = None
        if cfg["require_retest"]:
            raw = snapshot.get(cfg["support_field"])
            if not raw or snapshot["optionsDirectionalBias"] != bias:
                continue
            timeframe = f"{cfg['bar_minutes']}Min"
            data = api.research(f"data/bars/{root}/{timeframe}?start={target}&limit=500")
            if data["symbol"] != root or data["timeframe"] != timeframe:
                continue
            signal = retest(data["bars"], D(str(raw)), bias, now, cfg, after)
            if signal is None:
                continue
        gauntlet = None
        for c in packet["optionContracts"]["suggested"]:
            symbol = c["symbol"]
            expiry = date.fromisoformat(c["expirationDate"])
            code = "C" if bias == "call" else "P"
            prefix = root + expiry.strftime("%y%m%d") + code
            if (symbol in excluded or not re.fullmatch(prefix + r"[0-9]{8}", symbol)
                    or c["optionType"] != bias or c["thesisFit"] != "aligned"
                    or c["structure"] not in ("long_" + bias, "watchlist")
                    or (c["structure"] == "watchlist" and not cfg["allow_watchlist"])
                    or not cfg["min_dte"] <= (expiry-target).days <= cfg["max_dte"]
                    or c["dailyVolume"] < cfg["min_volume"] or c["score"] < cfg["min_contract_score"]):
                continue
            if cfg["require_gauntlet"] and gauntlet is None:
                gauntlet = qualified_gauntlet(api, root, bias, exit_at)
                if gauntlet is None:
                    break
            reason = {"root": root, "retest": signal, "research_date": str(asof), "bias": bias,
                      "row_score": row["premiumBuyingScore"], "contract_score": c["score"],
                      "structure": c["structure"], "rationale": c["rationale"]}
            if gauntlet is not None:
                reason["gauntlet"] = gauntlet
            yield symbol, reason
