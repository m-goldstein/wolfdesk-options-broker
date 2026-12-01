"""Dispatch broker commands."""
import argparse
import json
import os
import sys
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .api import API
from .config import ConfigurationError, PROJECT_ROOT, load_environment, settings
from .daemon import daemon, trading_cycle
from .journal import init_db, open_journal, worker_lock
from .monitor import watch
from .orders import TERMINAL, sync


def main():
    parser = argparse.ArgumentParser(description="Wolfdesk newsletter and bounce trader for Alpaca Paper (Python 3.11+, Linux).")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("daemon", help="start a single background trading worker")
    run.add_argument("--foreground", action="store_true", help="run under a service supervisor")
    run.add_argument("--market-session", action=argparse.BooleanOptionalAction, default=True,
                     help="start only during the current market session and exit at its close (default)")
    run.add_argument("--interval", type=int, default=15, metavar="SECONDS", help="wait after each open-market cycle (default 15)")
    view = sub.add_parser("interactive", aliases=["watch"], help="watch daemon decisions and orders, read-only")
    view.add_argument("--snapshot", action="store_true", help="display once and exit")
    sub.add_parser("once", help="run one trading cycle while the daemon is stopped")
    sub.add_parser("status", help="reconcile and print the latest 20 journaled orders")
    sub.add_parser("config", help="validate and display strategy settings")
    args = parser.parse_args()
    load_environment(read_only=args.command in ("interactive", "watch", "config"))
    state = Path(os.getenv("BROKER_STATE_DIR", PROJECT_ROOT / "state")).resolve()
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
        daemon(state, args.interval, args.foreground, market_session=args.market_session)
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


def run():
    try:
        main()
    except HTTPError as exc:
        sys.exit(f"HTTP {exc.code} for {urlsplit(exc.url).hostname}{urlsplit(exc.url).path}")
    except ConfigurationError as exc:
        sys.exit(str(exc))
    except KeyError as exc:
        sys.exit(f"Missing required setting or response field {exc}")
    except KeyboardInterrupt:
        pass
