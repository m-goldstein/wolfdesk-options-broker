import io
import json
import sqlite3
import tomllib
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from test_broker import Paper
from wolfdesk_broker.api import API
from wolfdesk_broker.config import DEFAULT_STRATEGY
from wolfdesk_broker.market import stamp
from wolfdesk_broker.monitor import activity, realized_results
from wolfdesk_broker.newsletter import generate
from wolfdesk_broker.scalp import newsletter_ideas, stock_setup
from wolfdesk_broker.trading import cycle


class ScalpPaper(Paper):
    def __init__(self):
        super().__init__()
        self.now = self.now.replace(hour=12, minute=30)
        self.bid = 4.95
        self.picks = [{"symbol": "XLV", "rank": 1, "structure": "LONG_CALL", "optionType": "call",
                       "contractsToConsider": [{"contractSymbol": self.symbol, "optionType": "call"}]}]
        self.bars = []

    def daily_newsletter(self, session):
        return self.picks, "ready" if self.picks else "HTTP 502"

    def liquid_symbols(self, session):
        return ["XLV"]

    def stock_bars(self, symbols, start, end):
        return {"XLV": self.bars}

    def stock_quote(self, root):
        return None

    def option_chain(self, root, bias, spot, day, cfg):
        return {self.symbol: {"latestQuote": self.quote(self.symbol), "dailyBar": {"v": 100}}}

    def research(self, path):
        raise AssertionError("Unexpected legacy research request " + path)

    def quote(self, symbol):
        return {"bp": self.bid, "ap": round(self.bid + 0.05, 2), "t": self.now.isoformat()}

    def fill_latest(self, price):
        order = list(self.orders.values())[-1]
        order.update(status="filled", filled_qty="1", filled_avg_price=price, filled_at=self.now.isoformat())
        self.positions = [{"symbol": self.symbol, "qty": "1"}] if order["side"] == "buy" else []


def bounce_bars(now, *, lower_band=False):
    bars = []
    for i in range(20):
        px = 180.1 if i % 2 else 179.9
        bars.append({"t": (now-timedelta(minutes=5*(21-i))).isoformat(), "o": px, "h": px+0.01, "l": px-0.01, "c": px})
    bars.append({"t": (now-timedelta(minutes=5)).isoformat(), "o": 180.1, "h": 180.4,
                 "l": 179.6 if lower_band else 180.0, "c": 180.3})
    return bars


class ScalpTest(unittest.TestCase):
    def setUp(self):
        self.api = ScalpPaper()
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.cfg = tomllib.loads(DEFAULT_STRATEGY, parse_float=Decimal)

    def run_cycle(self):
        return cycle(self.db, self.api, self.cfg)

    def test_buy_take_five_percent_and_repeat_at_next_window(self):
        for _ in range(2):
            self.api.bid = 4.95
            entry = self.run_cycle()
            self.assertEqual((entry["side"], entry["source"], Decimal(entry["limit"])), ("buy", "newsletter", 5))
            self.api.fill_latest("5.00")
            self.api.bid = 5.24
            holding = self.run_cycle()
            self.assertEqual((holding["holding"], holding["bid_change_pct"]), (self.api.symbol, "+4.80"))
            self.assertEqual(Decimal(holding["take_profit_at"]), Decimal("5.25"))
            self.assertIn("bid 5.24 (+4.80%)", activity(holding))
            self.api.bid = 5.25
            exit_order = self.run_cycle()
            self.assertEqual((exit_order["side"], exit_order["exit_reason"], exit_order["limit"]), ("sell", "take_profit", "5.25"))
            self.api.fill_latest("5.25")
            self.assertIn("cooldown_until", self.run_cycle())
            self.api.now += timedelta(minutes=1)
            self.assertIn("no_eligible_contract", self.run_cycle())
            self.api.now += timedelta(minutes=4)
        self.assertEqual(len(self.api.orders), 4)
        self.assertEqual(realized_results(self.db, self.api.now.date().isoformat()), (2, Decimal("50.00")))

    def test_bounce_enters_during_newsletter_outage_and_records_signal(self):
        self.api.picks = []
        self.api.bars = bounce_bars(self.api.now)
        order = self.run_cycle()
        self.assertEqual(order["source"], "sma_bounce")
        reason = json.loads(self.db.execute("select reason from orders").fetchone()[0])
        self.assertEqual((reason["contract_source"], reason["bar_end"]), ("option_chain", self.api.now.isoformat()))
        self.api.fill_latest("5.00")
        self.api.bid = 4.50
        self.assertEqual(self.run_cycle()["exit_reason"], "stop_loss")

    def test_filled_sources_alternate_when_newsletter_and_bounce_are_both_executable(self):
        for source in ("newsletter", "sma_bounce", "newsletter"):
            self.api.bid = 4.95
            self.api.bars = bounce_bars(self.api.now)
            self.assertEqual(self.run_cycle()["source"], source)
            self.api.fill_latest("5.00")
            self.api.bid = 5.25
            self.assertEqual(self.run_cycle()["exit_reason"], "take_profit")
            self.api.fill_latest("5.25")
            self.api.now += timedelta(minutes=5)

    def test_newsletter_without_contract_or_stock_bars_uses_quote_then_chain(self):
        del self.api.picks[0]["contractsToConsider"]
        stock = {"bp": 179.50, "ap": 180.50, "t": self.api.now.isoformat()}
        with patch.object(self.api, "stock_bars", side_effect=OSError), patch.object(self.api, "stock_quote", return_value=stock):
            self.assertEqual(self.run_cycle()["source"], "newsletter")
        reason = json.loads(self.db.execute("SELECT reason FROM orders").fetchone()[0])
        self.assertEqual((reason["rank"], reason["contract_source"]), (1, "option_chain"))

    def test_cutoff_replaces_unfilled_target_with_market_exit_when_quotes_unavailable(self):
        self.run_cycle()
        self.api.fill_latest("5.00")
        self.api.bid = 5.25
        pending = self.run_cycle()
        self.api.now = self.api.now.replace(hour=15, minute=30)
        with patch.object(self.api, "quote", side_effect=OSError):
            self.assertEqual(self.run_cycle()["pending"], pending["client_order_id"])
            exit_order = self.run_cycle()
        self.assertEqual((exit_order["exit_reason"], exit_order["limit"]), ("session_close", "market"))

    def test_bands_use_completed_bars_and_handle_bearish_reversal(self):
        now = self.api.now
        previous = stamp("2026-11-27T13:00:00-05:00")
        bars = bounce_bars(now, lower_band=True)
        bars.append({"t": now.isoformat(), "o": 180, "h": 183, "l": 175, "c": 176})
        self.assertEqual(stock_setup(bars, now, previous)[1]["source"], "bollinger_bounce")
        opposite = [dict(b, o=360-b["o"], h=360-b["l"], l=360-b["h"], c=360-b["c"]) for b in bars]
        self.assertEqual(stock_setup(opposite, now, previous)[1]["bias"], "put")
        self.assertIsNone(stock_setup(bars[:-1], now+timedelta(minutes=5), previous)[1])

    def test_newsletter_ranking_spreads_and_execution_checks(self):
        pick = self.api.picks[0]
        other = dict(pick, symbol="SPY", rank=3)
        ideas = list(newsletter_ideas([other, dict(pick, rank=2, structure="CALL_SPREAD"), pick]))
        self.assertEqual([p["root"] for p, _ in ideas], ["XLV", "SPY"])
        self.api.bid = 8
        self.assertIn("no_eligible_contract", self.run_cycle())
        self.api.bid = 4.95
        self.api.positions = [{"symbol": self.api.symbol, "qty": "2"}]
        self.assertIn("no_eligible_contract", self.run_cycle())
        self.api.positions = []
        with patch.object(self.api, "quote", return_value={"bp": 3, "ap": 5, "t": self.api.now.isoformat()}):
            self.assertIn("no_eligible_contract", self.run_cycle())
        self.assertFalse(self.api.orders)

    def test_newsletter_requires_same_session_and_survives_gateway_error(self):
        day = self.api.now.date()
        config = dict(ALPACA_API_KEY="paper", ALPACA_API_SECRET="test", WOLFDESK_AGENT_ENDPOINT="https://wolfdesk.app/agent",
                      WOLFDESK_AGENT_COOKIE_VALUE="test")
        with TemporaryDirectory() as tmp, patch.dict("os.environ", {**config, "BROKER_STATE_DIR": tmp, "BROKER_LOCAL_SIGNALBOT_DIR": ""}):
            api = API()
            saved = {"asOf": day.isoformat(), "analysisHorizon": "today", "picks": self.api.picks}
            hosted = {"analysis": {"result": saved, "generatedAt": self.api.now.isoformat()}}
            with patch.object(api, "research", return_value=hosted) as request:
                self.assertEqual(api.daily_newsletter(day), (self.api.picks, "ready"))
                api.daily_newsletter(day)
                self.assertEqual(request.call_count, 1)
            next_day = day + timedelta(days=1)
            path = Path(tmp) / "options-newsletter.json"
            self.assertEqual(json.loads(path.read_text())["picks"], self.api.picks)
            api = API()  # Recover the same day's hosted issue from disk after a daemon restart.
            with patch.object(api, "research", side_effect=HTTPError("https://example.org", 502, "", {}, None)):
                self.assertEqual(api.daily_newsletter(next_day), ([], "HTTP 502"))
                self.assertEqual(api.daily_newsletter(day)[0], self.api.picks)
            later = dict(saved, picks=[], generatedAt=(self.api.now + timedelta(minutes=2)).isoformat())
            path.write_text(json.dumps(later))
            with patch.object(API, "research", return_value=hosted):
                self.assertEqual(API().daily_newsletter(day)[0], [])
                self.assertEqual(json.loads(path.read_text()), later)

    def test_local_agent_refresh_polls_and_saves_one_issue(self):
        day = self.api.now.date().isoformat()
        issue = {"asOf": day, "analysisHorizon": "today", "picks": self.api.picks}
        def reply(**data):
            return io.BytesIO(json.dumps(dict(agent="wolfdesk-agent", **data)).encode())

        with TemporaryDirectory() as tmp, patch("wolfdesk_broker.newsletter.subprocess.Popen") as start, \
                patch("wolfdesk_broker.newsletter.socket.create_connection"), patch("wolfdesk_broker.newsletter.build_opener") as opener:
            start.return_value.poll.return_value = None
            http = opener.return_value.open
            http.side_effect = [reply(job={"id": "example"}),
                                reply(job={"id": "example", "status": "completed", "completedAt": self.api.now.isoformat()}, result=issue)]
            generate(Path(tmp), Path(tmp), day)
            generate(Path(tmp), Path(tmp), day)
            start.assert_called_once()
            start.return_value.terminate.assert_called_once()
            requests = [urlsplit(call.args[0].full_url) for call in http.call_args_list]
            self.assertTrue(all(url.hostname == "127.0.0.1" and url.path == "/agent/report/top-options/10" for url in requests))
            self.assertEqual([parse_qs(url.query) for url in requests],
                             [{"asOf": [day], "horizon": ["today"], "refresh": ["1"]}, {"jobId": ["example"]}])
            self.assertEqual(json.loads((Path(tmp) / "options-newsletter.json").read_text())["picks"], self.api.picks)
