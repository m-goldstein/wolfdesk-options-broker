"""Authenticated Wolfdesk research and Alpaca paper HTTP requests."""
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import ConfigurationError, PROJECT_ROOT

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

    def call(self, url, headers, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(url, data=data, headers={**headers, "User-Agent": "wolfdesk-options-broker/1.0", "Content-Type": "application/json"}, method=method)
        with build_opener(NoRedirect()).open(req, timeout=45) as res:
            body = res.read()
            return json.loads(body) if body else None

    def research(self, path):
        packet = self.call(self.wolf + "/" + path, self.cookie)
        if packet.get("agent") != "wolfdesk-agent":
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
        return packet["quotes"].get(symbol)
