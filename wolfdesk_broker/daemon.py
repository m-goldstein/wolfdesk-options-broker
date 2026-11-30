"""Run and schedule trading cycles in a single background process."""
import os
import signal
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .api import API
from .config import settings
from .journal import open_journal, record, worker_lock
from .market import ET, stamp
from .trading import cycle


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


def serve(state, api, interval, session_close=None):
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    with closing(open_journal(state)) as db:
        record(db, {"daemon_started": os.getpid()})
        try:
            while not stopped.is_set() and (session_close is None or datetime.now(ET) < session_close):
                delay = interval
                try:
                    result = trading_cycle(state, api)
                    opening = result.get("market_closed") or result.get("next_open")
                    if opening:
                        if session_close is not None:
                            break
                        delay = max(1, (stamp(opening) - datetime.now(ET)).total_seconds())
                except (OSError, ValueError, KeyError, sqlite3.Error, ArithmeticError):
                    # Errors are recorded by trading_cycle. Reconcile again before any retry.
                    pass
                if session_close is not None:
                    remaining = (session_close - datetime.now(ET)).total_seconds()
                    delay = max(0, min(delay, remaining))
                stopped.wait(delay)
        finally:
            record(db, {"daemon_stopped": os.getpid()})


def daemon(state, interval, foreground, market_session=False):
    with worker_lock(state, "daemon.lock", nonblocking=True, quiet_if_busy=market_session):
        api = API()
        settings()
        session_close = None
        if market_session:
            clock = api.paper("clock")
            if not clock["is_open"]:
                return
            session_close = stamp(clock["next_close"])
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
        serve(state, api, interval, session_close)
