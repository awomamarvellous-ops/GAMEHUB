"""Layer 6: execution. SimBroker = Astra's own simulation. DemoBroker = Bybit demo account.
Both expose the same methods, so strategies and risk rules never know which one is in use."""
import logging
import time
from decimal import Decimal

from astra_db import get_state, set_state
from astra_exchange import BybitAPIError, ExchangeError, new_link_id

log = logging.getLogger("astra")

START_CASH = 10000.0
FEE = 0.001
SLIP = 0.0005


class FillUncertain(ExchangeError):
    """An order may have reached the exchange but we could not confirm it. Needs a human look."""


def floor_to_step(value, step):
    d, s = Decimal(str(value)), Decimal(str(step))
    return (d // s) * s if s > 0 else d


def fmt_decimal(d):
    return format(d.normalize(), "f")


class BrokerBase:
    environment = "base"

    def __init__(self, conn, strategy_version):
        self.conn = conn
        self.version = strategy_version
        self.last_error = ""

    def _insert_trade(self, signal, signal_id, qty, entry_price, fee, order_id=None):
        cur = self.conn.execute(
            "INSERT INTO trades(signal_id, symbol, environment, strategy_version, strategy, side, qty, "
            "entry_price, stop_loss, take_profit, expected_entry, fees, slippage, entry_order_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (signal_id, signal.symbol, self.environment, self.version,
             getattr(signal, "strategy", "trend_momentum"), "buy", qty, entry_price,
             signal.stop_loss, signal.take_profit, signal.entry, fee, (entry_price - signal.entry) * qty, order_id))
        self.conn.commit()
        return cur.lastrowid

    def _finalize_close(self, t, fill, fee_close, reason, proceeds=None, order_id=None):
        qty = t["qty"]
        proceeds = fill * qty if proceeds is None else proceeds
        total_fees = t["fees"] + fee_close
        pnl = proceeds - fee_close - (t["entry_price"] * qty + t["fees"])
        risk_amount = qty * (t["entry_price"] - t["stop_loss"])
        r_mult = pnl / risk_amount if risk_amount > 0 else 0.0
        self.conn.execute(
            "UPDATE trades SET exit_price=?, closed_at=datetime('now'), exit_reason=?, fees=?, pnl=?, "
            "r_multiple=?, status='closed', exit_order_id=? WHERE id=?",
            (fill, reason, total_fees, pnl, r_mult, order_id, t["id"]))
        self.conn.commit()
        return pnl

    def open_trades(self):
        return self.conn.execute(
            "SELECT * FROM trades WHERE status='open' AND environment=?", (self.environment,)).fetchall()

    def check_exits(self, symbol, candle):
        """Close trades whose stop or target was touched. If both touched, assume the stop hit first."""
        closed = []
        for t in [r for r in self.open_trades() if r["symbol"] == symbol]:
            if candle["low"] <= t["stop_loss"]:
                closed.append((t["id"], self.close_trade(t["id"], t["stop_loss"], "stop_loss"), "stop_loss"))
            elif candle["high"] >= t["take_profit"]:
                closed.append((t["id"], self.close_trade(t["id"], t["take_profit"], "take_profit"), "take_profit"))
        return closed


class SimBroker(BrokerBase):
    environment = "simulation"
    label = "simulation on live prices"

    def __init__(self, conn, strategy_version):
        super().__init__(conn, strategy_version)
        if get_state(conn, "sim_cash") is None:
            set_state(conn, "sim_cash", repr(START_CASH))

    def start_equity(self):
        return START_CASH

    def cash(self):
        return float(get_state(self.conn, "sim_cash"))

    def _set_cash(self, value):
        set_state(self.conn, "sim_cash", repr(value))

    def open_position(self, signal, qty, signal_id=None):
        if qty <= 0:
            self.last_error = "position size is zero"
            return None
        fill = signal.entry * (1 + SLIP)
        fee = fill * qty * FEE
        cost = fill * qty + fee
        if cost > self.cash():
            self.last_error = "not enough cash"
            return None
        tid = self._insert_trade(signal, signal_id, qty, fill, fee)
        self._set_cash(self.cash() - cost)
        return tid

    def close_trade(self, trade_id, price, reason):
        t = self.conn.execute(
            "SELECT * FROM trades WHERE id=? AND status='open' AND environment=?",
            (trade_id, self.environment)).fetchone()
        if t is None:
            return None
        fill = price if reason == "take_profit" else price * (1 - SLIP)
        fee = fill * t["qty"] * FEE
        pnl = self._finalize_close(t, fill, fee, reason)
        self._set_cash(self.cash() + fill * t["qty"] - fee)
        return pnl

    def equity(self, prices):
        total = self.cash()
        for t in self.open_trades():
            total += t["qty"] * prices.get(t["symbol"], t["entry_price"])
        return total


class DemoBroker(BrokerBase):
    environment = "exchange_demo"
    label = "Bybit demo account"

    def __init__(self, conn, strategy_version, client, sleep=time.sleep, guard=None):
        super().__init__(conn, strategy_version)
        self.client = client
        self.sleep = sleep
        self.guard = guard
        if get_state(conn, "demo_start_equity") is None:
            try:
                set_state(conn, "demo_start_equity", repr(client.total_equity()))
            except ExchangeError as exc:
                log.warning("Could not read starting demo equity yet: %s", exc)

    def start_equity(self):
        """Balance the demo account started with. An empty account (0) is not a usable baseline,
        so the first time funds are present, that balance becomes the baseline."""
        value = get_state(self.conn, "demo_start_equity")
        if value is None or float(value) <= 0:
            try:
                current = self.client.total_equity()
            except ExchangeError:
                return float(value) if value is not None and float(value) > 0 else START_CASH
            if current > 0:
                set_state(self.conn, "demo_start_equity", repr(current))
                return current
            return START_CASH
        return float(value)

    def cash(self):
        return self.client.coin_balance("USDT")

    def equity(self, prices):
        try:
            return self.client.total_equity()
        except ExchangeError:
            total = 0.0
            for t in self.open_trades():
                total += t["qty"] * prices.get(t["symbol"], t["entry_price"])
            return total

    def _place_and_confirm(self, symbol, side, qty_str):
        """Place a market order and wait for its fills. Returns (order_id, executions)."""
        link = new_link_id()
        try:
            order_id = self.client.market_order(symbol, side, qty_str, link)
        except BybitAPIError:
            raise
        except ExchangeError as exc:  # network trouble: did the order go through?
            try:
                order_id = self.client.find_order(symbol, link)
            except ExchangeError:
                raise FillUncertain("order may have been placed but could not be checked: %s" % exc)
            if order_id is None:
                raise ExchangeError("order not placed: %s" % exc)
        for _ in range(12):
            try:
                execs = self.client.executions(symbol, order_id)
            except ExchangeError:
                execs = []
            if execs:
                return order_id, execs
            self.sleep(0.8)
        raise FillUncertain("order %s placed but no fill was confirmed" % order_id)

    def open_position(self, signal, qty, signal_id=None):
        base, quote = signal.symbol.split("/")
        if self.guard is not None:
            ok, why = self.guard.can_open()
            if not ok:
                self.last_error = why
                return None
        try:
            rules = self.client.instrument_rules(signal.symbol)
            q = floor_to_step(qty, rules["step"])
            if float(q) < rules["min_qty"] or float(q) * signal.entry < rules["min_amt"]:
                self.last_error = "order below the exchange minimum size"
                return None
            order_id, execs = self._place_and_confirm(signal.symbol, "Buy", fmt_decimal(q))
        except FillUncertain:
            raise
        except ExchangeError as exc:
            self.last_error = str(exc)
            return None
        got = sum(e["qty"] for e in execs)
        avg = sum(e["qty"] * e["price"] for e in execs) / got
        fee_base = sum(e["fee"] for e in execs if e["fee_coin"] == base)
        fee_quote = sum(e["fee"] for e in execs if e["fee_coin"] != base)
        net_qty = got - fee_base
        return self._insert_trade(signal, signal_id, net_qty, avg, fee_base * avg + fee_quote, order_id)

    def close_trade(self, trade_id, price, reason):
        t = self.conn.execute(
            "SELECT * FROM trades WHERE id=? AND status='open' AND environment=?",
            (trade_id, self.environment)).fetchone()
        if t is None:
            return None
        base, quote = t["symbol"].split("/")
        if self.guard is not None:
            ok, why = self.guard.can_close()
            if not ok:
                raise ExchangeError(why)
        rules = self.client.instrument_rules(t["symbol"])
        q = floor_to_step(t["qty"], rules["step"])
        if float(q) < rules["min_qty"]:
            raise ExchangeError("remaining %s amount is below the exchange minimum; close it in the Bybit app" % base)
        order_id, execs = self._place_and_confirm(t["symbol"], "Sell", fmt_decimal(q))
        sold = sum(e["qty"] for e in execs)
        avg = sum(e["qty"] * e["price"] for e in execs) / sold
        fee = sum(e["fee"] for e in execs if e["fee_coin"] != base) + \
            sum(e["fee"] for e in execs if e["fee_coin"] == base) * avg
        return self._finalize_close(t, avg, fee, reason, proceeds=sold * avg, order_id=order_id)
