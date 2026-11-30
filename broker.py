#!/usr/bin/env python3
"""Standalone Wolfdesk / Alpaca Paper options scalper for Linux, Python 3.11+.

Export ALPACA_API_KEY, ALPACA_API_SECRET, WOLFDESK_AGENT_COOKIE_VALUE and
WOLFDESK_AGENT_ENDPOINT (e.g. https://www.wolfdesk.app/agent). Run
broker.py daemon to trade and broker.py interactive to observe. Stop a
detached worker with SIGTERM to its printed PID. BROKER_STATE_DIR selects
the persistent account journal; the default is state/ beside this script.
BROKER_STRATEGY_FILE selects an optional TOML override. See config for defaults.
"""
import argparse
import fcntl
import json
import os
import re
import select
import signal
import sqlite3
import threading
import tomllib
from contextlib import closing, contextmanager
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


DEFAULT_STRATEGY = """
# Percent values are percentage points. Order limits refer to one Alpaca paper account.
take_profit_pct = 5.0
stop_loss_pct = 10.0
require_retest = true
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
    paths = [Path(__file__).with_name("strategy.toml")]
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


def quotes(q, reference, max_age, spread_pct=20):
    if not q:
        return None
    age = (reference - stamp(q["t"])).total_seconds()
    bid, ask = D(str(q["bp"])), D(str(q["ap"]))
    if -2 <= age <= max_age and 0 < bid <= ask and (ask-bid) / ((ask+bid)/2) <= D(spread_pct) / 100:
        return bid, ask
    return None


def candidates(api, target, previous, excluded, now, cfg, after):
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
            yield symbol, {"root": root, "retest": signal, "research_date": str(asof), "bias": bias, "row_score": row["premiumBuyingScore"],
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
    cols = {r[1] for r in db.execute("PRAGMA table_info(orders)")}
    for name in ("fill_time", "submitted_at"):
        if name not in cols:
            db.execute(f"ALTER TABLE orders ADD COLUMN {name} TEXT")
    db.commit()


def sync(db, api, row):
    order = api.order(row["cid"])
    if order:
        if ((order["symbol"], order["side"], D(order["qty"]), D(order["limit_price"]) if order.get("limit_price") else "market")
                != (row["symbol"], row["side"], 1, D(row["price"]) if row["price"] != "market" else "market")):
            raise ValueError("Broker order conflicts with journal")
        db.execute("UPDATE orders SET status=?, filled=?, fill_price=?, broker_id=?, fill_time=COALESCE(?,fill_time) WHERE cid=?",
                   (order["status"], order["filled_qty"], order["filled_avg_price"], order["id"], order.get("filled_at"), row["cid"]))
        db.commit()
    return order


def submit(db, api, session, symbol, side, price, reason, cid):
    db.execute("""INSERT OR IGNORE INTO orders(cid,session,symbol,side,price,reason,status,submitted_at)
                  VALUES(?,?,?,?,?,?,'prepared',strftime('%Y-%m-%dT%H:%M:%SZ','now'))""", (cid, str(session), symbol, side, str(price), json.dumps(reason)))
    db.commit()
    row = db.execute("SELECT * FROM orders WHERE cid=?", (cid,)).fetchone()
    if not sync(db, api, row):
        payload = {"symbol": row["symbol"], "qty": "1", "side": row["side"], "time_in_force": "day",
                   "position_intent": "buy_to_open" if row["side"] == "buy" else "sell_to_close",
                   "client_order_id": cid, "type": "limit", "limit_price": row["price"]}
        if row["price"] == "market":
            payload["type"] = "market"
            del payload["limit_price"]
        try:
            result = api.paper("orders", method="POST", payload=payload)
        except HTTPError as e:
            if e.code in (400, 403, 422) and not sync(db, api, row):
                db.execute("UPDATE orders SET status='rejected' WHERE cid=?", (cid,))
                db.commit()
            raise
        db.execute("UPDATE orders SET broker_id=?,status=?,filled=?,fill_price=?,fill_time=? WHERE cid=?",
                   (result["id"], result["status"], result["filled_qty"], result["filled_avg_price"], result.get("filled_at"), cid))
        db.commit()
    return {"client_order_id": cid, "symbol": symbol, "side": side, "limit": str(price),
            "order": dict(db.execute("SELECT broker_id,status FROM orders WHERE cid=?", (cid,)).fetchone())}


def cycle(db, api, cfg=None):
    cfg = cfg or settings()
    account = api.paper("account")
    init_db(db, account["id"])
    clock = api.paper("clock")
    now, target, close, previous = session_context(api, clock)
    is_open = clock["is_open"]
    cutoff = now >= close - timedelta(minutes=cfg["flatten_before_close_minutes"])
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
    for symbol, reason in candidates(api, target, previous, set(positions) | busy, now, cfg, after):
        latest_clock = api.paper("clock")
        latest = stamp(latest_clock["timestamp"])
        if latest_clock["is_open"] != is_open or latest >= close - timedelta(minutes=cfg["flatten_before_close_minutes"]):
            return {"session_changed": str(target)}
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


@contextmanager
def worker_lock(state, name, nonblocking=False):
    with (state / name).open("a+") as lock:
        try:
            flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
            fcntl.flock(lock, flags)
        except BlockingIOError:
            raise SystemExit("A trading worker is already running for this state directory.") from None
        yield lock


def record(db, payload):
    stamp_text = datetime.now(ET).isoformat(timespec="seconds")
    db.execute("INSERT INTO events(at,payload) VALUES(?,?)", (stamp_text, json.dumps(payload)))
    db.execute("DELETE FROM events WHERE seq <= (SELECT MAX(seq)-2000 FROM events)")
    db.commit()


def open_journal(state):
    db = sqlite3.connect(state / "journal.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS events(
                  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, payload TEXT NOT NULL)""")
    return db


def trading_cycle(state, api):
    with worker_lock(state, "worker.lock"), closing(open_journal(state)) as db:
        try:
            result = cycle(db, api)
        except Exception as exc:
            # Provider response bodies can include account details.
            detail = f"HTTP {exc.code} from {urlsplit(exc.url).hostname}" if isinstance(exc, HTTPError) else type(exc).__name__
            if isinstance(exc, ValueError) and type(exc) is ValueError:
                detail = str(exc)[:150]
            record(db, {"cycle_error": detail})
            raise
        record(db, result)
        return result


def serve(state, api, interval):
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    with closing(open_journal(state)) as db:
        record(db, {"daemon_started": os.getpid()})
        try:
            while not stopped.is_set():
                delay = interval
                try:
                    result = trading_cycle(state, api)
                    opening = result.get("market_closed") or result.get("next_open")
                    if opening:
                        delay = max(1, (stamp(opening) - datetime.now(ET)).total_seconds())
                except (OSError, ValueError, KeyError, sqlite3.Error, ArithmeticError):
                    # Errors are recorded by trading_cycle. Reconcile again before any retry.
                    pass
                stopped.wait(delay)
        finally:
            record(db, {"daemon_stopped": os.getpid()})


def daemon(state, interval, foreground):
    api = API()
    settings()
    with worker_lock(state, "daemon.lock", nonblocking=True):
        if not foreground:
            # The child inherits the locked open file description. The lock is released
            # by the kernel when the last owning process exits, including on a crash.
            with closing(open_journal(state)):
                pass
            with open(os.devnull, "r+") as null, (state / "daemon-errors.log").open("a") as errors:
                pid = os.fork()
                if pid:
                    print(f"Started paper trading daemon {pid}. Watch with broker.py interactive.")
                    return
                os.setsid()
                os.dup2(null.fileno(), 0)
                os.dup2(errors.fileno(), 1)
                os.dup2(errors.fileno(), 2)
        serve(state, api, interval)


def daemon_active(state):
    try:
        with (state / "daemon.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def activity(payload):
    if "client_order_id" in payload:
        return (f"{payload['side'].upper()} {payload['symbol']} at {payload['limit']} "
                f"({payload['order']['status']}, {payload['client_order_id']})")
    if "market_closed" in payload:
        return "Market closed. Next open " + payload["market_closed"]
    return "   ".join(f"{key.replace('_', ' ')} {value}" for key, value in payload.items())


def watch(state, snapshot=False):
    """Read-only observer. Works without API credentials or the trading lock."""
    journal = state / "journal.sqlite"
    seq = None
    show_orders = True
    active = None
    print("Alpaca paper activity   |   Enter refreshes orders   |   q + Enter quits", flush=True)
    while True:
        running = daemon_active(state)
        if running != active:
            print("Daemon running" if running else "Daemon offline", flush=True)
            active = running
        if journal.exists():
            with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "events" in tables:
                    if seq is None:
                        seq = max(0, db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]-10)
                    for seq, at, payload in db.execute("SELECT seq,at,payload FROM events WHERE seq>? ORDER BY seq", (seq,)):
                        print(at, activity(json.loads(payload)), flush=True)
                        show_orders = True
                if show_orders and "orders" in tables:
                    print("Recent orders    Contract                Side   Status      Filled  Fill price")
                    for row in db.execute("""SELECT session,symbol,side,status,filled,COALESCE(fill_price,'-')
                                             FROM orders ORDER BY rowid DESC LIMIT 5"""):
                        print("{:15}  {:22}  {:5}  {:10}  {:6}  {}".format(*row))
                    sys.stdout.flush()
                    show_orders = False
        if snapshot:
            return
        if sys.stdin.isatty():
            if select.select([sys.stdin], [], [], 2)[0]:
                line = sys.stdin.readline()
                if not line or line.strip().lower() in ("q", "quit"):
                    return
                show_orders = True
        else:
            select.select([], [], [], 2)


def main():
    parser = argparse.ArgumentParser(description="Wolfdesk support-retest trader for Alpaca Paper (Python 3.11+, Linux).")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("daemon", help="start a single background trading worker")
    run.add_argument("--foreground", action="store_true", help="run under a service supervisor")
    run.add_argument("--interval", type=int, default=60, metavar="SECONDS", help="wait after each open-market cycle (default 60)")
    view = sub.add_parser("interactive", aliases=["watch"], help="watch daemon decisions and orders, read-only")
    view.add_argument("--snapshot", action="store_true", help="display once and exit")
    sub.add_parser("once", help="run one trading cycle while the daemon is stopped")
    sub.add_parser("status", help="reconcile and print the latest 20 journaled orders")
    sub.add_parser("config", help="validate and display strategy settings")
    args = parser.parse_args()
    state = Path(os.getenv("BROKER_STATE_DIR", str(Path(__file__).resolve().parent / "state"))).resolve()
    if args.command == "config":
        print(json.dumps(settings(), default=str, indent=2))
        return
    if args.command in ("interactive", "watch"):
        watch(state, args.snapshot)
        return
    os.umask(0o077)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.command == "daemon":
        if not 1 <= args.interval <= 3600:
            parser.error("--interval must be between 1 and 3600 seconds")
        daemon(state, args.interval, args.foreground)
    elif args.command == "once":
        with worker_lock(state, "daemon.lock", nonblocking=True):
            print(json.dumps(trading_cycle(state, API())))
    else:
        with worker_lock(state, "worker.lock"), closing(open_journal(state)) as db:
            api = API()
            init_db(db, api.paper("account")["id"])
            for row in db.execute("SELECT * FROM orders").fetchall():
                if row["status"] not in TERMINAL:
                    sync(db, api, row)
            print(json.dumps([dict(row) for row in db.execute("SELECT * FROM orders ORDER BY rowid DESC LIMIT 20")]))


if __name__ == "__main__":
    try:
        main()
    except HTTPError as exc:
        sys.exit(f"HTTP {exc.code} for {urlsplit(exc.url).hostname}{urlsplit(exc.url).path}")
    except KeyError as exc:
        sys.exit(f"Missing required setting or response field {exc}")
    except KeyboardInterrupt:
        pass
