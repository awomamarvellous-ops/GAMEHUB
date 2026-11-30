"""Offline test suite. Run: python -m unittest -v test_astra   (no internet or keys needed)."""
import os
import random
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace

import astra_backup
import astra_indicators as ind
import astra_market
from astra_bot import Bot
from astra_brokers import DemoBroker, FillUncertain, SimBroker, floor_to_step, fmt_decimal
from astra_config import ConfigError, load_settings
from astra_db import connect, get_state, set_state
from astra_exchange import BybitAPIError, ExchangeError
from astra_guard import AccountGuard
from astra_reconcile import reconcile
from astra_stats import format_stats, strategy_stats
from astra_risk import can_open, position_size
from astra_safety import is_owner, validate_safety
from astra_strategies import STRATEGIES, Signal

OWNER = 6218630803


def candle(i, o, c, v, spread=0.002):
    return {"time": i, "open": o, "high": max(o, c) * (1 + spread), "low": min(o, c) * (1 - spread),
            "close": c, "volume": v}


def agg4(c1):
    return [{"time": i, "open": c1[i * 4]["open"], "high": max(x["high"] for x in c1[i * 4:i * 4 + 4]),
             "low": min(x["low"] for x in c1[i * 4:i * 4 + 4]), "close": c1[i * 4 + 3]["close"],
             "volume": sum(x["volume"] for x in c1[i * 4:i * 4 + 4])} for i in range(len(c1) // 4)]


def breakout_candles():
    rnd, c1, p = random.Random(1), [], 100.0
    for i in range(259):
        o = p
        p *= 1 + 0.0008 + rnd.uniform(-0.002, 0.002)
        c1.append(candle(i, o, p, 1000))
    o = p
    p *= 1.02
    c1.append(candle(259, o, p, 3000))
    return c1


class FakeAPI:
    def __init__(self):
        self.sent, self.docs, self.pinned = [], [], None
        self.calls = []

    def call(self, method, http_timeout=15, **p):
        self.calls.append(method)
        if method == "sendMessage":
            self.sent.append(p["text"])
        if method == "getChat":
            return {"pinned_message": self.pinned} if self.pinned else {}
        if method == "pinChatMessage":
            self.pinned = self.docs[-1]
        return {}

    def send_document(self, chat_id, filename, content, caption=""):
        msg = {"message_id": len(self.docs) + 100, "document": {"file_id": "f%d" % len(self.docs)}, "_bytes": content}
        self.docs.append(msg)
        return msg

    def download_file(self, file_id):
        return next(d["_bytes"] for d in self.docs if d["document"]["file_id"] == file_id)


class FakeMarket:
    def __init__(self, c1):
        self.c1, self.c4 = c1, agg4(c1)

    def get_price(self, symbol):
        return self.c1[-1]["close"]

    def get_candles(self, symbol, timeframe="1h", limit=200):
        base = {"1h": self.c1, "4h": self.c4}.get(timeframe, self.c1[-4:])
        return base + [base[-1]]          # last candle plays the role of the unfinished one


class FakeBackup:
    enabled, last_ok, last_error = True, None, ""

    def __init__(self):
        self.reasons = []

    def due(self, every=0):
        return False

    def backup(self, conn, reason=""):
        self.reasons.append(reason)
        return True


class FakeDemoClient:
    def __init__(self, fail_fill=False, reject=False):
        self.orders, self.fail_fill, self.reject = [], fail_fill, reject
        self.price = 100.0
        self.holdings = {}
        self.history = []              # executions Bybit "remembers"
        self.extra_open_orders = []
        self.key = {"readOnly": 0, "uta": 1, "userID": 777001,
                    "permissions": {"Spot": ["SpotTrade"], "Wallet": ["AccountTransfer"]}}
        self.unreachable = False

    def apply_funds(self, coin, amount):
        return {}

    def api_key_info(self):
        if self.unreachable:
            raise ExchangeError("Network error: timed out")
        return dict(self.key)

    def wallet_balances(self):
        return dict(self.holdings, USDT=50000.0)

    def open_orders(self, symbol):
        return [o for o in self.extra_open_orders if o["symbol"] == symbol]

    def recent_executions(self, symbol, hours=24):
        return [e for e in self.history if e["symbol"] == symbol]

    def total_equity(self):
        return 50000.0

    def coin_balance(self, coin):
        return 50000.0

    def instrument_rules(self, symbol):
        return {"step": "0.001", "min_qty": 0.001, "min_amt": 1.0}

    def market_order(self, symbol, side, qty, link):
        if self.reject:
            raise BybitAPIError(170131, "Insufficient balance")
        self.orders.append((side, qty, symbol, link))
        return "ord%d" % len(self.orders)

    def find_order(self, symbol, link):
        return None

    def executions(self, symbol, order_id):
        if self.fail_fill:
            return []
        if order_id in [h["orderId"] for h in self.history]:
            return []
        side, qty, sym, link = self.orders[-1]
        q = float(qty)
        base = sym.split("/")[0]
        self.history.append({"orderId": order_id, "link": link, "side": side, "qty": q, "symbol": sym,
                             "time": int(time.time() * 1000) + 1})
        if side == "Buy":
            self.holdings[base] = self.holdings.get(base, 0.0) + q * 0.999
            return [{"qty": q, "price": self.price, "fee": q * 0.001, "fee_coin": base}]
        self.holdings[base] = self.holdings.get(base, 0.0) - q
        return [{"qty": q, "price": self.price, "fee": q * self.price * 0.001, "fee_coin": "USDT"}]


def make_bot(env="sim", market=None, minimum_score=75, client=None):
    s = load_settings(env={"TELEGRAM_BOT_TOKEN": "x"})
    s = replace(s, strategy=replace(s.strategy, minimum_score=minimum_score))
    conn = connect(":memory:")
    guard = None
    if env == "sim":
        broker = SimBroker(conn, "t")
    else:
        client = client or FakeDemoClient()
        guard = AccountGuard(conn, client)
        broker = DemoBroker(conn, "t", client, sleep=lambda x: None, guard=guard)
    api, backup = FakeAPI(), FakeBackup()
    bot = Bot(s, conn, api, market or FakeMarket(breakout_candles()), broker, backup, guard)
    return bot, api, conn, broker, backup


def send(bot, text, uid=OWNER):
    bot.handle_update({"update_id": 1, "message": {"from": {"id": uid}, "text": text}})


class ConfigAndSafety(unittest.TestCase):
    def test_defaults_load(self):
        s = load_settings(env={})
        validate_safety(s)
        self.assertEqual(s.exchange.market, "spot")
        self.assertTrue(is_owner(s, OWNER) and not is_owner(s, 1) and not is_owner(s, None))

    def test_env_overrides(self):
        s = load_settings(env={"ASTRA_ENV": "exchange_demo", "ASTRA_OWNER_ID": "42", "PORT": "10000"})
        self.assertEqual((s.exchange.environment, s.owner_id, s.port), ("exchange_demo", 42, 10000))

    def test_live_trading_is_refused(self):
        s = load_settings(env={})
        for bad in (replace(s, safety=replace(s.safety, allow_live_trading=True)),
                    replace(s, safety=replace(s.safety, allow_withdrawals=True)),
                    replace(s, safety=replace(s.safety, require_stop_loss=False)),
                    replace(s, exchange=replace(s.exchange, environment="live"))):
            with self.assertRaises(ConfigError):
                validate_safety(bad)


class Indicators(unittest.TestCase):
    def test_ema_rsi_atr_basics(self):
        closes = [float(i) for i in range(1, 60)]
        self.assertAlmostEqual(ind.ema(closes, 10)[-1], 54.5, places=3)
        self.assertEqual(ind.rsi(closes, 14)[-1], 100.0)
        self.assertIsNone(ind.ema(closes, 100)[-1])
        c = [candle(i, 100, 101, 10) for i in range(30)]
        self.assertIsNotNone(ind.atr(c, 14)[-1])


class Strategies(unittest.TestCase):
    def setUp(self):
        self.cfg = load_settings(env={}).strategy

    def test_breakout_fires(self):
        c1 = breakout_candles()
        r = STRATEGIES["breakout"]("T/USDT", c1, agg4(c1), self.cfg)
        self.assertTrue(r.accepted, r.reject_reason)
        self.assertGreater(r.entry, r.stop_loss)
        self.assertAlmostEqual((r.take_profit - r.entry) / (r.entry - r.stop_loss), 2.0, places=6)

    def test_pullback_fires(self):
        rnd, c1, p = random.Random(1), [], 100.0
        for _ in range(247):
            o = p
            p *= 1 + 0.003 + rnd.uniform(-0.002, 0.002)
            c1.append(candle(len(c1), o, p, 1000))
        for _ in range(3):
            o = p
            p *= 1 - 0.012
            c1.append(candle(len(c1), o, p, 900))
        o = p
        p *= 1.008
        c1.append(candle(len(c1), o, p, 1100))
        r = STRATEGIES["pullback"]("T/USDT", c1, agg4(c1), self.cfg)
        self.assertTrue(r.accepted, r.reject_reason)

    def test_oversold_bounce_fires(self):
        rnd, c1, p = random.Random(2), [], 100.0
        for _ in range(232):
            o = p
            p *= 1 + rnd.uniform(-0.004, 0.0045)
            c1.append(candle(len(c1), o, p, 1000))
        for _ in range(8):
            o = p
            p *= 1 - 0.01
            c1.append(candle(len(c1), o, p, 1500))
        o = p
        p *= 1.02
        c1.append(candle(len(c1), o, p, 2500))
        r = STRATEGIES["oversold_bounce"]("T/USDT", c1, agg4(c1), self.cfg)
        self.assertTrue(r.accepted, r.reject_reason)

    def test_no_crash_on_random_data(self):
        for seed in range(30):
            rr, c1, p = random.Random(seed), [], 100.0
            for i in range(250):
                o = p
                p *= 1 + rr.uniform(-0.02, 0.02)
                c1.append(candle(i, o, p, 500 + rr.uniform(0, 1500)))
            for fn in STRATEGIES.values():
                self.assertIsInstance(fn("T/USDT", c1, agg4(c1), self.cfg), Signal)

    def test_short_history_rejected(self):
        c1 = breakout_candles()[:30]
        for fn in STRATEGIES.values():
            self.assertFalse(fn("T/USDT", c1, agg4(c1), self.cfg).accepted)


class RiskAndSim(unittest.TestCase):
    def test_position_size_risks_half_percent(self):
        qty = position_size(10000, 100.0, 97.0, 0.5)
        self.assertAlmostEqual(qty * 3.0, 50.0, places=6)

    def test_position_size_cap_and_bad_stop(self):
        self.assertAlmostEqual(position_size(10000, 100.0, 99.99, 0.5), 40.0, places=6)
        self.assertEqual(position_size(10000, 100.0, 101.0, 0.5), 0.0)

    def test_sim_trade_lifecycle_and_limits(self):
        s = load_settings(env={})
        conn = connect(":memory:")
        b = SimBroker(conn, "t")
        sig = Signal("X/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True, "", "breakout")
        qty = position_size(b.equity({}), 100.0, 97.0, 0.5)
        tid = b.open_position(sig, qty)
        self.assertIsNotNone(tid)
        ok, why = can_open(conn, s, 10000, "X/USDT", "simulation")
        self.assertFalse(ok)
        done = b.check_exits("X/USDT", {"low": 99, "high": 107})
        self.assertEqual(done[0][2], "take_profit")
        t = conn.execute("SELECT * FROM trades").fetchone()
        self.assertGreater(t["pnl"], 90)
        self.assertEqual(t["strategy"], "breakout")
        self.assertAlmostEqual(b.equity({}), 10000 + t["pnl"], places=4)

    def test_stop_wins_when_both_touched(self):
        conn = connect(":memory:")
        b = SimBroker(conn, "t")
        sig = Signal("X/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True)
        b.open_position(sig, 10)
        self.assertEqual(b.check_exits("X/USDT", {"low": 90, "high": 120})[0][2], "stop_loss")
        self.assertLess(conn.execute("SELECT pnl FROM trades").fetchone()[0], 0)

    def test_daily_loss_limit_blocks(self):
        s = load_settings(env={})
        conn = connect(":memory:")
        b = SimBroker(conn, "t")
        sig = Signal("X/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True)
        b.open_position(sig, 80)
        b.check_exits("X/USDT", {"low": 90, "high": 100})
        ok, why = can_open(conn, s, 10000, "Y/USDT", "simulation")
        self.assertFalse(ok)
        self.assertIn("daily loss", why)


class DemoBrokerTests(unittest.TestCase):
    def sig(self):
        return Signal("BTC/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True, "", "pullback")

    def test_rounding_helpers(self):
        self.assertEqual(fmt_decimal(floor_to_step(0.123456, "0.001")), "0.123")
        self.assertEqual(fmt_decimal(floor_to_step(150, "1")), "150")

    def test_open_and_close_round_trip(self):
        conn = connect(":memory:")
        client = FakeDemoClient()
        b = DemoBroker(conn, "t", client, sleep=lambda x: None)
        tid = b.open_position(self.sig(), 10.0)
        self.assertIsNotNone(tid)
        t = conn.execute("SELECT * FROM trades").fetchone()
        self.assertEqual(t["environment"], "exchange_demo")
        self.assertAlmostEqual(t["qty"], 10.0 - 0.01, places=6)      # buy fee is taken in the coin bought
        client.price = 106.0
        pnl = b.close_trade(tid, 106.0, "take_profit")
        self.assertGreater(pnl, 50)
        self.assertEqual(client.orders[1][0], "Sell")
        self.assertEqual(conn.execute("SELECT status FROM trades").fetchone()[0], "closed")

    def test_exchange_refusal_is_a_skip(self):
        b = DemoBroker(connect(":memory:"), "t", FakeDemoClient(reject=True), sleep=lambda x: None)
        self.assertIsNone(b.open_position(self.sig(), 10.0))
        self.assertIn("Insufficient", b.last_error)

    def test_below_minimum_size_is_a_skip(self):
        b = DemoBroker(connect(":memory:"), "t", FakeDemoClient(), sleep=lambda x: None)
        self.assertIsNone(b.open_position(self.sig(), 0.0001))

    def test_unconfirmed_fill_raises(self):
        b = DemoBroker(connect(":memory:"), "t", FakeDemoClient(fail_fill=True), sleep=lambda x: None)
        with self.assertRaises(FillUncertain):
            b.open_position(self.sig(), 10.0)

    def test_zero_starting_equity_is_replaced_by_first_funded_balance(self):
        conn = connect(":memory:")
        client = FakeDemoClient()
        client.total_equity = lambda: 0.0
        b = DemoBroker(conn, "t", client, sleep=lambda x: None)
        self.assertEqual(float(get_state(conn, "demo_start_equity")), 0.0)
        client.total_equity = lambda: 9991.10
        self.assertAlmostEqual(b.start_equity(), 9991.10)
        client.total_equity = lambda: 12000.0          # later changes must not move the baseline
        self.assertAlmostEqual(b.start_equity(), 9991.10)

    def test_demo_trades_are_invisible_to_sim_broker(self):
        conn = connect(":memory:")
        d = DemoBroker(conn, "t", FakeDemoClient(), sleep=lambda x: None)
        d.open_position(self.sig(), 10.0)
        s = SimBroker(conn, "t")
        self.assertEqual(s.open_trades(), [])
        self.assertIsNone(s.close_trade(1, 100.0, "manual"))


class BotTests(unittest.TestCase):
    def test_stranger_ignored(self):
        bot, api, *_ = make_bot()
        send(bot, "/status", uid=111)
        self.assertEqual(api.sent, [])

    def test_auto_opens_trade_and_backs_up(self):
        bot, api, conn, broker, backup = make_bot()
        send(bot, "/auto on")
        bot.tick()
        self.assertTrue(any(m.startswith("ORDER FILLED") for m in api.sent))
        self.assertIn("trade opened", backup.reasons)
        order = [m.split(":")[0] for m in api.sent if m.startswith("ORDER")]
        self.assertEqual(order[:2], ["ORDER SUBMITTED", "ORDER FILLED"])
        self.assertTrue(any("Stop-loss ARMED" in m for m in api.sent))
        send(bot, "/status")
        send(bot, "/positions")
        send(bot, "/strategies")
        send(bot, "/signals")
        send(bot, "/report")
        self.assertTrue(all(isinstance(m, str) and m for m in api.sent))

    def test_manual_mode_asks_then_approves(self):
        bot, api, conn, broker, _ = make_bot()
        send(bot, "/auto off")
        bot.tick()
        self.assertTrue(any(m.startswith("SIGNAL") for m in api.sent))
        sid = conn.execute("SELECT id FROM signals WHERE status='pending'").fetchone()[0]
        bot.handle_update({"update_id": 2, "callback_query": {"id": "1", "from": {"id": OWNER}, "data": "ok:%d" % sid}})
        self.assertEqual(len(broker.open_trades()), 1)

    def test_emergency_stop_blocks_new_trades(self):
        bot, api, conn, broker, _ = make_bot()
        send(bot, "/auto on")
        send(bot, "/stop")
        bot.tick()
        self.assertEqual(broker.open_trades(), [])
        send(bot, "/resume")
        self.assertFalse(bot.halted())

    def test_strategy_toggle_and_watchlist(self):
        bot, api, conn, *_ = make_bot()
        send(bot, "/strategy off breakout")
        self.assertEqual(get_state(conn, "strat_breakout"), "0")
        send(bot, "/watch add DOGE")
        self.assertIn("DOGE/USDT", bot.watchlist())
        send(bot, "/watch remove DOGE")
        self.assertNotIn("DOGE/USDT", bot.watchlist())

    def test_demo_mode_trade_and_fund(self):
        bot, api, conn, broker, backup = make_bot(env="demo")
        send(bot, "/auto on")
        bot.tick()
        self.assertGreaterEqual(len(broker.open_trades()), 2)
        self.assertLessEqual(len(broker.open_trades()), 4)      # capped by maximum_open_trades and combined risk
        send(bot, "/status")
        self.assertIn("Bybit demo account", api.sent[-1])
        self.assertIn("Realised", api.sent[-1])

    def test_testtrade_round_trip_is_kept_out_of_reports(self):
        bot, api, conn, broker, _ = make_bot(env="demo")
        send(bot, "/testtrade")
        self.assertIn("TEST OK", api.sent[-1])
        self.assertEqual(conn.execute("SELECT environment FROM trades").fetchone()[0], "demo_test")
        self.assertEqual(broker.open_trades(), [])
        send(bot, "/report")
        self.assertIn("no closed trades", api.sent[-1])

    def test_testtrade_refused_in_simulation(self):
        bot, api, *_ = make_bot()
        send(bot, "/testtrade")
        self.assertIn("only works in Bybit demo", api.sent[-1])

    def test_unconfirmed_fill_halts_trading(self):
        bot, api, conn, broker, _ = make_bot(env="demo", client=FakeDemoClient(fail_fill=True))
        send(bot, "/auto on")
        bot.tick()
        self.assertTrue(bot.halted())
        self.assertTrue(any("ALERT" in m for m in api.sent))

    def test_trade_closes_by_target_via_tick(self):
        market = FakeMarket(breakout_candles())
        bot, api, conn, broker, _ = make_bot(market=market)
        send(bot, "/auto on")
        bot.tick()
        t = broker.open_trades()[0]
        conn.execute("UPDATE trades SET opened_at='2020-01-01 00:00:00'")
        market.c1[-1]["close"] = t["take_profit"] * 1.01      # price jumps through the target
        bot.last_scan = 0
        bot.tick()
        self.assertEqual(broker.open_trades(), [])
        self.assertTrue(any("TRADE CLOSED" in m for m in api.sent))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.client = FakeDemoClient()
        self.guard = AccountGuard(self.conn, self.client)

    def test_good_demo_key_passes_and_pins_account(self):
        self.assertTrue(self.guard.verify())
        self.assertEqual(get_state(self.conn, "demo_account_uid"), "777001")
        self.assertEqual(self.guard.can_open(), (True, ""))

    def test_changed_account_is_refused_until_confirmed(self):
        self.guard.verify()
        self.client.key["userID"] = 999002
        self.assertFalse(self.guard.verify())
        self.assertEqual(self.guard.state, "mismatch")
        self.assertFalse(self.guard.can_open()[0])
        self.assertFalse(self.guard.can_close()[0])
        self.assertTrue(self.guard.accept_new_account())
        self.assertTrue(self.guard.can_open()[0])

    def test_unsafe_keys_are_refused(self):
        self.client.key["readOnly"] = 1
        self.assertFalse(self.guard.verify())
        self.client.key.update(readOnly=0, permissions={"Spot": ["SpotTrade"], "Wallet": ["Withdraw"]})
        self.assertFalse(self.guard.verify())
        self.assertIn("withdraw", self.guard.detail)
        self.client.key.update(permissions={"Spot": []})
        self.assertFalse(self.guard.verify())
        self.client.key.update(permissions={"Spot": ["SpotTrade"]}, uta=0)
        self.assertFalse(self.guard.verify())

    def test_unreachable_blocks_opening_but_not_closing(self):
        self.client.unreachable = True
        self.assertFalse(self.guard.verify())
        self.assertEqual(self.guard.state, "unreachable")
        self.assertFalse(self.guard.can_open()[0])
        self.assertTrue(self.guard.can_close()[0])

    def test_broker_places_no_order_when_unverified(self):
        self.client.key["readOnly"] = 1
        b = DemoBroker(self.conn, "t", self.client, sleep=lambda x: None, guard=self.guard)
        sig = Signal("BTC/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True)
        self.assertIsNone(b.open_position(sig, 10.0))
        self.assertEqual(self.client.orders, [])
        self.assertIn("not verified", b.last_error)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.bot, self.api, self.conn, self.broker, _ = make_bot(env="demo")
        self.client = self.broker.client
        sig = Signal("BTC/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True, "", "pullback")
        self.tid = self.broker.open_position(sig, 10.0)
        self.prices = {"BTC/USDT": 100.0}

    def run_rec(self):
        return reconcile(self.conn, self.client, "exchange_demo", ["BTC/USDT"], self.prices)[0]

    def test_clean_when_database_matches_exchange(self):
        self.assertEqual(self.run_rec(), [])

    def test_missing_holdings_is_critical(self):
        self.client.holdings["BTC"] = 0.0
        self.assertTrue(any(i.level == "CRITICAL" and "wallet holds only" in i.text for i in self.run_rec()))

    def test_untracked_holdings_is_a_warning(self):
        self.client.holdings["BTC"] += 5.0
        issues = self.run_rec()
        self.assertTrue(issues and all(i.level == "WARNING" for i in issues))

    def test_unknown_astra_order_is_critical(self):
        self.client.history.append({"orderId": "mystery", "link": "astra-xyz", "side": "Buy", "qty": 1.0, "symbol": "BTC/USDT",
                                    "time": int(time.time() * 1000) + 5})
        self.assertTrue(any(i.level == "CRITICAL" and "not in the database" in i.text for i in self.run_rec()))

    def test_astra_orders_from_before_the_upgrade_are_ignored(self):
        self.client.history.append({"orderId": "old", "link": "astra-old", "side": "Buy", "qty": 1.0, "symbol": "BTC/USDT", "time": 5})
        self.assertEqual(self.run_rec(), [])

    def test_manual_orders_not_made_by_astra_are_ignored(self):
        self.client.history.append({"orderId": "m", "link": "", "side": "Buy", "qty": 1.0, "symbol": "BTC/USDT"})
        self.assertEqual(self.run_rec(), [])

    def test_open_order_is_a_warning(self):
        self.client.extra_open_orders.append({"symbol": "BTC/USDT", "orderId": "o1", "link": "", "side": "Buy", "status": "New"})
        self.assertEqual([i.level for i in self.run_rec()], ["WARNING"])

    def test_price_through_stop_is_critical(self):
        self.prices["BTC/USDT"] = 90.0
        self.assertTrue(any("below its stop" in i.text for i in self.run_rec()))

    def test_bot_halts_on_critical_mismatch_and_reports_clean_later(self):
        self.client.holdings["BTC"] = 0.0
        out = self.bot.run_reconcile(auto=True)
        self.assertIn("CRITICAL", out)
        self.assertTrue(self.bot.halted())
        self.assertTrue(any(m.startswith("ALERT") for m in self.api.sent))
        self.client.holdings["BTC"] = 9.99
        self.assertIn("CLEAN", self.bot.run_reconcile(auto=True))
        self.assertTrue(any("clean again" in m for m in self.api.sent))


class UpgradeCompatibility(unittest.TestCase):
    def test_v1_0_database_is_migrated_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            c = sqlite3.connect(path)
            c.executescript("""CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id INTEGER, symbol TEXT NOT NULL,
                environment TEXT NOT NULL, strategy_version TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL, entry_price REAL NOT NULL,
                stop_loss REAL NOT NULL, take_profit REAL NOT NULL, status TEXT NOT NULL DEFAULT 'open');
                INSERT INTO trades(symbol, environment, strategy_version, side, qty, entry_price, stop_loss, take_profit)
                VALUES('BTC/USDT','simulation','1.0','buy',1,100,97,106);""")
            c.commit()
            c.close()
            conn = connect(path)
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(trades)")]
            self.assertTrue({"strategy", "entry_order_id", "exit_order_id"} <= set(cols))
            self.assertEqual(conn.execute("SELECT symbol FROM trades").fetchone()[0], "BTC/USDT")

    def test_old_config_without_new_risk_fields_still_loads(self):
        with tempfile.TemporaryDirectory() as d:
            text = open("config.yaml").read().replace("  max_open_risk_pct: 2.0       # all open stops combined may lose at most this much\n", "") \
                .replace("  leverage: 1                  # spot only: no borrowing, must stay 1\n", "")
            p = os.path.join(d, "old.yaml")
            open(p, "w").write(text)
            s = load_settings(p, env={})
            validate_safety(s)
            self.assertEqual((s.risk.max_open_risk_pct, s.risk.leverage), (2.0, 1))


class RiskV11(unittest.TestCase):
    def test_combined_open_risk_cap(self):
        s = load_settings(env={})
        conn = connect(":memory:")
        b = SimBroker(conn, "t")
        for sym in ("A/USDT", "B/USDT", "C/USDT"):
            sig = Signal(sym, "1h", 80, 100.0, 50.0, 200.0, 2.0, "t", "r", True)
            self.assertIsNotNone(b.open_position(sig, 1.0))       # about $50 risk each
        ok, why = can_open(conn, s, 10000, "D/USDT", "simulation", new_risk=49.0)
        self.assertTrue(ok, why)                           # a 4th trade keeps the total under 2%
        ok, why = can_open(conn, s, 10000, "D/USDT", "simulation", new_risk=60.0)
        self.assertFalse(ok)
        self.assertIn("combined open risk", why)

    def test_config_limits_and_leverage_guard(self):
        s = load_settings(env={})
        self.assertEqual((s.risk.maximum_open_trades, s.risk.max_open_risk_pct, s.risk.daily_loss_limit_pct, s.risk.leverage),
                         (4, 2.0, 2.0, 1))
        with self.assertRaises(ConfigError):
            validate_safety(replace(s, risk=replace(s.risk, leverage=3)))

    def test_risk_command(self):
        bot, api, *_ = make_bot()
        send(bot, "/risk")
        self.assertIn("Leverage 1x", api.sent[-1])
        self.assertIn("Combined open risk", api.sent[-1])


class EquityAndStats(unittest.TestCase):
    def test_status_breaks_down_pnl(self):
        bot, api, conn, broker, _ = make_bot()
        sig = Signal("X/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True, "", "breakout")
        broker.open_position(sig, 10)
        broker.check_exits("X/USDT", {"low": 99, "high": 107})
        s = bot.summary()
        self.assertAlmostEqual(s["change"], s["realised"] + s["unrealised"] + s["other"], places=6)
        self.assertGreater(s["realised"], 0)
        self.assertAlmostEqual(s["equity"] - s["baseline"], s["realised"], places=4)
        send(bot, "/status")
        self.assertIn("Realised", api.sent[-1])
        self.assertIn("Unrealised", api.sent[-1])
        self.assertIn("Fees paid", api.sent[-1])

    def test_fund_after_baseline_is_not_counted_as_profit(self):
        bot, api, conn, broker, _ = make_bot(env="demo")
        set_state(conn, "demo_start_equity", "50000.0")
        send(bot, "/fund 5000")
        self.assertEqual(float(get_state(conn, "demo_deposits")), 5000.0)

    def test_strategy_statistics(self):
        conn = connect(":memory:")
        for pnl, strat in ((100, "breakout"), (-50, "breakout"), (100, "breakout"), (-50, "pullback")):
            conn.execute("INSERT INTO trades(symbol, environment, strategy_version, strategy, side, qty, entry_price, stop_loss, "
                         "take_profit, status, pnl, fees, closed_at, r_multiple) VALUES('X/USDT','simulation','t',?,'buy',1,10,9,12,"
                         "'closed',?,1.0,datetime('now'),0)", (strat, pnl))
        conn.execute("INSERT INTO signals(symbol, timeframe, strategy_version, strategy, score, status) VALUES('X','1h','t','breakout',10,'rejected')")
        conn.commit()
        s = strategy_stats(conn, "simulation", "breakout", 10000)
        self.assertEqual((s["n"], s["wins"], s["losses"]), (3, 2, 1))
        self.assertAlmostEqual(s["win_rate"], 66.666, places=2)
        self.assertEqual((s["avg_win"], s["avg_loss"], s["net"], s["fees"]), (100.0, -50.0, 150.0, 3.0))
        self.assertAlmostEqual(s["profit_factor"], 4.0)
        self.assertEqual((s["max_dd"], s["rejected"]), (50.0, 1))
        self.assertIn("too few to judge", format_stats("breakout", s))
        self.assertIn("no closed trades", format_stats("x", strategy_stats(conn, "simulation", "oversold_bounce")))


class AlertTests(unittest.TestCase):
    def test_connection_lost_then_restored(self):
        class Down(FakeMarket):
            ok = False

            def get_price(self, symbol):
                if not Down.ok:
                    raise ExchangeError("down")
                return super().get_price(symbol)

            def get_candles(self, *a, **k):
                if not Down.ok:
                    raise ExchangeError("down")
                return super().get_candles(*a, **k)
        bot, api, *_ = make_bot(market=Down(breakout_candles()))
        for _ in range(3):
            bot.last_scan = 0
            bot.tick()
        self.assertEqual(sum("CONNECTION LOST" in m for m in api.sent), 1)
        bot.last_scan = 0
        bot.tick()
        self.assertEqual(sum("CONNECTION LOST" in m for m in api.sent), 1)     # not repeated
        Down.ok = True
        bot.last_scan = 0
        bot.tick()
        self.assertTrue(any("Connection restored" in m for m in api.sent))

    def test_daily_loss_limit_alert_sent_once(self):
        bot, api, conn, broker, _ = make_bot()
        sig = Signal("X/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True)
        broker.open_position(sig, 90)
        broker.check_exits("X/USDT", {"low": 90, "high": 100})          # a big loss
        bot.check_daily_limit()
        bot.check_daily_limit()
        self.assertEqual(sum("DAILY LOSS LIMIT" in m for m in api.sent), 1)

    def test_verify_failure_halts_and_bybit_outage_only_warns(self):
        bot, api, conn, broker, _ = make_bot(env="demo")
        broker.client.key["readOnly"] = 1
        bot.run_verify()
        self.assertTrue(bot.halted())
        self.assertTrue(any("account verification failed" in m for m in api.sent))
        bot2, api2, conn2, broker2, _ = make_bot(env="demo")
        broker2.client.unreachable = True
        bot2.run_verify()
        self.assertFalse(bot2.halted())
        self.assertTrue(any("API CONNECTION LOST" in m for m in api2.sent))

    def test_stop_command_wording(self):
        bot, api, *_ = make_bot()
        send(bot, "/stop")
        self.assertIn("EMERGENCY STOP ACTIVATED", api.sent[-1])

    def test_new_order_id_columns_exist_and_are_filled(self):
        conn = connect(":memory:")
        b = DemoBroker(conn, "t", FakeDemoClient(), sleep=lambda x: None)
        sig = Signal("BTC/USDT", "1h", 80, 100.0, 97.0, 106.0, 2.0, "t", "r", True)
        tid = b.open_position(sig, 10.0)
        b.close_trade(tid, 100.0, "manual")
        row = conn.execute("SELECT entry_order_id, exit_order_id FROM trades").fetchone()
        self.assertTrue(row[0] and row[1] and row[0] != row[1])


class BackupTests(unittest.TestCase):
    def test_backup_then_restore_on_fresh_disk(self):
        api = FakeAPI()
        conn = connect(":memory:")
        set_state(conn, "marker", "hello")
        conn.execute("INSERT INTO equity_snapshots(equity, open_trades) VALUES(123.0, 0)")
        conn.commit()
        mgr = astra_backup.BackupManager(api, OWNER)
        self.assertTrue(mgr.backup(conn, "test"))
        self.assertIsNotNone(api.pinned)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "fresh.db")
            mgr2 = astra_backup.BackupManager(api, OWNER)
            self.assertIn("restored", mgr2.restore_if_missing(path))
            restored = connect(path)
            self.assertEqual(get_state(restored, "marker"), "hello")
            self.assertEqual(restored.execute("SELECT equity FROM equity_snapshots").fetchone()[0], 123.0)
            self.assertIn("local database", mgr2.restore_if_missing(path))   # existing file is never overwritten

    def test_garbage_backup_is_refused(self):
        api = FakeAPI()
        api.docs.append({"message_id": 1, "document": {"file_id": "f0"}, "_bytes": b"not a database"})
        api.pinned = api.docs[0]
        with tempfile.TemporaryDirectory() as d:
            note = astra_backup.BackupManager(api, OWNER).restore_if_missing(os.path.join(d, "x.db"))
            self.assertIn("failed validation", note)
            self.assertFalse(os.path.exists(os.path.join(d, "x.db")))

    def test_failed_backup_is_not_retried_every_minute(self):
        class Broken(FakeAPI):
            def send_document(self, *a, **k):
                raise ExchangeError("network down")
        mgr = astra_backup.BackupManager(Broken(), OWNER)
        self.assertTrue(mgr.due())
        self.assertFalse(mgr.backup(connect(":memory:"), "x"))
        self.assertFalse(mgr.due())            # waits before trying again
        self.assertIn("network down", mgr.last_error)

    def test_no_backup_found_is_a_fresh_start(self):
        with tempfile.TemporaryDirectory() as d:
            note = astra_backup.BackupManager(FakeAPI(), OWNER).restore_if_missing(os.path.join(d, "x.db"))
            self.assertIn("fresh start", note)


class MarketFallback(unittest.TestCase):
    def test_falls_back_to_binance(self):
        real = astra_market._get
        calls = []

        def fake(url, params, timeout=8):
            calls.append(url.split("/")[2])
            if "bybit" in url or "bytick" in url:
                raise ExchangeError("handshake timed out")
            if "ticker/price" in url:
                return {"price": "91234.5"}
            return [[1000, "1", "2", "0.5", "1.5", "10", 0], [2000, "1.5", "2.5", "1", "2", "12", 0]]
        astra_market._get = fake
        try:
            c = astra_market.MultiSourceClient()
            self.assertEqual(c.get_price("BTC/USDT"), 91234.5)
            self.assertEqual(c.get_candles("BTC/USDT", "1h", 2)[-1]["close"], 2.0)
            self.assertEqual(c.source, "binance")
            n = len(calls)
            c.get_price("ETH/USDT")
            self.assertEqual(calls[n:], ["data-api.binance.vision"])
        finally:
            astra_market._get = real

    def test_all_sources_down_raises(self):
        real = astra_market._get
        astra_market._get = lambda *a, **k: (_ for _ in ()).throw(ExchangeError("down"))
        try:
            with self.assertRaises(ExchangeError):
                astra_market.MultiSourceClient().get_price("BTC/USDT")
        finally:
            astra_market._get = real


if __name__ == "__main__":
    unittest.main()
