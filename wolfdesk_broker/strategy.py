"""Confirm directional theses or support retests and select aligned contracts."""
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


def qualified_gauntlet(api, root, bias, exit_at, *, scope="all"):
    direction = "bullish" if bias == "call" else "bearish"
    params = {"direction": direction, "setup": "trend", "exitAt": exit_at.isoformat()}
    expected_steps = GAUNTLET_STEPS
    verdict = "pass"
    if scope == "thesis":
        params["step"] = "thesis"
        expected_steps = {"thesis"}
        verdict = "step_only"
    envelope = api.research(f"analyze/gauntlet/{root}?{urlencode(params)}")
    report = envelope.get("gauntlet") if isinstance(envelope, dict) else None
    if (not isinstance(report, dict) or type(report.get("version")) is not int or report["version"] != 1
            or report.get("symbol") != root or report.get("direction") != direction
            or report.get("setup") != "trend" or report.get("scope") != scope or report.get("verdict") != verdict):
        return None
    gates = report.get("gates")
    if (not isinstance(gates, list) or len(gates) != len(expected_steps)
            or not all(isinstance(g, dict) and g.get("status") == "pass" and isinstance(g.get("step"), str) for g in gates)
            or {g["step"] for g in gates} != expected_steps):
        return None
    try:
        report_exit = datetime.fromisoformat(report["exitAt"])
        observed = datetime.fromisoformat(report["asOf"])
    except (KeyError, TypeError, ValueError):
        return None
    if report_exit != exit_at or observed.utcoffset() is None or observed >= exit_at:
        return None
    return report


def report_is_fresh(report, now):
    age = (now - stamp(report["asOf"])).total_seconds()
    return -2 <= age <= GAUNTLET_MAX_AGE_SECONDS


def thesis_confirmation(api, root, bias, exit_at, conviction, require_gauntlet):
    if require_gauntlet:
        report = qualified_gauntlet(api, root, bias, exit_at)
    else:
        try:
            report = qualified_gauntlet(api, root, bias, exit_at, scope="thesis")
        except (OSError, ValueError):
            # A fresh retest can still authorize an entry when the optional report is unavailable.
            return None
    if report is None or not report_is_fresh(report, stamp(api.paper("clock")["timestamp"])):
        return None
    thesis_gate = next(gate for gate in report["gates"] if gate["step"] == "thesis")
    evidence = {"retest": None, "thesis": {"asOf": report["asOf"], "conviction_score": conviction, "gate": thesis_gate}}
    if require_gauntlet:
        evidence["gauntlet"] = report
    return evidence


def entry_confirmation(api, row, snapshot, now, cfg, after, exit_at, used_theses):
    root, bias = row["symbol"], row["optionsDirectionalBias"]
    evidence = {"retest": None}
    if cfg["require_retest"]:
        if snapshot.get("optionsDirectionalBias") != bias:
            return None
        if cfg.get("allow_thesis_entry", False) and (root, bias) not in used_theses:
            scores = (row.get("directionalConvictionScore"), snapshot.get("directionalConvictionScore"))
            if all(type(score) in (int, float) and cfg["min_thesis_conviction"] <= score <= 100 for score in scores):
                thesis = thesis_confirmation(api, root, bias, exit_at, min(scores), cfg["require_gauntlet"])
                # A failed mandatory full review rules out a retest entry as well.
                if thesis is not None or cfg["require_gauntlet"]:
                    return thesis
        raw = snapshot.get(cfg["support_field"])
        if not raw:
            return None
        timeframe = f"{cfg['bar_minutes']}Min"
        data = api.research(f"data/bars/{root}/{timeframe}?start={now.date()}&limit=500")
        if data["symbol"] != root or data["timeframe"] != timeframe:
            return None
        evidence["retest"] = retest(data["bars"], D(str(raw)), bias, now, cfg, after)
        if evidence["retest"] is None:
            return None
    if cfg["require_gauntlet"]:
        report = qualified_gauntlet(api, root, bias, exit_at)
        if report is None:
            return None
        evidence["gauntlet"] = report
    return evidence


def eligible_contracts(contracts, root, bias, target, excluded, cfg):
    code = "C" if bias == "call" else "P"
    for c in contracts:
        symbol = c["symbol"]
        expiry = date.fromisoformat(c["expirationDate"])
        prefix = root + expiry.strftime("%y%m%d") + code
        if (symbol in excluded or not re.fullmatch(prefix + r"[0-9]{8}", symbol)
                or c["optionType"] != bias or c["thesisFit"] != "aligned"
                or c["structure"] not in ("long_" + bias, "watchlist")
                or (c["structure"] == "watchlist" and not cfg["allow_watchlist"])
                or not cfg["min_dte"] <= (expiry-target).days <= cfg["max_dte"]
                or c["dailyVolume"] < cfg["min_volume"] or c["score"] < cfg["min_contract_score"]):
            continue
        yield c


def candidates(api, target, previous, excluded, now, cfg, after, exit_at, used_theses=()):
    sort = "directionalConvictionScore" if cfg["require_retest"] and cfg.get("allow_thesis_entry", False) else "premiumBuyingScore"
    screen = api.research(f"data/screener?tier=tier1&sort={sort}&direction=desc&limit=25")
    for row in screen["rows"]:
        root, bias = row["symbol"], row["optionsDirectionalBias"]
        if bias not in ("call", "put") or not re.fullmatch("[A-Z]{1,6}", root):
            continue
        asof = stamp(row["asOf"]).date()
        if asof not in (previous.date(), target):
            continue
        packet = api.research(f"data/symbol/{root}?seriesLimit=20")["packet"]
        snapshot = packet["snapshot"]
        if packet["symbol"] != root or snapshot.get("symbol", root) != root or stamp(snapshot["asOf"]).date() != asof:
            continue
        contracts = list(eligible_contracts(packet["optionContracts"]["suggested"], root, bias, target, excluded, cfg))
        if not contracts:
            continue
        evidence = entry_confirmation(api, row, snapshot, now, cfg, after, exit_at, used_theses)
        if evidence is None:
            continue
        for c in contracts:
            reason = {"root": root, **evidence, "research_date": str(asof), "bias": bias,
                      "row_score": row["premiumBuyingScore"], "contract_score": c["score"],
                      "structure": c["structure"], "rationale": c["rationale"]}
            yield c["symbol"], reason
