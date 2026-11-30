"""Account journal, activity history and process locks."""
import fcntl
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime

from .market import ET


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


def open_journal(state):
    db = sqlite3.connect(state / "journal.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS events(
                  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, payload TEXT NOT NULL)""")
    return db


def record(db, payload):
    stamp_text = datetime.now(ET).isoformat(timespec="seconds")
    db.execute("INSERT INTO events(at,payload) VALUES(?,?)", (stamp_text, json.dumps(payload)))
    db.execute("DELETE FROM events WHERE seq <= (SELECT MAX(seq)-2000 FROM events)")
    db.commit()


@contextmanager
def worker_lock(state, name, nonblocking=False, *, quiet_if_busy=False):
    with (state / name).open("a+") as lock:
        try:
            flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
            fcntl.flock(lock, flags)
        except BlockingIOError:
            if quiet_if_busy:
                raise SystemExit(0) from None
            raise SystemExit("A trading worker is already running for this state directory.") from None
        yield lock


def daemon_active(state):
    try:
        with (state / "daemon.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False
