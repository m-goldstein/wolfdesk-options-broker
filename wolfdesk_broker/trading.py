"""Manage existing exposure, exits and new entries for one market cycle."""
import json
import os
from datetime import timedelta
from decimal import Decimal as D

from .config import settings
from .journal import init_db
from .market import quotes, session_context, stamp
from .orders import TERMINAL, submit, sync
from .strategy import GAUNTLET_MAX_AGE_SECONDS, candidates


def cycle(db, api, cfg=None):
    cfg = cfg or settings()
    account = api.paper("account")
    init_db(db, account["id"])
    clock = api.paper("clock")
    now, target, close, previous = session_context(api, clock)
    is_open = clock["is_open"]
    exit_at = close - timedelta(minutes=cfg["flatten_before_close_minutes"])
    cutoff = now >= exit_at
    for row in db.execute("SELECT * FROM orders WHERE status NOT IN ('filled','canceled','expired','rejected') ORDER BY rowid").fetchall():
        order = sync(db, api, row)
        if order and order["status"] in TERMINAL:
            continue
        if order is None:
            if row["status"] != "prepared":
                raise ValueError("Previously acknowledged order missing at broker")
            # The POST may have timed out before the broker received it.
            # Keep the ID reserved and reconcile again. Never replay stale terms.
            return {"submission_unconfirmed": row["cid"]}
        cancel = False
        if row["side"] == "buy":
            created = order.get("submitted_at") or row["submitted_at"]
            reason = json.loads(row["reason"])
            legacy = not isinstance(reason, dict) or "retest" not in reason or (cfg["require_retest"] and not reason["retest"])
            cancel = (legacy or cutoff or not is_open or not created
                      or (now-stamp(created)).total_seconds() >= cfg["entry_timeout_seconds"])
        if is_open and row["side"] == "sell" and row["price"] != "market" and order["status"] in ("new", "accepted"):
            current = quotes(api.quote(row["symbol"]), now, cfg["quote_max_age_seconds"], 200)
            cancel = bool(cutoff or (current and current[0] < D(row["price"])))
        if cancel and order["status"] != "pending_cancel":
            api.paper("orders/" + order["id"], method="DELETE")
        return {"pending": row["cid"], "status": order["status"]}
    positions = {p["symbol"]:p for p in api.paper("positions")}
    outstanding = api.paper("orders?status=open&limit=500")
    if len(outstanding) >= 500:
        raise ValueError("Open order list incomplete")
    busy = {leg["symbol"] for o in outstanding for leg in [o, *(o.get("legs") or [])] if leg.get("symbol")}
    holdings = db.execute("""SELECT symbol, SUM(CASE WHEN side='buy' THEN CAST(filled AS INTEGER)
                       ELSE -CAST(filled AS INTEGER) END) AS qty FROM orders GROUP BY symbol HAVING qty != 0""").fetchall()
    if holdings:
        symbol = holdings[0]["symbol"]
        pos = positions.get(symbol)
        if not pos or D(pos["qty"]) != 1 or holdings[0]["qty"] != 1 or symbol in busy:
            return {"review_position": symbol}
        if not is_open:
            return {"holding": symbol, "next_open": clock["next_open"]}
        entry = db.execute("SELECT * FROM orders WHERE symbol=? AND side='buy' AND status='filled' ORDER BY rowid DESC LIMIT 1", (symbol,)).fetchone()
        cost = D(entry["fill_price"])
        q = quotes(api.quote(symbol), now, cfg["quote_max_age_seconds"], 200)
        exit_reason = None
        price = "market"
        if cutoff or str(target) > entry["session"]:
            exit_reason = "session_close"
        elif not q:
            return {"awaiting_quote": symbol}
        elif cfg["stop_loss_enabled"] and q[0] <= cost * (1 - D(cfg["stop_loss_pct"]) / 100):
            exit_reason = "stop_loss"
        elif cfg["take_profit_enabled"] and q[0] >= cost * (1 + D(cfg["take_profit_pct"]) / 100):
            exit_reason, price = "take_profit", q[0]
        if exit_reason:
            attempt = db.execute("SELECT count(*) FROM orders WHERE session=? AND side='sell'", (str(target),)).fetchone()[0]
            return submit(db, api, target, symbol, "sell", price, exit_reason, f"wdopt-{target}-exit-{attempt}")
        return {"holding": symbol}
    if not is_open:
        return {"market_closed": clock["next_open"]}
    entries = db.execute("SELECT * FROM orders WHERE session=? AND side='buy' ORDER BY rowid", (str(target),)).fetchall()
    attempts = len(entries)
    # An unfilled legacy bid predates retests and does not consume the new strategy budget.
    used = sum("retest" in json.loads(r["reason"]) or D(r["filled"]) > 0 for r in entries)
    if cutoff or used >= cfg["max_entries_per_session"]:
        return {"entry_complete": str(target)}
    last_exit = db.execute("SELECT fill_time FROM orders WHERE session=? AND side='sell' AND status='filled' ORDER BY rowid DESC LIMIT 1", (str(target),)).fetchone()
    after = None
    if last_exit:
        if not cfg["allow_reentry"] or not last_exit[0]:
            return {"entry_complete": str(target)}
        after = stamp(last_exit[0]) + timedelta(minutes=cfg["reentry_cooldown_minutes"])
        if now < after:
            return {"cooldown_until": after.isoformat()}
    if account["status"] != "ACTIVE" or account["trading_blocked"] or account["account_blocked"] or int(account["options_trading_level"]) < 2:
        raise ValueError("Paper account unavailable for long options")
    budget = min(D(os.getenv("MAX_PREMIUM_USD", "750")), D(account["options_buying_power"]))
    for symbol, reason in candidates(api, target, previous, set(positions) | busy, now, cfg, after, exit_at):
        latest_clock = api.paper("clock")
        latest = stamp(latest_clock["timestamp"])
        if latest_clock["is_open"] != is_open or latest >= exit_at:
            return {"session_changed": str(target)}
        if cfg["require_gauntlet"]:
            age = (latest - stamp(reason["gauntlet"]["asOf"])).total_seconds()
            if not -2 <= age <= GAUNTLET_MAX_AGE_SECONDS:
                continue
        signal = reason["retest"]
        if signal:
            if (latest-stamp(signal["bar_end"])).total_seconds() > cfg["signal_valid_seconds"]:
                continue
            if any(json.loads(r["reason"]).get("root") == reason["root"] and
                   (json.loads(r["reason"]).get("retest") or {}).get("bar_end") == signal["bar_end"] for r in entries):
                continue
        q = quotes(api.quote(symbol), latest, cfg["quote_max_age_seconds"], cfg["max_entry_spread_pct"])
        if not q:
            continue
        price = q[0] if cfg["entry_limit_at"] == "bid" else q[1]
        if price * 100 > budget:
            continue
        contract = api.paper("options/contracts/" + symbol)
        if not (contract["symbol"] == symbol and contract["tradable"] and contract["status"] == "active"
                and D(contract["size"]) == 100 and D(contract["multiplier"]) == 100):
            continue
        reason.update(feed="indicative", bid=str(q[0]), ask=str(q[1]), session_open=is_open)
        return submit(db, api, target, symbol, "buy", price, reason, f"wdopt-{target}-entry-{attempts}")
    return {"no_eligible_contract": str(target)}
