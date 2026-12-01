"""Read-only terminal view of decisions and order activity."""
import json
import select
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from decimal import Decimal

from .journal import daemon_active
from .market import ET


def realized_results(db, session):
    sales = db.execute("""SELECT s.filled, s.fill_price,
        (SELECT b.fill_price FROM orders b WHERE b.symbol=s.symbol AND b.side='buy'
         AND CAST(b.filled AS REAL)>0 AND b.rowid<s.rowid ORDER BY b.rowid DESC LIMIT 1)
        FROM orders s WHERE s.session=? AND s.side='sell' AND CAST(s.filled AS REAL)>0""", (session,))
    trades, gross = 0, Decimal(0)
    for qty, sold, cost in sales:
        if sold is not None and cost is not None:
            trades += 1
            gross += (Decimal(sold) - Decimal(cost)) * Decimal(qty) * 100
    return trades, gross


def activity(payload):
    if "client_order_id" in payload:
        signal = payload.get("source") or payload.get("exit_reason")
        return (f"{payload['side'].upper()} {payload['symbol']} at {payload['limit']} "
                f"({payload['order']['status']}, {payload['client_order_id']})" + (f"  {signal}" if signal else ""))
    if "market_closed" in payload:
        return "Market closed. Next open " + payload["market_closed"]
    if "holding" in payload and "bid_change_pct" in payload:
        return (f"Holding {payload['holding']}   fill {payload['entry_fill']}   bid {payload['bid']} "
                f"({payload['bid_change_pct']}%)   target {payload['take_profit_at'] or 'off'}   "
                f"stop {payload['stop_loss_at'] or 'off'}")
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
                    trades, gross = realized_results(db, datetime.now(ET).date().isoformat())
                    print(f"Today    Closed trades {trades}    Gross realized P/L ${gross:+.2f}")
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
