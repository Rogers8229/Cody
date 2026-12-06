"""Brokers. Paper only. Every order the Engine sends carries a client_order_id starting MEME-, and the Engine
only ever touches orders it recorded itself. There is no account-wide cancel, no close-all, no transfer call.

- AlpacaPaper: Alpaca Trading API on paper-api.alpaca.markets (UNTESTED from the build sandbox: host blocked).
- Virtual: fills at a LIVE quote for our exact size (order book walk for Lane A, Jupiter for Lane B).
  Used for Lane B paper/shadow, and for Lane A when crypto is not enabled on the Alpaca paper account.
- Fake: in-memory venue for tests and simulations, with scripted partial fills.
"""
from __future__ import annotations

import urllib.parse

from . import net, keys

PAPER_BASE = "https://paper-api.alpaca.markets"
TAG = "MEME-"


class BrokerError(RuntimeError):
    pass


def _check_cid(cid: str) -> None:
    if not cid.startswith(TAG):
        raise BrokerError(f"refused: client_order_id must start with {TAG}")


class AlpacaPaper:
    mode = "alpaca"

    def _h(self):
        kid, sec = keys.get("ALPACA_PAPER_KEY_ID"), keys.get("ALPACA_PAPER_SECRET_KEY")
        if not kid or not sec:
            raise net.AuthError("Alpaca paper keys missing")
        return {"APCA-API-KEY-ID": kid, "APCA-API-SECRET-KEY": sec}

    def _req(self, method, path, body=None):
        r = net.request(method, PAPER_BASE + path, headers=self._h(), json_body=body, retry=(method == "GET"))
        if r.status >= 400:
            raise BrokerError(f"alpaca {method} {path.split('?')[0]} -> HTTP {r.status}: {r.body[:200]!r}")
        return r.json() if r.body else {}

    def account(self):
        return self._req("GET", "/v2/account")

    def crypto_assets(self):
        return self._req("GET", "/v2/assets?" + urllib.parse.urlencode({"asset_class": "crypto", "status": "active"}))

    def _submit(self, body):
        _check_cid(body["client_order_id"])
        o = self._req("POST", "/v2/orders", body)
        return o["id"]

    def place_limit_buy(self, cid, symbol, qty, limit):
        return self._submit({"symbol": symbol, "qty": f"{qty:.9g}", "side": "buy", "type": "limit",
                             "time_in_force": "gtc", "limit_price": f"{limit:.9g}", "client_order_id": cid})

    def place_stop_limit_sell(self, cid, symbol, qty, stop, limit):
        return self._submit({"symbol": symbol, "qty": f"{qty:.9g}", "side": "sell", "type": "stop_limit",
                             "time_in_force": "gtc", "stop_price": f"{stop:.9g}", "limit_price": f"{limit:.9g}",
                             "client_order_id": cid})

    def market_sell(self, cid, symbol, qty):
        return self._submit({"symbol": symbol, "qty": f"{qty:.9g}", "side": "sell", "type": "market",
                             "time_in_force": "gtc", "client_order_id": cid})

    def status(self, venue_id):
        o = self._req("GET", f"/v2/orders/{urllib.parse.quote(venue_id)}")
        return {"status": o.get("status"), "filled_qty": float(o.get("filled_qty") or 0),
                "avg_price": float(o["filled_avg_price"]) if o.get("filled_avg_price") else None,
                "client_order_id": o.get("client_order_id")}

    def cancel(self, venue_id):
        r = net.request("DELETE", PAPER_BASE + f"/v2/orders/{urllib.parse.quote(venue_id)}", headers=self._h(),
                        retry=False)
        if r.status not in (200, 204, 404, 422):
            raise BrokerError(f"cancel HTTP {r.status}")

    def position_qty(self, symbol):
        """Venue position for one symbol (crypto positions use the symbol without '/', e.g. DOGEUSD: UNTESTED)."""
        r = net.request("GET", PAPER_BASE + f"/v2/positions/{symbol.replace('/', '')}", headers=self._h())
        if r.status == 404:
            return 0.0
        if r.status != 200:
            raise BrokerError(f"position HTTP {r.status}")
        return float(r.json().get("qty") or 0)


class Fake:
    """Scripted venue. `fills` maps client_order_id -> list of (qty, price) applied one per status() call."""
    mode = "fake"

    def __init__(self, price_fn=None, auto_fill_limits=False, partial_first=0.6):
        self.price_fn = price_fn            # market orders fill at price_fn(symbol)
        self.auto = auto_fill_limits        # limit buys fill (in two parts) when price <= limit
        self.partial_first = partial_first
        self.orders: dict[str, dict] = {}
        self.fills: dict[str, list] = {}
        self.reject: set[str] = set()
        self.positions: dict[str, float] = {}
        self.calls: list[tuple] = []
        self._n = 0

    def _new(self, cid, symbol, side, type_, qty, price=None, stop=None):
        _check_cid(cid)
        self.calls.append(("place", cid, symbol, side, type_, qty))
        if cid in self.reject:
            raise BrokerError("venue rejected")
        if any(o["cid"] == cid for o in self.orders.values()):
            raise BrokerError("duplicate client_order_id")
        self._n += 1
        vid = f"V{self._n}"
        self.orders[vid] = {"cid": cid, "symbol": symbol, "side": side, "type": type_, "qty": qty, "price": price,
                            "stop": stop, "filled": 0.0, "cost": 0.0, "status": "new"}
        if type_ == "market":
            px = price or (self.price_fn(symbol) if self.price_fn else 0.0)
            self.fills.setdefault(cid, [(qty, px)])
        elif type_ == "limit" and self.auto and cid not in self.fills:
            mkt = self.price_fn(symbol) if self.price_fn else price
            if mkt is not None and mkt <= price:
                q1 = qty * self.partial_first
                self.fills[cid] = [(q1, price), (qty - q1, price)]
        return vid

    def place_limit_buy(self, cid, symbol, qty, limit):
        return self._new(cid, symbol, "buy", "limit", qty, limit)

    def place_stop_limit_sell(self, cid, symbol, qty, stop, limit):
        return self._new(cid, symbol, "sell", "stop_limit", qty, limit, stop)

    def market_sell(self, cid, symbol, qty, price_hint=None):
        return self._new(cid, symbol, "sell", "market", qty, price_hint)

    def status(self, vid):
        o = self.orders[vid]
        q = self.fills.get(o["cid"], [])
        if q and o["status"] not in ("canceled", "filled"):
            qty, px = q.pop(0)
            qty = min(qty, o["qty"] - o["filled"])
            o["filled"] += qty
            o["cost"] += qty * px
            sgn = 1 if o["side"] == "buy" else -1
            self.positions[o["symbol"]] = self.positions.get(o["symbol"], 0.0) + sgn * qty
            o["status"] = "filled" if o["filled"] >= o["qty"] - 1e-12 else "partially_filled"
        return {"status": o["status"], "filled_qty": o["filled"],
                "avg_price": (o["cost"] / o["filled"]) if o["filled"] else None, "client_order_id": o["cid"]}

    def cancel(self, vid):
        self.calls.append(("cancel", self.orders[vid]["cid"]))
        if self.orders[vid]["status"] != "filled":
            self.orders[vid]["status"] = "canceled"

    def position_qty(self, symbol):
        return self.positions.get(symbol, 0.0)


_FAKE: Fake | None = None


def set_fake(f: Fake | None) -> None:
    global _FAKE
    _FAKE = f


def lane_a_broker():
    """Which venue Lane A uses: the fake in tests, Alpaca paper when doctor confirmed crypto is enabled, else virtual."""
    from . import db
    if _FAKE is not None:
        return _FAKE
    if db.get_state("laneA_broker") == "alpaca":
        return AlpacaPaper()
    return None  # None = virtual fills at live quotes (engine.execution handles it)
