"""Authenticated Wolfdesk research and Alpaca paper HTTP requests."""
import json
import os
import subprocess
import sys
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import ConfigurationError, PROJECT_ROOT
from .market import stamp
from .newsletter import issue_matches, save_issue

PAPER = "https://paper-api.alpaca.markets/v2/"
DATA = "https://data.alpaca.markets/v1beta1/options/"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class API:
    def __init__(self):
        required = ("ALPACA_API_KEY", "ALPACA_API_SECRET", "WOLFDESK_AGENT_ENDPOINT", "WOLFDESK_AGENT_COOKIE_VALUE")
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            raise ConfigurationError(
                f"Set {', '.join(missing)} in {PROJECT_ROOT / '.env'} or export them before starting the broker."
            )
        self.headers = {"APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
                        "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"]}
        self.wolf = os.environ["WOLFDESK_AGENT_ENDPOINT"].rstrip("/")
        if self.wolf == "https://wolfdesk.app/agent":
            self.wolf = "https://www.wolfdesk.app/agent"
        if urlsplit(self.wolf).scheme != "https":
            raise ValueError("Wolfdesk requires HTTPS")
        cookie = os.getenv("WOLFDESK_AGENT_COOKIE_NAME", "wolfdesk_agent_session")
        self.cookie = {"Cookie": cookie + "=" + os.environ["WOLFDESK_AGENT_COOKIE_VALUE"]}
        self.newsletter_day = None
        self.newsletter_retry_at = 0
        self.newsletter_picks = []
        self.newsletter_status = ""
        self.newsletter_file = Path(os.getenv("BROKER_STATE_DIR", PROJECT_ROOT / "state")) / "options-newsletter.json"
        self.local_newsletter_job = None
        self.local_newsletter_retry_at = 0

    def call(self, url, headers, method="GET", payload=None, *, timeout=45):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(url, data=data, headers={**headers, "User-Agent": "wolfdesk-options-broker/1.0", "Content-Type": "application/json"}, method=method)
        with build_opener(NoRedirect()).open(req, timeout=timeout) as res:
            body = res.read()
            return json.loads(body) if body else None

    def research(self, path, *, timeout=45):
        packet = self.call(self.wolf + "/" + path, self.cookie, timeout=timeout)
        if not isinstance(packet, dict) or packet.get("agent") != "wolfdesk-agent":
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
        return (packet.get("quotes") or {}).get(symbol)

    def stock_quote(self, root):
        packet = self.call(f"https://data.alpaca.markets/v2/stocks/{root}/quotes/latest?feed=iex", self.headers, timeout=8)
        return packet.get("quote")

    def daily_newsletter(self, session):
        day = session.isoformat()
        if self.newsletter_day != day:
            self.newsletter_day, self.newsletter_retry_at, self.newsletter_picks = day, 0, []
            self.newsletter_status = ""
        if monotonic() < self.newsletter_retry_at:
            return self.newsletter_picks, self.newsletter_status

        try:
            with self.newsletter_file.open() as f:
                local = json.load(f)
        except (OSError, ValueError):
            local = None
        if issue_matches(local, day):
            self.newsletter_picks = local["picks"]
        else:
            local = None
        try:
            data = self.research("report/top-options/10?" + urlencode({"horizon": "today", "asOf": day}), timeout=8)
            saved = data.get("analysis") or {}
            report = saved.get("result") if isinstance(saved, dict) else None
            if issue_matches(report, day):
                issue = {"asOf": day, "analysisHorizon": "today", "picks": report["picks"],
                         "generatedAt": saved.get("generatedAt"), "origin": "hosted Wolfdesk agent"}
                if local and isinstance(local.get("generatedAt"), str) and isinstance(issue["generatedAt"], str):
                    try:
                        if stamp(local["generatedAt"]) > stamp(issue["generatedAt"]):
                            issue = local
                    except ValueError:
                        pass  # A missing or malformed generation time leaves the hosted result authoritative.
                self.newsletter_picks, self.newsletter_status = issue["picks"], "ready"
                if issue != local:
                    try:
                        save_issue(self.newsletter_file, issue)
                    except OSError:
                        self.newsletter_status = "ready (could not save issue)"
                self.newsletter_retry_at = monotonic() + 300
                return self.newsletter_picks, self.newsletter_status
            status = "queued" if data.get("queued") else "current issue unavailable"
        except HTTPError as exc:
            status = f"HTTP {exc.code}"
        except (OSError, ValueError) as exc:
            status = type(exc).__name__
        local_app = os.getenv("BROKER_LOCAL_SIGNALBOT_DIR")
        if local_app and local is None and not self.newsletter_picks and status != "queued":
            if self.local_newsletter_job is None or self.local_newsletter_job.poll() is not None:
                if monotonic() >= self.local_newsletter_retry_at:
                    self.local_newsletter_retry_at = monotonic() + 900
                    self.local_newsletter_job = subprocess.Popen(
                        [sys.executable, "-m", "wolfdesk_broker.newsletter", local_app, str(self.newsletter_file.parent.resolve()), day],
                        cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True)
            if self.local_newsletter_job is not None and self.local_newsletter_job.poll() is None:
                status += " (local generation running)"
        self.newsletter_status = f"using saved issue ({status})" if self.newsletter_picks else status
        self.newsletter_retry_at = monotonic() + 60
        return self.newsletter_picks, self.newsletter_status

    @lru_cache(maxsize=1)
    def liquid_symbols(self, session):
        rows = self.research("data/screener?tier=tier1&sort=averageDollarVolume20&direction=desc&limit=40", timeout=8)["rows"]
        return tuple(r["symbol"] for r in rows)

    def data_pages(self, url, params):
        seen = set()
        while True:
            page = self.call(url + "?" + urlencode(params), self.headers, timeout=8)
            yield page
            token = page.get("next_page_token")
            if not token:
                return
            if token in seen:
                raise ValueError("Repeated market-data page token")
            seen.add(token)
            params = {**params, "page_token": token}

    def stock_bars(self, symbols, start, end):
        params = {"symbols": ",".join(symbols), "feed": "iex", "timeframe": "5Min", "adjustment": "split",
                  "start": start.isoformat(), "end": end.isoformat(), "limit": 10000}
        bars = {}
        for page in self.data_pages("https://data.alpaca.markets/v2/stocks/bars", params):
            for symbol, values in (page.get("bars") or {}).items():
                bars.setdefault(symbol, []).extend(values)
        return bars

    def option_chain(self, root, bias, spot, day, cfg):
        params = {"feed": "indicative", "type": bias, "limit": 1000,
                  "expiration_date_gte": day + timedelta(days=cfg["min_dte"]),
                  "expiration_date_lte": day + timedelta(days=cfg["max_dte"]),
                  "strike_price_gte": f"{spot * 0.97:.2f}", "strike_price_lte": f"{spot * 1.03:.2f}"}
        chain = {}
        for page in self.data_pages(DATA + "snapshots/" + root, params):
            chain.update(page.get("snapshots") or {})
        return chain
