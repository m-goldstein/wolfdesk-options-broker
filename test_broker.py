import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from decimal import Decimal as D
from wolfdesk_broker.config import settings
from wolfdesk_broker.daemon import daemon
from wolfdesk_broker.journal import worker_lock
from wolfdesk_broker.market import quotes, stamp
from wolfdesk_broker.strategy import retest
from wolfdesk_broker.trading import cycle
from datetime import timedelta


class Paper:
    symbol = "XLV261218C00180000"

    def __init__(self):
        self.orders = {}
        self.positions = []
        self.open = True
        self.now = stamp("2026-11-30T10:00:00-05:00")
        self.bid = 5.87

    def paper(self, path, method="GET", payload=None):
        if path == "account":
            return dict(id="paper1", status="ACTIVE", trading_blocked=False, account_blocked=False,
                        options_trading_level=2, options_buying_power="10000")
        if path == "clock":
            return dict(timestamp=self.now.isoformat() if self.open else "2026-11-29T23:00:00-05:00",
                        is_open=self.open, next_open="2026-11-30T09:30:00-05:00")
        if path.startswith("calendar?"):
            return [dict(date="2026-11-27", close="13:00"), dict(date="2026-11-30", close="16:00")]
        if path == "positions":
            return self.positions
        if path.startswith("orders?"):
            return []
        if path.startswith("options/contracts/"):
            return dict(symbol=self.symbol, tradable=True, status="active", size="100", multiplier="100")
        if method == "POST":
            cid = payload["client_order_id"]
            assert cid not in self.orders
            self.orders[cid] = dict(payload, id=cid, status="accepted", filled_qty="0", filled_avg_price=None, submitted_at=self.now.isoformat())
            return self.orders[cid]
        if method == "DELETE":
            self.orders[path.split("/")[-1]]["status"] = "canceled"
            return None
        raise AssertionError(path)

    def research(self, path):
        asof = "2026-11-27T05:00:00Z"
        if path.startswith("data/screener?"):
            return dict(rows=[dict(symbol="XLV", optionsDirectionalBias="call", premiumBuyingScore=49, asOf=asof)])
        if path.startswith("data/bars/"):
            return dict(symbol="XLV", timeframe="5Min", bars=[
                dict(timestamp=(self.now-timedelta(minutes=10)).isoformat(), close=102),
                dict(timestamp=(self.now-timedelta(minutes=5)).isoformat(), low=100, high=102, close=101)])
        return {"packet": {"symbol": "XLV", "snapshot": dict(asOf=asof, twentyDayLow=100, optionsDirectionalBias="call"),
                "optionContracts": {"suggested": [dict(symbol=self.symbol, optionType="call",
                    expirationDate="2026-12-18", thesisFit="aligned", structure="watchlist", dailyVolume=100,
                    score=74, rationale=["Aligned"])]}}}

    def quote(self, symbol):
        return dict(bp=self.bid, ap=self.bid+0.05, t=self.now.isoformat())

    def order(self, cid):
        return self.orders.get(cid)

    def fill(self, side, price):
        order = next(o for o in self.orders.values() if o["side"] == side)
        order.update(status="filled", filled_qty="1", filled_avg_price=price, filled_at=self.now.isoformat())
        self.positions = [dict(symbol=self.symbol, qty="1", avg_entry_price=price)] if side == "buy" else []


class BrokerTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.api = Paper()

    def test_ambiguous_submit_recovers_through_exit(self):
        real = self.api.paper
        def lost_response(path, **kw):
            result = real(path, **kw)
            if kw.get("method") == "POST":
                raise TimeoutError()
            return result
        self.api.paper = lost_response
        with self.assertRaises(TimeoutError):
            cycle(self.db, self.api)
        self.api.paper = real
        self.assertEqual(cycle(self.db, self.api)["status"], "accepted")
        self.api.fill("buy", "5.87")
        self.api.bid = 6.17
        self.assertEqual(cycle(self.db, self.api)["side"], "sell")
        self.api.fill("sell", "8.00")
        self.assertIn("cooldown_until", cycle(self.db, self.api))
        self.assertEqual(len(self.api.orders), 2)

    def test_external_position_skipped(self):
        self.api.positions = [dict(symbol=self.api.symbol, qty="1")]
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.assertFalse(self.api.orders)

    def test_budget(self):
        self.api.bid = 8
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))

    def test_stop_boundary_and_config(self):
        cfg = dict(settings(), stop_loss_pct=7)
        cycle(self.db, self.api, cfg)
        self.api.fill("buy", "5.00")
        self.api.bid = 4.66
        self.assertIn("holding", cycle(self.db, self.api, cfg))
        self.api.bid = 4.65
        sell = cycle(self.db, self.api, cfg)
        self.assertEqual(self.api.orders[sell["client_order_id"]]["type"], "market")
        self.assertEqual(self.api.orders[sell["client_order_id"]]["position_intent"], "sell_to_close")

    def test_reentry_needs_two_new_bars_after_cooldown(self):
        entry = cycle(self.db, self.api)
        self.api.fill("buy", "5.00")
        self.api.bid = 5.24
        self.assertIn("holding", cycle(self.db, self.api))
        self.api.bid = 5.25
        self.assertEqual(cycle(self.db, self.api)["side"], "sell")
        self.api.fill("sell", "5.25")
        self.assertIn("entry_complete", cycle(self.db, self.api, dict(settings(), allow_reentry=False)))
        self.api.now += timedelta(minutes=5)
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.api.now += timedelta(minutes=10)
        self.assertIn("entry_complete", cycle(self.db, self.api, dict(settings(), max_entries_per_session=1)))
        another = cycle(self.db, self.api)
        self.assertNotEqual(entry["client_order_id"], another["client_order_id"])
        self.assertEqual(another["side"], "buy")

    def test_timeout_cannot_replay_same_signal(self):
        entry = cycle(self.db, self.api)
        self.api.orders[entry["client_order_id"]]["submitted_at"] = (self.api.now-timedelta(minutes=3)).isoformat()
        cycle(self.db, self.api)
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.assertEqual(len(self.api.orders), 1)

    def test_former_support_and_closed_bars(self):
        now = self.api.now
        cfg = settings()
        bars = [dict(timestamp=(now-timedelta(minutes=10)).isoformat(),close=98),
                dict(timestamp=(now-timedelta(minutes=5)).isoformat(), high=100, low=98, close=99),
                dict(timestamp=now.isoformat(), high=110, low=80, close=110)]
        self.assertTrue(retest(bars, D("100"), "put", now, cfg))
        self.assertIsNone(retest(bars, D("100"), "call", now, cfg))
        self.assertIsNone(retest(bars[:2], D("100"), "put", now+timedelta(minutes=4), cfg))
        bars[1]["high"] = 102
        self.assertIsNone(retest(bars, D("100"), "put", now, cfg))

    def test_closed_market(self):
        self.api.open = False
        self.assertIn("market_closed", cycle(self.db, self.api))
        self.assertFalse(self.api.orders)

    def test_age_and_spread(self):
        now = stamp("2026-11-30T10:00:00-05:00")
        q = dict(bp=2, ap=2.1, t="2026-11-30T09:59:00-05:00")
        self.assertEqual(quotes(q, now, 120), (D("2"), D("2.1")))
        for changes in [dict(ap=1), dict(ap=5), dict(t="2026-11-27T10:00:00-05:00")]:
            self.assertIsNone(quotes(dict(q, **changes), now, 120))


class MarketSessionDaemonTest(unittest.TestCase):
    def test_closed_market_skips_start(self):
        with TemporaryDirectory() as tmp, patch("wolfdesk_broker.daemon.API") as api, patch("wolfdesk_broker.daemon.serve") as serve:
            api.return_value.paper.return_value = {"is_open": False}
            daemon(Path(tmp), 60, foreground=True, market_session=True)
            api.return_value.paper.assert_called_once_with("clock")
            serve.assert_not_called()

    def test_concurrent_cron_invocation_exits_successfully(self):
        with TemporaryDirectory() as tmp, worker_lock(Path(tmp), "daemon.lock"), patch("wolfdesk_broker.daemon.API") as api:
            with self.assertRaises(SystemExit) as result:
                daemon(Path(tmp), 60, foreground=True, market_session=True)
            self.assertEqual(result.exception.code, 0)
            api.assert_not_called()

    def test_stops_at_reported_close_even_after_provider_error(self):
        for close_time in ("2026-06-01T16:00:00-04:00", "2026-11-27T13:00:00-05:00"):
            close = stamp(close_time)
            with (
                self.subTest(close=close_time),
                TemporaryDirectory() as tmp,
                patch("wolfdesk_broker.daemon.API") as api,
                patch("wolfdesk_broker.daemon.datetime") as wall_clock,
                patch("wolfdesk_broker.daemon.signal.signal"),
                patch("wolfdesk_broker.daemon.threading.Event") as event,
                patch("wolfdesk_broker.daemon.trading_cycle", side_effect=TimeoutError) as cycle,
            ):
                api.return_value.paper.return_value = {"is_open": True, "next_close": close_time}
                wall_clock.now.side_effect = [close - timedelta(seconds=10), close - timedelta(seconds=4), close]
                event.return_value.is_set.return_value = False
                daemon(Path(tmp), 60, foreground=True, market_session=True)
                event.return_value.wait.assert_called_once_with(4)
                cycle.assert_called_once()


class ProjectCommandTest(unittest.TestCase):
    def test_checkout_config_and_read_only_watch(self):
        import json
        import os
        import subprocess
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            script = Path(__file__).resolve().with_name("broker.py")
            env = {"PATH": os.environ["PATH"], "BROKER_STATE_DIR": str(path / "journal")}
            def invoke(*args):
                return subprocess.check_output([sys.executable, script, *args], env=env, text=True, cwd=path)
            self.assertEqual(float(json.loads(invoke("config"))["take_profit_pct"]), 5)
            self.assertIn("Daemon offline", invoke("interactive", "--snapshot"))
            self.assertFalse((path / "journal").exists())
