"""Rank daily newsletter ideas and intraday SMA or Bollinger bounces for paper entries."""
import math
import re
from datetime import date, timedelta
from statistics import fmean, pstdev
from urllib.error import HTTPError

from .market import quotes, stamp


BAR = timedelta(minutes=5)
HISTORY = timedelta(minutes=150)
ROOT = re.compile(r"[A-Z]{1,6}")
CORE_ETFS = ("SPY", "QQQ", "IWM", "DIA")


def newsletter_ideas(picks):
    ranked = [p for p in picks if isinstance(p, dict) and type(p.get("rank")) is int and 1 <= p["rank"] <= 10]
    for pick in sorted(ranked, key=lambda p: p["rank"]):
        root, bias = pick.get("symbol"), pick.get("optionType")
        if not isinstance(root, str) or not ROOT.fullmatch(root) or bias not in ("call", "put"):
            continue
        if pick.get("structure") != "LONG_" + bias.upper():
            continue
        contracts = [c["contractSymbol"] for c in (pick.get("contractsToConsider") or [])
                     if isinstance(c, dict) and c.get("optionType") == bias and isinstance(c.get("contractSymbol"), str)]
        yield {"root": root, "bias": bias, "source": "newsletter", "rank": pick["rank"],
               "rationale": str(pick.get("rationale") or "")[:1000]}, contracts


def stock_setup(raw, now, previous):
    """Use live prices for strike selection and only completed candles for signals."""
    opening = now.replace(hour=9, minute=30, second=0, microsecond=0)
    candles = {}
    for b in raw:
        try:
            t = stamp(b["t"])
            o, h, l, c = (float(b[k]) for k in ("o", "h", "l", "c"))
        except (KeyError, ValueError, TypeError):
            continue
        if not all(math.isfinite(v) for v in (o, h, l, c)) or not 0 < l <= min(o, c) <= max(o, c) <= h:
            continue
        if (previous - HISTORY <= t and t + BAR <= previous) or opening <= t <= now:
            candles[t] = (o, h, l, c)
    if not candles:
        return None, None
    last_time = max(candles)
    spot = candles[last_time][3] if last_time >= opening and now - last_time <= 2 * BAR else None
    complete = sorted(t for t in candles if t + BAR <= now)
    if len(complete) < 21:
        return spot, None
    prior, touch = complete[-2:]
    end = touch + BAR
    if prior < opening or touch - prior != BAR or now - end >= BAR:
        return spot, None
    closes = [candles[t][3] for t in complete[-21:-1]]
    middle, width = fmean(closes), 2 * pstdev(closes)
    if width == 0:
        return spot, None
    o, h, l, c = candles[touch]
    _, prev_high, prev_low, prev_close = candles[prior]
    lower, upper = middle - width, middle + width
    if c > max(prev_close, o):
        bias = "call"
        band = min(l, prev_low) <= lower < c
        sma = prev_close >= middle and l <= middle <= h and c > middle
    elif c < min(prev_close, o):
        bias = "put"
        band = max(h, prev_high) >= upper > c
        sma = prev_close <= middle and l <= middle <= h and c < middle
    else:
        return spot, None
    if not (band or sma):
        return spot, None
    return spot, {"source": "bollinger_bounce" if band else "sma_bounce", "bias": bias,
                  "bar_end": end.isoformat(), "move_pct": round(100 * (c / prev_close - 1), 4),
                  "close": c, "sma20": round(middle, 4), "lower_band": round(lower, 4), "upper_band": round(upper, 4)}


def contract_terms(symbol, root, bias, day, cfg):
    code = "C" if bias == "call" else "P"
    match = re.fullmatch(root + r"(\d{2})(\d{2})(\d{2})" + code + r"(\d{8})", symbol)
    if not match:
        return None
    year, month, expiry_day, strike = map(int, match.groups())
    try:
        dte = (date(2000 + year, month, expiry_day) - day).days
    except ValueError:
        return None
    if cfg["min_dte"] <= dte <= cfg["max_dte"] and strike > 0:
        return dte, strike / 1000
    return None


def chain_contracts(chain, idea, spot, now, cfg, budget, excluded):
    ranked = []
    for symbol, snapshot in chain.items():
        if symbol in excluded or not isinstance(snapshot, dict):
            continue
        terms = contract_terms(symbol, idea["root"], idea["bias"], now.date(), cfg)
        q = quotes(snapshot.get("latestQuote"), now, cfg["quote_max_age_seconds"], cfg["max_entry_spread_pct"])
        volume = (snapshot.get("dailyBar") or {}).get("v") or 0
        if not terms or not q or type(volume) not in (int, float) or not volume >= cfg["min_volume"]:
            continue
        bid, ask = q
        if (ask if cfg["entry_limit_at"] == "ask" else bid) * 100 > budget:
            continue
        dte, strike = terms
        spread = 200 * (ask - bid) / (ask + bid)
        # Favor tight markets, then near-the-money strikes expiring around one week out.
        ranked.append((spread > 2, abs(dte - 7), abs(strike - spot), spread, -volume, symbol))
    return [row[-1] for row in sorted(ranked)]


def scalp_candidates(api, now, previous, cfg, excluded, budget, prior_reasons, diagnostics, *, last_fill_source=None):
    day = now.date()
    picks, diagnostics["newsletter"] = api.daily_newsletter(day)
    newsletter = list(newsletter_ideas(picks))
    diagnostics["newsletter_ideas"] = len(newsletter)
    try:
        universe = api.liquid_symbols(day)
    except (OSError, ValueError, KeyError):
        universe = CORE_ETFS
        diagnostics["bounce_universe"] = "core ETFs"
    roots = list(dict.fromkeys([idea["root"] for idea, _ in newsletter] +
                               [s for s in universe if isinstance(s, str) and ROOT.fullmatch(s)]))
    opening = now.replace(hour=9, minute=30, second=0, microsecond=0)
    start = now - HISTORY if now - opening >= HISTORY else previous - HISTORY
    try:
        bars = api.stock_bars(roots, start, now) if roots else {}
    except (OSError, ValueError):
        bars = {}
        diagnostics["stock_bars"] = "unavailable"
    spots, bounces = {}, []
    for root in roots:
        spot, setup = stock_setup(bars.get(root, []), now, previous)
        if spot:
            spots[root] = spot
        if setup:
            bounces.append(({**setup, "root": root}, []))
    bounces.sort(key=lambda item: -abs(item[0]["move_pct"]))
    diagnostics["bounce_ideas"] = len(bounces)
    used = {r.get("signal_id") for r in prior_reasons}
    checked = set(excluded)
    window = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    # Give the other source first look after a fill. A single active source can keep trading.
    ranked = bounces + newsletter if last_fill_source == "newsletter" else newsletter + bounces
    for idea, recommended in ranked:
        root, bias = idea["root"], idea["bias"]
        bar_end = idea.get("bar_end") or window.isoformat()
        signal_id = f"{root}-{bias}-{bar_end}"
        if signal_id in used:
            continue
        evidence = {**idea, "signal_id": signal_id, "research_date": day.isoformat(),
                    "valid_until": (stamp(bar_end) + BAR).isoformat()}
        for symbol in recommended:
            if symbol not in checked and contract_terms(symbol, root, bias, day, cfg):
                checked.add(symbol)
                yield symbol, {**evidence, "contract_source": "newsletter"}
        if root not in spots and idea["source"] == "newsletter":
            try:
                raw = api.stock_quote(root)
                stock = quotes(raw, stamp(api.paper("clock")["timestamp"]), 300, 5)
            except (OSError, ValueError):
                stock = None
            if stock:
                spots[root] = float((stock[0] + stock[1]) / 2)
        if root not in spots:
            continue
        try:
            chain = api.option_chain(root, bias, spots[root], day, cfg)
        except HTTPError as exc:
            if exc.code not in (400, 404):
                raise
            continue
        # A chain response can include quote updates newer than the initial scan clock.
        reference = stamp(api.paper("clock")["timestamp"])
        for symbol in chain_contracts(chain, idea, spots[root], reference, cfg, budget, checked):
            checked.add(symbol)
            yield symbol, {**evidence, "contract_source": "option_chain"}
