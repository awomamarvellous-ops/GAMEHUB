"""Layer 4a: Bybit DEMO account client. The base URL is fixed to Bybit's demo server."""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEMO_URL = "https://api-demo.bybit.com"
INTERVALS = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "D"}


class ExchangeError(Exception):
    """Network problem or unexpected reply."""


class BybitAPIError(ExchangeError):
    """Bybit answered and explicitly refused (retCode != 0)."""

    def __init__(self, code, msg):
        super().__init__("Bybit error %s: %s" % (code, msg))
        self.code = code


def to_bybit_symbol(symbol):
    return symbol.replace("/", "").upper()


class DemoClient:
    """Signed requests to api-demo.bybit.com. Cannot reach the live exchange by construction."""

    def __init__(self, api_key, api_secret, timeout=12):
        if not api_key or not api_secret:
            raise ValueError("Demo API key and secret are required")
        self.api_key, self.api_secret, self.timeout = api_key, api_secret, timeout
        self.base = DEMO_URL

    # ----- low level -----
    def _request(self, method, path, params=None, body=None, signed=True):
        query = urllib.parse.urlencode(params) if params else ""
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json"}
        if signed:
            ts, recv = str(int(time.time() * 1000)), "5000"
            to_sign = ts + self.api_key + recv + (payload if method == "POST" else query)
            sig = hmac.new(self.api_secret.encode(), to_sign.encode(), hashlib.sha256).hexdigest()
            headers.update({"X-BAPI-API-KEY": self.api_key, "X-BAPI-TIMESTAMP": ts,
                            "X-BAPI-RECV-WINDOW": recv, "X-BAPI-SIGN": sig})
        url = self.base + path + ("?" + query if query else "")
        req = urllib.request.Request(url, data=payload.encode() if method == "POST" else None,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raise ExchangeError("HTTP %s: %s" % (exc.code, exc.read().decode()[:150]))
        except Exception as exc:
            raise ExchangeError("Network error: %s" % str(getattr(exc, "reason", exc))[:100])
        if data.get("retCode") != 0:
            raise BybitAPIError(data.get("retCode"), data.get("retMsg"))
        return data.get("result", {})

    # ----- account -----
    def _wallet(self):
        res = self._request("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        if not res.get("list"):
            raise ExchangeError("empty wallet reply")
        return res["list"][0]

    def total_equity(self):
        return float(self._wallet().get("totalEquity") or 0)

    def coin_balance(self, coin):
        for c in self._wallet().get("coin", []):
            if c.get("coin") == coin:
                return max(float(c.get("walletBalance") or 0) - float(c.get("locked") or 0), 0.0)
        return 0.0

    def api_key_info(self):
        return self._request("GET", "/v5/user/query-api")

    def wallet_balances(self):
        return {c["coin"]: float(c.get("walletBalance") or 0) for c in self._wallet().get("coin", [])}

    def open_orders(self, symbol):
        res = self._request("GET", "/v5/order/realtime", {"category": "spot", "symbol": to_bybit_symbol(symbol), "limit": 50})
        return [{"orderId": o.get("orderId"), "link": o.get("orderLinkId", ""), "side": o.get("side"),
                 "status": o.get("orderStatus")} for o in res.get("list", [])]

    def recent_executions(self, symbol, hours=24):
        start = int((time.time() - hours * 3600) * 1000)
        res = self._request("GET", "/v5/execution/list", {"category": "spot", "symbol": to_bybit_symbol(symbol),
                                                          "startTime": start, "limit": 100})
        return [{"orderId": e.get("orderId"), "link": e.get("orderLinkId", ""), "side": e.get("side"),
                 "qty": float(e.get("execQty") or 0), "time": int(e.get("execTime") or 0)} for e in res.get("list", [])]

    def apply_funds(self, coin, amount):
        return self._request("POST", "/v5/account/demo-apply-money",
                             body={"adjustType": 0, "utaDemoApplyMoney": [{"coin": coin, "amountStr": str(amount)}]})

    # ----- market rules -----
    def instrument_rules(self, symbol):
        res = self._request("GET", "/v5/market/instruments-info",
                            {"category": "spot", "symbol": to_bybit_symbol(symbol)}, signed=False)
        if not res.get("list"):
            raise ExchangeError("unknown symbol %s" % symbol)
        lot = res["list"][0].get("lotSizeFilter", {})
        return {"step": lot.get("basePrecision", "0.000001"),
                "min_qty": float(lot.get("minOrderQty") or 0),
                "min_amt": float(lot.get("minOrderAmt") or 0)}

    # ----- orders -----
    def market_order(self, symbol, side, qty_str, link_id):
        res = self._request("POST", "/v5/order/create", body={
            "category": "spot", "symbol": to_bybit_symbol(symbol), "side": side,
            "orderType": "Market", "qty": qty_str, "marketUnit": "baseCoin", "orderLinkId": link_id})
        return res["orderId"]

    def find_order(self, symbol, link_id):
        res = self._request("GET", "/v5/order/realtime", {
            "category": "spot", "symbol": to_bybit_symbol(symbol), "orderLinkId": link_id})
        rows = res.get("list", [])
        return rows[0]["orderId"] if rows else None

    def executions(self, symbol, order_id):
        res = self._request("GET", "/v5/execution/list", {
            "category": "spot", "symbol": to_bybit_symbol(symbol), "orderId": order_id})
        out, seen = [], set()
        for e in res.get("list", []):
            key = e.get("execId")
            if key in seen:
                continue
            seen.add(key)
            out.append({"qty": float(e["execQty"]), "price": float(e["execPrice"]),
                        "fee": float(e.get("execFee") or 0), "fee_coin": e.get("feeCurrency", "")})
        return out


def new_link_id():
    return "astra-" + uuid.uuid4().hex[:20]
