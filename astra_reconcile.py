"""Layer 6b: compares Astra's database with what Bybit actually holds.
Spot trading has no 'positions' or 'trading stop' endpoints (those are for futures), so for spot
the exchange-side truth is: wallet balances, open orders and the execution history."""
from astra_db import get_state
from astra_exchange import ExchangeError
from astra_risk import open_risk

STOPS = ("USDT", "USDC", "USD")


class Issue:
    def __init__(self, level, text):
        self.level, self.text = level, text      # level: CRITICAL | WARNING

    def __repr__(self):
        return "%s: %s" % (self.level, self.text)


def reconcile(conn, client, environment, symbols, prices):
    """Returns (issues, checked) where checked is a short summary of what was compared."""
    issues = []
    db_open = conn.execute("SELECT * FROM trades WHERE status='open' AND environment=?", (environment,)).fetchall()

    # protection sanity (Astra watches stops itself): every open trade must have a usable stop and target
    for t in db_open:
        if not (t["stop_loss"] and t["take_profit"] and t["entry_price"] > t["stop_loss"] and t["take_profit"] > t["entry_price"]):
            issues.append(Issue("CRITICAL", "%s has an invalid stop or target in the database" % t["symbol"]))
        price = prices.get(t["symbol"])
        if price is not None and price <= t["stop_loss"]:
            issues.append(Issue("CRITICAL", "%s price %.6g is already below its stop %.6g but the trade is still open"
                                % (t["symbol"], price, t["stop_loss"])))

    wallet = client.wallet_balances()
    tracked = {}
    for t in db_open:
        base = t["symbol"].split("/")[0]
        tracked[base] = tracked.get(base, 0.0) + t["qty"]
        if wallet.get(base, 0.0) < t["qty"] * 0.98:
            issues.append(Issue("CRITICAL", "database says %s %.6g is open but the Bybit wallet holds only %.6g"
                                % (base, t["qty"], wallet.get(base, 0.0))))

    for sym in symbols:
        base = sym.split("/")[0]
        extra = wallet.get(base, 0.0) - tracked.get(base, 0.0) * 1.02
        value = extra * prices.get(sym, 0.0)
        if value > 5.0:
            issues.append(Issue("WARNING", "wallet holds about $%.0f of %s that Astra is not tracking" % (value, base)))

    known_orders = set()
    for r in conn.execute("SELECT entry_order_id, exit_order_id FROM trades WHERE environment=?", (environment,)):
        known_orders.update(x for x in (r["entry_order_id"], r["exit_order_id"]) if x)
    since = int(float(get_state(conn, "reconcile_since", "0") or 0))
    for sym in symbols:
        for o in client.open_orders(sym):
            issues.append(Issue("WARNING", "unexpected open %s order on %s (%s)" % (o["side"], sym, o["status"])))
        for e in client.recent_executions(sym):
            if e.get("time", 0) < since:
                continue          # placed before order ids were recorded (older Astra version)
            if e["link"].startswith("astra-") and e["orderId"] not in known_orders:
                issues.append(Issue("CRITICAL", "Bybit shows an Astra %s order on %s that is not in the database"
                                    % (e["side"], sym)))
    checked = "%d open trades, wallet, open orders and 24h executions on %d coins; open risk $%.2f" % (
        len(db_open), len(symbols), open_risk(conn, environment))
    return dedupe(issues), checked


def dedupe(issues):
    seen, out = set(), []
    for i in issues:
        if i.text not in seen:
            seen.add(i.text)
            out.append(i)
    return out
