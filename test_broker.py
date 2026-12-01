import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from decimal import Decimal as D
from wolfdesk_broker.api import API
from wolfdesk_broker.cli import main, run
from wolfdesk_broker.config import settings
from wolfdesk_broker.daemon import daemon
from wolfdesk_broker.journal import worker_lock
from wolfdesk_broker.market import quotes, stamp
from wolfdesk_broker.strategy import retest
from wolfdesk_broker.trading import cycle
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit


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
        self.cfg = dict(settings(), entry_strategy="research", require_retest=True, allow_thesis_entry=True,
                        entry_limit_at="bid", reentry_cooldown_minutes=5, max_entries_per_session=4)
        defaults = patch("wolfdesk_broker.trading.settings", return_value=self.cfg)
        defaults.start()
        self.addCleanup(defaults.stop)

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

    def gauntlet_report(self):
        return {"version": 1, "symbol": "XLV", "direction": "bullish", "setup": "trend", "scope": "all", "verdict": "pass",
                "asOf": self.api.now.isoformat(), "exitAt": "2026-11-30T20:30:00.000Z",
                "gates": [{"step": step, "status": "pass"} for step in ("thesis", "positioning", "surface", "events")]}

    def thesis_market(self, *, row_score=30, snapshot_score=25, snapshot_bias="call", report=None, fresh_bars=False):
        paths = []
        def research(path):
            paths.append(path)
            if path.startswith("analyze/gauntlet/"):
                if isinstance(report, Exception):
                    raise report
                scoped = dict(self.gauntlet_report(), scope="thesis", verdict="step_only",
                              gates=[{"step": "thesis", "status": "pass", "reason": "Daily trend confirmed"}])
                return {"gauntlet": scoped if report is None else report}
            response = Paper.research(self.api, path)
            if path.startswith("data/screener?"):
                response["rows"][0]["directionalConvictionScore"] = row_score
            elif path.startswith("data/symbol/"):
                response["packet"]["snapshot"].update(directionalConvictionScore=snapshot_score, optionsDirectionalBias=snapshot_bias)
            elif not fresh_bars:
                for bar in response["bars"]:
                    bar["timestamp"] = (stamp(bar["timestamp"]) - timedelta(minutes=15)).isoformat()
            return response
        self.api.research = research
        return paths

    def test_daily_thesis_enters_without_bars_and_cannot_replay_after_timeout(self):
        paths = self.thesis_market()
        entry = cycle(self.db, self.api)
        self.assertEqual(entry["side"], "buy")
        self.assertIn("sort=directionalConvictionScore", paths[0])
        self.assertFalse(any(path.startswith("data/bars/") for path in paths))
        query = parse_qs(urlsplit(paths[-1]).query)
        self.assertEqual(query, {"step": ["thesis"], "direction": ["bullish"], "setup": ["trend"],
                                 "exitAt": ["2026-11-30T15:30:00-05:00"]})
        reason = json.loads(self.db.execute("SELECT reason FROM orders").fetchone()[0])
        self.assertIsNone(reason["retest"])
        self.assertEqual(reason["thesis"]["conviction_score"], 25)
        self.assertEqual(reason["thesis"]["gate"]["reason"], "Daily trend confirmed")
        order = self.api.orders[entry["client_order_id"]]
        cycle(self.db, self.api)
        self.assertEqual(order["status"], "accepted")
        self.api.now += timedelta(minutes=3)
        cycle(self.db, self.api)
        self.assertEqual(order["status"], "canceled")
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.assertEqual(sum(p.startswith("analyze/gauntlet/") for p in paths), 1)
        self.assertIn("entry_complete", cycle(self.db, self.api, dict(self.cfg, max_entries_per_session=1)))
        self.thesis_market(fresh_bars=True)
        self.assertEqual(cycle(self.db, self.api)["side"], "buy")
        reasons = [json.loads(r[0]) for r in self.db.execute("SELECT reason FROM orders ORDER BY rowid")]
        self.assertIsNotNone(reasons[1]["retest"])
        self.assertNotIn("thesis", reasons[1])

    def test_daily_thesis_requires_conviction_agreement_and_a_fresh_passing_step(self):
        full = self.gauntlet_report()
        scoped = dict(full, scope="thesis", verdict="step_only", gates=[full["gates"][0]])
        cases = [
            {"row_score": 24.9}, {"snapshot_score": 24.9}, {"row_score": None}, {"snapshot_score": "90"},
            {"snapshot_score": True}, {"row_score": float("nan")}, {"snapshot_bias": "put"},
            {"report": full}, {"report": dict(scoped, direction="bearish")},
            {"report": dict(scoped, asOf=(self.api.now - timedelta(seconds=181)).isoformat())},
            {"report": dict(scoped, asOf=(self.api.now + timedelta(seconds=3)).isoformat())},
            {"report": dict(scoped, gates=[{"step": "thesis", "status": "reject"}])},
            {"report": dict(scoped, gates=[{"step": "thesis", "status": "incomplete"}])},
            {"report": TimeoutError()},
        ]
        for case in cases:
            with self.subTest(case=case):
                self.thesis_market(**case)
                self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        paths = self.thesis_market()
        self.assertIn("no_eligible_contract", cycle(self.db, self.api, dict(self.cfg, allow_thesis_entry=False)))
        self.assertFalse(any(p.startswith("analyze/gauntlet/") for p in paths))
        self.thesis_market(fresh_bars=True, report=TimeoutError())
        self.assertEqual(cycle(self.db, self.api)["side"], "buy")

    def test_daily_thesis_preserves_full_gauntlet_and_quote_requirements(self):
        cfg = dict(self.cfg, require_gauntlet=True)
        self.thesis_market()
        self.assertIn("no_eligible_contract", cycle(self.db, self.api, cfg))
        paths = self.thesis_market(report=self.gauntlet_report())
        with patch.object(self.api, "quote", return_value=dict(bp=2, ap=3, t=self.api.now.isoformat())):
            self.assertIn("no_eligible_contract", cycle(self.db, self.api, cfg))
        with patch.object(self.api, "quote", return_value=dict(bp=2, ap=2.01, t=(self.api.now-timedelta(minutes=5)).isoformat())):
            self.assertIn("no_eligible_contract", cycle(self.db, self.api, cfg))
        self.api.bid = 9
        self.assertIn("no_eligible_contract", cycle(self.db, self.api, cfg))
        self.api.bid = 5
        paths.clear()
        self.assertEqual(cycle(self.db, self.api, cfg)["side"], "buy")
        reports = [p for p in paths if p.startswith("analyze/gauntlet/")]
        self.assertEqual(len(reports), 1)
        self.assertNotIn("step", parse_qs(urlsplit(reports[0]).query))
        reason = json.loads(self.db.execute("SELECT reason FROM orders").fetchone()[0])
        self.assertEqual(reason["gauntlet"], self.gauntlet_report())
        self.assertEqual(reason["thesis"]["gate"], reason["gauntlet"]["gates"][0])

    def test_gauntlet_pass_uses_session_exit_and_retains_all_entry_checks(self):
        research = self.api.research
        queries = []
        def respond(path):
            if path.startswith("analyze/gauntlet/"):
                queries.append(urlsplit(path))
                return {"gauntlet": self.gauntlet_report()}
            return research(path)
        self.api.research = respond
        cfg = dict(self.cfg, require_gauntlet=True)
        self.api.bid = 9
        self.assertIn("no_eligible_contract", cycle(self.db, self.api, cfg))
        self.api.bid = 5
        self.assertEqual(cycle(self.db, self.api, cfg)["side"], "buy")
        self.assertEqual(queries[-1].path, "analyze/gauntlet/XLV")
        self.assertEqual(parse_qs(queries[-1].query), {"direction": ["bullish"], "setup": ["trend"], "exitAt": ["2026-11-30T15:30:00-05:00"]})
        reason = json.loads(self.db.execute("SELECT reason FROM orders").fetchone()[0])
        self.assertEqual(reason["gauntlet"], self.gauntlet_report())

    def test_gauntlet_rejects_incomplete_stale_malformed_and_mismatched_packets(self):
        report = self.gauntlet_report()
        gates = report["gates"]
        research = self.api.research
        cases = [None, {}, dict(report, version=True), dict(report, symbol="NVDA"), dict(report, direction="bearish"),
                 dict(report, exitAt="2026-11-30T20:31:00Z"), dict(report, asOf="2026-11-30T11:00:00"),
                 dict(report, asOf=(self.api.now-timedelta(minutes=4)).isoformat()),
                 dict(report, asOf=(self.api.now+timedelta(minutes=1)).isoformat()),
                 dict(report, setup="breakout"), dict(report, scope="surface"), dict(report, verdict="reject"), dict(report, verdict="incomplete"),
                 dict(report, gates=gates[:-1]), dict(report, gates=[gates[0]] * 4),
                 dict(report, gates=[*gates[:-1], {"step": "events", "status": "incomplete"}])]
        for packet in cases:
            with self.subTest(packet=packet):
                self.api.research = lambda path: {"gauntlet": packet} if path.startswith("analyze/gauntlet/") else research(path)
                self.assertIn("no_eligible_contract", cycle(self.db, self.api, dict(self.cfg, require_gauntlet=True)))
                self.assertFalse(self.api.orders)

    def test_gauntlet_outage_blocks_entries_and_does_not_block_position_exits(self):
        research = self.api.research
        def offline(path):
            if path.startswith("analyze/gauntlet/"):
                raise TimeoutError("research unavailable")
            return research(path)
        self.api.research = offline
        with self.assertRaises(TimeoutError):
            cycle(self.db, self.api, dict(self.cfg, require_gauntlet=True))
        self.assertFalse(self.api.orders)
        self.assertEqual(cycle(self.db, self.api, dict(self.cfg, require_gauntlet=False))["side"], "buy")
        self.api.fill("buy", "5.00")
        self.api.bid = 4.00
        self.assertEqual(cycle(self.db, self.api, dict(self.cfg, require_gauntlet=True))["side"], "sell")

    def test_external_position_skipped(self):
        self.api.positions = [dict(symbol=self.api.symbol, qty="1")]
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.assertFalse(self.api.orders)

    def test_budget(self):
        self.api.bid = 8
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))

    def test_stop_boundary_and_config(self):
        cfg = dict(self.cfg, stop_loss_pct=7)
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
        self.assertIn("entry_complete", cycle(self.db, self.api, dict(self.cfg, allow_reentry=False)))
        self.api.now += timedelta(minutes=5)
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.api.now += timedelta(minutes=10)
        self.assertIn("entry_complete", cycle(self.db, self.api, dict(self.cfg, max_entries_per_session=1)))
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
        cfg = self.cfg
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
    def test_daemon_reads_checkout_env_and_defaults_to_market_session(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "broker state"
            (root / ".env").write_text(
                "export ALPACA_API_KEY=paper#test=value  # key for this checkout\n"
                "ALPACA_API_SECRET=from-file\n"
                "WOLFDESK_AGENT_COOKIE_VALUE='cookie #1'\n"
                "WOLFDESK_AGENT_ENDPOINT=https://www.wolfdesk.app/agent\n"
                f"BROKER_STATE_DIR='{state}'\n"
            )
            with (
                patch("wolfdesk_broker.config.PROJECT_ROOT", root),
                patch.dict(os.environ, {"ALPACA_API_SECRET": "from-shell"}, clear=True),
                patch.object(sys, "argv", ["broker.py", "daemon", "--foreground"]),
                patch.object(API, "paper", autospec=True, return_value={"is_open": False}) as paper,
                patch("wolfdesk_broker.daemon.serve") as serve,
            ):
                main()
                paper.assert_called_once()
                client, endpoint = paper.call_args.args
                self.assertEqual(endpoint, "clock")
                self.assertEqual(client.headers, {"APCA-API-KEY-ID": "paper#test=value",
                                                 "APCA-API-SECRET-KEY": "from-shell"})
                self.assertEqual(client.cookie["Cookie"], "wolfdesk_agent_session=cookie #1")
                self.assertTrue((state / "daemon.lock").exists())
                serve.assert_not_called()
                with patch.object(sys, "argv", ["broker.py", "daemon", "--foreground", "--no-market-session"]):
                    main()
                self.assertIsNone(serve.call_args.args[-1])

    def test_missing_or_empty_credentials_name_the_setting(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("ALPACA_API_KEY=\nALPACA_API_SECRET=private-test-value\n")
            with (
                patch("wolfdesk_broker.config.PROJECT_ROOT", root),
                patch.dict(os.environ, {"BROKER_STATE_DIR": tmp}, clear=True),
                patch.object(sys, "argv", ["broker.py", "daemon", "--foreground"]),
                self.assertRaises(SystemExit) as error,
            ):
                run()
            self.assertIn("ALPACA_API_KEY", str(error.exception))
            self.assertIn(".env", str(error.exception))
            self.assertNotIn("private-test-value", str(error.exception))

    def test_read_only_monitor_loads_state_path_without_credentials(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "broker state"
            (root / ".env").write_text(f"BROKER_STATE_DIR='{state}'\nALPACA_API_KEY='unterminated\n")
            with (
                patch("wolfdesk_broker.config.PROJECT_ROOT", root),
                patch.dict(os.environ, {}, clear=True),
                patch.object(sys, "argv", ["broker.py", "interactive", "--snapshot"]),
                patch("wolfdesk_broker.cli.watch") as watch,
            ):
                main()
                watch.assert_called_once_with(state, True)
                self.assertNotIn("ALPACA_API_KEY", os.environ)

    def test_checkout_config_and_read_only_watch(self):
        import subprocess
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
