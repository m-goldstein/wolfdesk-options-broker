"""Read-only terminal view of decisions and order activity."""
import json
import select
import sqlite3
import sys
from contextlib import closing

from .journal import daemon_active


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
