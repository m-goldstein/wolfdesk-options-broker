"""Wolfdesk directional research to single-contract Alpaca paper limit orders."""
import argparse
import fcntl
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
PAPER = "https://paper-api.alpaca.markets/v2/"
DATA = "https://data.alpaca.markets/v1beta1/options/"
TERMINAL = {"filled", "canceled", "expired", "rejected"}
D = Decimal


def stamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(ET)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class API:
    def __init__(self):
        self.headers = {"APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
                        "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"]}
        self.wolf = os.environ["WOLFDESK_AGENT_ENDPOINT"].rstrip("/")
        if self.wolf == "https://wolfdesk.app/agent":
            self.wolf = "https://www.wolfdesk.app/agent"
        if urlsplit(self.wolf).scheme != "https":
            raise ValueError("Wolfdesk requires HTTPS")
        cookie = os.getenv("WOLFDESK_AGENT_COOKIE_NAME", "wolfdesk_agent_session")
        self.cookie = {"Cookie": cookie + "=" + os.environ["WOLFDESK_AGENT_COOKIE_VALUE"]}

    def call(self, url, headers, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(url, data=data, headers={**headers, "User-Agent": "wolfdesk-options-broker/1.0", "Content-Type": "application/json"}, method=method)
        with build_opener(NoRedirect()).open(req, timeout=45) as res:
            body = res.read()
            return json.loads(body) if body else None

    def research(self, path):
        packet = self.call(self.wolf + "/" + path, self.cookie)
        if packet.get("agent") != "wolfdesk-agent":
            raise ValueError("Unexpected Wolfdesk response")
        return packet

    def paper(self, path, **kwargs):
        return self.call(PAPER + path, self.headers, **kwargs)

    def order(self, cid):
        try:
            return self.paper("orders:by_client_order_id?" + urlencode({"client_order_id": cid}))
        except HTTPError as e:
            if e.code != 404:
                raise
            return None

    def quote(self, symbol):
        packet = self.call(DATA + "quotes/latest?" + urlencode({"symbols": symbol, "feed": "indicative"}), self.headers)
        return packet["quotes"].get(symbol)


def session_context(api, clock):
    now = stamp(clock["timestamp"])
    target = now.date() if clock["is_open"] else stamp(clock["next_open"]).date()
    sessions = api.paper("calendar?" + urlencode({"start": target - timedelta(days=14), "end": target}))
    previous, current = sessions[-2:]
    if current["date"] != target.isoformat():
        raise ValueError("Calendar disagrees with market clock")
    close = datetime.combine(target, time.fromisoformat(current["close"]), ET)
    previous_close = datetime.combine(date.fromisoformat(previous["date"]), time.fromisoformat(previous["close"]), ET)
    return now, target, close, previous_close


def quotes(q, reference, max_age):
    if not q:
        return None
    age = (reference - stamp(q["t"])).total_seconds()
    bid, ask = D(str(q["bp"])), D(str(q["ap"]))
    if 0 <= age <= max_age and 0 < bid <= ask and (ask-bid) / ((ask+bid)/2) <= D(".20"):
        return bid, ask
    return None


def candidates(api, target, previous, excluded):
    screen = api.research("data/screener?tier=tier1&sort=premiumBuyingScore&direction=desc&limit=25")
    for row in screen["rows"]:
        root, bias = row["symbol"], row["optionsDirectionalBias"]
        if bias not in ("call", "put") or not re.fullmatch("[A-Z]{1,6}", root):
            continue
        asof = stamp(row["asOf"]).date()
        if asof not in (previous.date(), target):
            continue
        packet = api.research(f"data/options/{root}?bucket=suggested&limit=5")
        if packet["symbol"] != root or stamp(packet["asOf"]).date() != asof:
            continue
        for c in packet["suggested"]:
            symbol = c["symbol"]
            expiry = date.fromisoformat(c["expirationDate"])
            code = "C" if bias == "call" else "P"
            prefix = root + expiry.strftime("%y%m%d") + code
            if (symbol in excluded or not re.fullmatch(prefix + r"[0-9]{8}", symbol)
                    or c["optionType"] != bias or c["thesisFit"] != "aligned"
                    or c["structure"] not in ("long_" + bias, "watchlist")
                    or not 7 <= (expiry-target).days <= 45 or c["dailyVolume"] < 10 or c["score"] < 65):
                continue
            yield symbol, {"research_date": str(asof), "bias": bias, "row_score": row["premiumBuyingScore"],
                           "contract_score": c["score"], "structure": c["structure"], "rationale": c["rationale"]}


def init_db(db, account):
    db.execute("CREATE TABLE IF NOT EXISTS account(id TEXT PRIMARY KEY)")
    row = db.execute("SELECT id FROM account").fetchone()
    if row and row[0] != account:
        raise ValueError("State belongs to a different paper account")
    db.execute("INSERT OR IGNORE INTO account VALUES (?)", (account,))
    db.execute("""CREATE TABLE IF NOT EXISTS orders(
        cid TEXT PRIMARY KEY, session TEXT, symbol TEXT, side TEXT, price TEXT,
        reason TEXT, status TEXT, filled TEXT DEFAULT '0', fill_price TEXT, broker_id TEXT)""")
    db.commit()


def sync(db, api, row):
    order = api.order(row["cid"])
    if order:
        if ((order["symbol"], order["side"], D(order["qty"]), D(order["limit_price"]))
                != (row["symbol"], row["side"], 1, D(row["price"]))):
            raise ValueError("Broker order conflicts with journal")
        db.execute("UPDATE orders SET status=?, filled=?, fill_price=?, broker_id=? WHERE cid=?",
                   (order["status"], order["filled_qty"], order["filled_avg_price"], order["id"], row["cid"]))
        db.commit()
    return order


def submit(db, api, session, symbol, side, price, reason, cid):
    db.execute("""INSERT OR IGNORE INTO orders(cid,session,symbol,side,price,reason,status)
                  VALUES(?,?,?,?,?,?,'prepared')""", (cid, str(session), symbol, side, str(price), json.dumps(reason)))
    db.commit()
    row = db.execute("SELECT * FROM orders WHERE cid=?", (cid,)).fetchone()
    if not sync(db, api, row):
        payload = {"symbol": row["symbol"], "qty": "1", "side": row["side"], "time_in_force": "day",
                   "position_intent": "buy_to_open" if row["side"] == "buy" else "sell_to_close",
                   "client_order_id": cid, "type": "limit", "limit_price": row["price"]}
        try:
            result = api.paper("orders", method="POST", payload=payload)
        except HTTPError as e:
            if e.code in (400, 403, 422) and not sync(db, api, row):
                db.execute("UPDATE orders SET status='rejected' WHERE cid=?", (cid,))
                db.commit()
            raise
        db.execute("UPDATE orders SET broker_id=?,status=?,filled=?,fill_price=? WHERE cid=?",
                   (result["id"], result["status"], result["filled_qty"], result["filled_avg_price"], cid))
        db.commit()
    return {"client_order_id": cid, "symbol": symbol, "side": side, "limit": str(price),
            "order": dict(db.execute("SELECT broker_id,status FROM orders WHERE cid=?", (cid,)).fetchone())}


def cycle(db, api):
    account = api.paper("account")
    init_db(db, account["id"])
    clock = api.paper("clock")
    now, target, close, previous = session_context(api, clock)
    is_open = clock["is_open"]
    cutoff = now >= close - timedelta(minutes=30)
    for row in db.execute("SELECT * FROM orders ORDER BY rowid").fetchall():
        if row["status"] in TERMINAL:
            continue
        order = sync(db, api, row)
        if order and order["status"] in TERMINAL:
            continue
        if order is None:
            if row["status"] != "prepared":
                raise ValueError("Previously acknowledged order missing at broker")
            # The POST may have timed out before the broker received it.
            # Keep the ID reserved and reconcile again. Never replay stale terms.
            return {"submission_unconfirmed": row["cid"]}
        cancel = cutoff and is_open and row["side"] == "buy"
        if is_open and row["side"] == "sell" and order["status"] in ("new", "accepted"):
            current = quotes(api.quote(row["symbol"]), now, 120)
            cancel = bool(current and current[0] < D(row["price"]))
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
        q = quotes(api.quote(symbol), now, 120)
        if not q:
            return {"awaiting_quote": symbol}
        cost = D(pos["avg_entry_price"])
        entered = db.execute("SELECT session FROM orders WHERE symbol=? AND side='buy' AND status='filled' ORDER BY rowid DESC LIMIT 1", (symbol,)).fetchone()[0]
        if cutoff or str(target) > entered or q[0] <= cost * D(".80") or q[0] >= cost * D("1.30"):
            attempt = db.execute("SELECT count(*) FROM orders WHERE session=? AND side='sell'", (str(target),)).fetchone()[0]
            return submit(db, api, target, symbol, "sell", q[0], "session or premium exit", f"wdopt-{target}-exit-{attempt}")
        return {"holding": symbol}
    if cutoff or db.execute("SELECT 1 FROM orders WHERE session=? AND side='buy'", (str(target),)).fetchone():
        return {"entry_complete": str(target)}
    if account["status"] != "ACTIVE" or account["trading_blocked"] or account["account_blocked"] or int(account["options_trading_level"]) < 2:
        raise ValueError("Paper account unavailable for long options")
    budget = min(D(os.getenv("MAX_PREMIUM_USD", "750")), D(account["options_buying_power"]))
    for symbol, reason in candidates(api, target, previous, set(positions) | busy):
        latest_clock = api.paper("clock")
        latest = stamp(latest_clock["timestamp"])
        if latest_clock["is_open"] != is_open or latest >= close - timedelta(minutes=30):
            return {"session_changed": str(target)}
        reference = latest if is_open else min(latest, previous + timedelta(minutes=15))
        q = quotes(api.quote(symbol), reference, 120 if is_open else 1800)
        if not q:
            continue
        # A resting bid deliberately limits the premium paid across the overnight gap.
        price = q[0]
        if price * 100 > budget:
            continue
        contract = api.paper("options/contracts/" + symbol)
        if not (contract["symbol"] == symbol and contract["tradable"] and contract["status"] == "active"
                and D(contract["size"]) == 100 and D(contract["multiplier"]) == 100):
            continue
        reason.update(feed="indicative", bid=str(q[0]), ask=str(q[1]), session_open=is_open)
        return submit(db, api, target, symbol, "buy", price, reason, f"wdopt-{target}-entry")
    return {"no_eligible_contract": str(target)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["once", "status"])
    args = parser.parse_args()
    state = Path(os.getenv("BROKER_STATE_DIR", "state"))
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with sqlite3.connect(state / "journal.sqlite") as db:
            db.row_factory = sqlite3.Row
            api = API()
            if args.command == "once":
                result = cycle(db, api)
            else:
                init_db(db, api.paper("account")["id"])
                for row in db.execute("SELECT * FROM orders").fetchall():
                    if row["status"] not in TERMINAL:
                        sync(db, api, row)
                result = [dict(row) for row in db.execute("SELECT * FROM orders ORDER BY rowid DESC LIMIT 20")]
            print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except HTTPError as exc:
        sys.exit(f"HTTP {exc.code} for {urlsplit(exc.url).hostname}{urlsplit(exc.url).path}")
