import sqlite3
import unittest
from unittest.mock import Mock

from broker import D, cycle, quotes, stamp


class Paper:
    symbol = "XLV261218C00180000"

    def __init__(self):
        self.orders = {}
        self.positions = []
        self.open = False

    def paper(self, path, method="GET", payload=None):
        if path == "account":
            return dict(id="paper1", status="ACTIVE", trading_blocked=False, account_blocked=False,
                        options_trading_level=2, options_buying_power="10000")
        if path == "clock":
            return dict(timestamp="2026-11-30T10:00:00-05:00" if self.open else "2026-11-29T23:00:00-05:00",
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
            self.orders[cid] = dict(payload, id=cid, status="accepted", filled_qty="0", filled_avg_price=None)
            return self.orders[cid]
        raise AssertionError(path)

    def research(self, path):
        asof = "2026-11-27T05:00:00Z"
        if path.startswith("data/screener?"):
            return dict(rows=[dict(symbol="XLV", optionsDirectionalBias="call", premiumBuyingScore=49, asOf=asof)])
        return dict(symbol="XLV", asOf=asof, suggested=[dict(symbol=self.symbol, optionType="call",
                    expirationDate="2026-12-18", thesisFit="aligned", structure="watchlist", dailyVolume=100,
                    score=74, rationale=["Aligned"])])

    def quote(self, symbol):
        if self.open:
            return dict(bp=8, ap=8.5, t="2026-11-30T14:59:57Z")
        return dict(bp=5.87, ap=6.8, t="2026-11-27T18:13:58Z")

    def order(self, cid):
        return self.orders.get(cid)

    def fill(self, side, price):
        order = next(o for o in self.orders.values() if o["side"] == side)
        order.update(status="filled", filled_qty="1", filled_avg_price=price)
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
        self.api.open = True
        self.assertEqual(cycle(self.db, self.api)["side"], "sell")
        self.api.fill("sell", "8.00")
        self.assertIn("entry_complete", cycle(self.db, self.api))
        self.assertEqual(len(self.api.orders), 2)

    def test_external_position_skipped(self):
        self.api.positions = [dict(symbol=self.api.symbol, qty="1")]
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))
        self.assertFalse(self.api.orders)

    def test_budget(self):
        self.api.quote = Mock(return_value=dict(bp=8, ap=8.5, t="2026-11-27T18:13:58Z"))
        self.assertIn("no_eligible_contract", cycle(self.db, self.api))

    def test_age_and_spread(self):
        now = stamp("2026-11-30T10:00:00-05:00")
        q = dict(bp=2, ap=2.1, t="2026-11-30T09:59:00-05:00")
        self.assertEqual(quotes(q, now, 120), (D("2"), D("2.1")))
        for changes in [dict(ap=1), dict(ap=5), dict(t="2026-11-27T10:00:00-05:00")]:
            self.assertIsNone(quotes(dict(q, **changes), now, 120))
