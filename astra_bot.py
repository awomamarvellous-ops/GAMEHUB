"""Layer 8: the Telegram control panel, the trading loop, alerts and safety monitors."""
import logging
import time
import traceback
from datetime import datetime, timezone

from astra_brokers import FillUncertain
from astra_config import VERSION
from astra_db import get_state, set_state
from astra_exchange import ExchangeError
from astra_reconcile import reconcile
from astra_risk import can_open, open_risk, position_size
from astra_safety import is_owner
from astra_stats import format_stats, strategy_stats
from astra_strategies import STRATEGIES, Signal

log = logging.getLogger("astra")

SCAN_EVERY = 60
SNAPSHOT_EVERY = 3600
VERIFY_EVERY = 1800
RECONCILE_EVERY = 300
CONNECTION_ALERT_TICKS = 3

HELP = (
    "ASTRA commands\n"
    "/status - equity, realised/unrealised P&L, risk\n"
    "/auto on | /auto off - automatic trading\n"
    "/mode - show manual or auto\n"
    "/watchlist - coins being watched\n"
    "/watch add SOL | /watch remove SOL\n"
    "/signals - latest decisions with reasons\n"
    "/positions - open trades\n"
    "/close SOL - close a trade now\n"
    "/report - overall performance\n"
    "/strategies - per-strategy performance\n"
    "/strategy off breakout - turn a strategy on or off\n"
    "/risk - risk limits and how much is used\n"
    "/verify - check the Bybit demo account\n"
    "/reconcile - compare database with Bybit\n"
    "/confirmaccount - accept a changed Bybit account\n"
    "/backup - save the database to this chat now\n"
    "/testtrade - tiny buy+sell to test Bybit demo orders\n"
    "/fund 10000 - add demo USDT (Bybit demo mode only)\n"
    "/stop - emergency stop (no new orders)\n"
    "/resume - allow new orders again"
)


def _money(x):
    return ("+" if x >= 0 else "-") + "$%.2f" % abs(x)


def _norm(coin):
    coin = coin.upper().strip()
    return coin if "/" in coin else coin + "/USDT"


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Bot:
    def __init__(self, settings, conn, api, market, broker, backup, guard=None):
        self.s, self.conn, self.api, self.market = settings, conn, api, market
        self.broker, self.backup, self.guard = broker, backup, guard
        self.env = broker.environment
        self.offset = 0
        self.last_scan = 0.0
        self.last_verify = 0.0
        self.last_reconcile = 0.0
        self.last_issue_sig = ()
        self.fail_ticks = 0
        self.conn_alerted = False
        if get_state(conn, "mode") is None:
            set_state(conn, "mode", settings.trading.mode)
        if get_state(conn, "watchlist") is None:
            set_state(conn, "watchlist", ",".join(settings.watchlist))
        if get_state(conn, "reconcile_since") is None:
            set_state(conn, "reconcile_since", int(time.time() * 1000))

    # ---------- helpers ----------
    def mode(self):
        return get_state(self.conn, "mode", "manual")

    def watchlist(self):
        return [x for x in get_state(self.conn, "watchlist", "").split(",") if x]

    def halted(self):
        return get_state(self.conn, "halted", "0") == "1"

    def say(self, text, buttons=None):
        params = {"chat_id": self.s.owner_id, "text": text}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [buttons]}
        try:
            self.api.call("sendMessage", **params)
        except ExchangeError as exc:
            log.warning("could not send message: %s", exc)

    def notify_once(self, key, text):
        if get_state(self.conn, "notified_" + key) == "1":
            return
        set_state(self.conn, "notified_" + key, "1")
        self.say(text)

    def clear_notice(self, key):
        if get_state(self.conn, "notified_" + key) == "1":
            set_state(self.conn, "notified_" + key, "0")
            return True
        return False

    def live_prices(self, symbols):
        prices = {}
        for sym in symbols:
            try:
                prices[sym] = self.market.get_price(sym)
            except ExchangeError:
                pass
        return prices

    def equity(self):
        trades = self.broker.open_trades()
        return self.broker.equity(self.live_prices([t["symbol"] for t in trades]))

    def alert_and_halt(self, text):
        set_state(self.conn, "halted", "1")
        self.say("ALERT: " + text + "\nEMERGENCY STOP: new orders are stopped. Check the Bybit app, then send /resume.")

    def backup_now(self, reason):
        self.backup.backup(self.conn, reason)

    def record_signal(self, sig, status, reason=""):
        cur = self.conn.execute(
            "INSERT INTO signals(symbol, timeframe, strategy_version, strategy, score, entry, stop_loss, "
            "take_profit, risk_reward, market_regime, reasoning, status, reject_reason) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sig.symbol, sig.timeframe, self.s.strategy.version, sig.strategy, sig.score, sig.entry,
             sig.stop_loss, sig.take_profit, sig.risk_reward, sig.regime, sig.reasoning, status, reason))
        self.conn.commit()
        return cur.lastrowid

    def set_signal_status(self, sid, status, reason=""):
        self.conn.execute("UPDATE signals SET status=?, reject_reason=? WHERE id=?", (status, reason, sid))
        self.conn.commit()

    def realised_today(self):
        return self.conn.execute(
            "SELECT COALESCE(SUM(pnl),0) FROM trades WHERE status='closed' AND environment=? "
            "AND date(closed_at)=date('now')", (self.env,)).fetchone()[0]

    def check_daily_limit(self, eq=None):
        eq = self.equity() if eq is None else eq
        limit = eq * self.s.risk.daily_loss_limit_pct / 100.0
        if self.realised_today() <= -limit:
            self.notify_once("dailyloss_" + _today(),
                             "DAILY LOSS LIMIT REACHED (-%.1f%% of equity, -$%.2f). No new trades until tomorrow (UTC)."
                             % (self.s.risk.daily_loss_limit_pct, limit))

    def summary(self):
        trades = self.broker.open_trades()
        prices = self.live_prices([t["symbol"] for t in trades])
        eq = self.broker.equity(prices)
        unreal = sum((prices.get(t["symbol"], t["entry_price"]) - t["entry_price"]) * t["qty"] for t in trades)
        closed = self.conn.execute(
            "SELECT COALESCE(SUM(pnl),0) AS p, COALESCE(SUM(fees),0) AS f FROM trades "
            "WHERE status='closed' AND environment=?", (self.env,)).fetchone()
        fees = closed["f"] + sum(t["fees"] for t in trades)
        baseline = self.broker.start_equity()
        deposits = float(get_state(self.conn, "demo_deposits", "0") or 0)
        change = eq - baseline - deposits
        return {"equity": eq, "baseline": baseline, "deposits": deposits, "change": change,
                "realised": closed["p"], "unrealised": unreal, "fees": fees, "other": change - closed["p"] - unreal,
                "open": len(trades), "risk": open_risk(self.conn, self.env)}

    # ---------- incoming ----------
    def poll(self):
        try:
            updates = self.api.call("getUpdates", http_timeout=30, offset=self.offset, timeout=20)
        except ExchangeError as exc:
            log.warning("%s", exc)
            time.sleep(5)
            updates = []
        for u in updates:
            self.offset = u["update_id"] + 1
            try:
                self.handle_update(u)
            except Exception:
                log.error("command failed:\n%s", traceback.format_exc())
                self.say("Something went wrong handling that command. It was logged.")
        self.tick()

    def handle_update(self, u):
        if "callback_query" in u:
            cq = u["callback_query"]
            if not is_owner(self.s, cq.get("from", {}).get("id")):
                return
            try:
                self.api.call("answerCallbackQuery", callback_query_id=cq["id"])
            except ExchangeError:
                pass
            self.on_button(cq.get("data", ""))
        elif "message" in u:
            m = u["message"]
            if not is_owner(self.s, m.get("from", {}).get("id")):
                return
            text = (m.get("text") or "").strip()
            if text.startswith("/"):
                self.on_command(text)

    def on_command(self, text):
        parts = text.split()
        cmd, args = parts[0].split("@")[0].lower(), parts[1:]
        table = {
            "/start": lambda a: HELP, "/help": lambda a: HELP,
            "/status": self.cmd_status, "/auto": self.cmd_auto, "/mode": self.cmd_mode,
            "/watchlist": self.cmd_watchlist, "/watch": self.cmd_watch,
            "/signals": self.cmd_signals, "/positions": self.cmd_positions,
            "/close": self.cmd_close, "/report": self.cmd_report,
            "/strategies": self.cmd_strategies, "/strategy": self.cmd_strategy,
            "/risk": self.cmd_risk, "/verify": self.cmd_verify, "/reconcile": self.cmd_reconcile,
            "/confirmaccount": self.cmd_confirmaccount,
            "/backup": self.cmd_backup, "/fund": self.cmd_fund, "/testtrade": self.cmd_testtrade,
            "/stop": self.cmd_stop, "/resume": self.cmd_resume,
        }
        fn = table.get(cmd)
        self.say(fn(args) if fn else "Unknown command. Send /help")

    # ---------- commands ----------
    def cmd_status(self, a):
        s = self.summary()
        backup = "off" if not self.backup.enabled else (
            "ok %s UTC" % time.strftime("%H:%M", time.gmtime(self.backup.last_ok)) if self.backup.last_ok
            else "not yet (%s)" % (self.backup.last_error or "waiting"))
        acct = ("\nAccount: %s" % ("%s (%s)" % (self.guard.state, self.guard.detail))) if self.guard else ""
        lines = ["ASTRA v%s - %s" % (VERSION, self.broker.label),
                 "Equity: $%.2f" % s["equity"],
                 "Started with: $%.2f%s" % (s["baseline"], (" (+$%.2f added later)" % s["deposits"]) if s["deposits"] else ""),
                 "Change: %s" % _money(s["change"]),
                 "  Realised (closed, after fees): %s" % _money(s["realised"]),
                 "  Unrealised (open trades): %s" % _money(s["unrealised"])]
        if abs(s["other"]) >= 0.5:
            lines.append("  Valuation of held balances: %s" % _money(s["other"]))
        lines += ["  Fees paid: $%.2f" % s["fees"],
                  "Open trades: %d/%d | Open risk $%.2f (%.2f%% of %.1f%% max)" % (
                      s["open"], self.s.risk.maximum_open_trades, s["risk"],
                      s["risk"] / s["equity"] * 100 if s["equity"] > 0 else 0.0, self.s.risk.max_open_risk_pct),
                  "Mode: %s | Backup: %s%s" % (self.mode().upper(), backup, acct)]
        if self.halted():
            lines.append("EMERGENCY STOP ACTIVE - send /resume")
        return "\n".join(lines)

    def cmd_risk(self, a):
        r, eq = self.s.risk, self.equity()
        today, limit = self.realised_today(), eq * r.daily_loss_limit_pct / 100.0
        used = open_risk(self.conn, self.env)
        return ("Risk controls\nPer trade: %.2f%% of equity | Minimum reward:risk 1:%.1f | Leverage %dx (spot, no borrowing)\n"
                "Open trades: %d of %d\nCombined open risk: $%.2f of $%.2f allowed (%.1f%%)\n"
                "Today's realised P&L: %s (stops new trades at -$%.2f)\nEmergency stop: %s") % (
            r.risk_per_trade_pct, self.s.strategy.min_risk_reward, r.leverage,
            len(self.broker.open_trades()), r.maximum_open_trades, used, eq * r.max_open_risk_pct / 100.0,
            r.max_open_risk_pct, _money(today), limit, "ON" if self.halted() else "off")

    def cmd_auto(self, a):
        if not a or a[0].lower() not in ("on", "off"):
            return "Use /auto on or /auto off"
        set_state(self.conn, "mode", "auto" if a[0].lower() == "on" else "manual")
        return "Automatic trading is now %s." % ("ON" if self.mode() == "auto" else "OFF (manual approval)")

    def cmd_mode(self, a):
        return "Mode: %s" % self.mode().upper()

    def cmd_watchlist(self, a):
        return "Watching: " + (", ".join(self.watchlist()) or "nothing")

    def cmd_watch(self, a):
        if len(a) < 2 or a[0].lower() not in ("add", "remove"):
            return "Use /watch add SOL or /watch remove SOL"
        sym, wl = _norm(a[1]), self.watchlist()
        if a[0].lower() == "add":
            try:
                self.market.get_price(sym)
            except ExchangeError as exc:
                return "Could not add %s: %s" % (sym, exc)
            if sym not in wl:
                wl.append(sym)
        else:
            wl = [x for x in wl if x != sym]
        set_state(self.conn, "watchlist", ",".join(wl))
        return "Watching: " + (", ".join(wl) or "nothing")

    def cmd_signals(self, a):
        rows = self.conn.execute("SELECT * FROM signals ORDER BY id DESC LIMIT 10").fetchall()
        if not rows:
            return "No decisions yet. Astra checks each coin when a new 1-hour candle closes."
        out = []
        for r in rows:
            why = r["reasoning"] if r["status"] in ("pending", "executed") else r["reject_reason"]
            out.append("%s %s %s score %.0f [%s] %s" % (
                r["created_at"][5:16], r["symbol"], r["strategy"] or "", r["score"], r["status"], why))
        return "\n".join(out)

    def cmd_positions(self, a):
        trades = self.broker.open_trades()
        if not trades:
            return "No open trades."
        prices = self.live_prices([t["symbol"] for t in trades])
        out = []
        for t in trades:
            p = prices.get(t["symbol"], t["entry_price"])
            out.append("%s [%s] qty %.6g entry %.6g now %.6g (%s)\nstop %.6g target %.6g | risk $%.2f" % (
                t["symbol"], t["strategy"], t["qty"], t["entry_price"], p,
                _money((p - t["entry_price"]) * t["qty"]), t["stop_loss"], t["take_profit"],
                t["qty"] * (t["entry_price"] - t["stop_loss"])))
        return "\n\n".join(out)

    def cmd_close(self, a):
        if not a:
            return "Use /close SOL"
        sym = _norm(a[0])
        row = next((t for t in self.broker.open_trades() if t["symbol"] == sym), None)
        if not row:
            return "No open trade for %s." % sym
        try:
            price = self.market.get_price(sym)
            pnl = self.broker.close_trade(row["id"], price, "manual")
        except FillUncertain as exc:
            self.alert_and_halt(str(exc))
            return "Close not confirmed."
        except ExchangeError as exc:
            return "Could not close %s: %s" % (sym, exc)
        self.check_daily_limit()
        self.backup_now("trade closed")
        return "TRADE CLOSED %s manually. Result: %s" % (sym, _money(pnl))

    def cmd_stop(self, a):
        set_state(self.conn, "halted", "1")
        return ("EMERGENCY STOP ACTIVATED: no new orders. Open trades keep their stop-loss and target "
                "(watched by Astra). /resume to restart.")

    def cmd_resume(self, a):
        set_state(self.conn, "halted", "0")
        return "New orders allowed again."

    def cmd_backup(self, a):
        if not self.backup.enabled:
            return "Backups are switched off."
        return "Backup sent and pinned in this chat." if self.backup.backup(self.conn, "manual") \
            else "Backup failed: %s" % self.backup.last_error

    def cmd_fund(self, a):
        client = getattr(self.broker, "client", None)
        if client is None:
            return "/fund only works in Bybit demo mode."
        try:
            amount = float(a[0]) if a else 10000.0
            if not (0 < amount <= 1000000):
                raise ValueError
        except ValueError:
            return "Use /fund 10000"
        try:
            client.apply_funds("USDT", int(amount) if amount == int(amount) else amount)
        except ExchangeError as exc:
            return "Could not add funds: %s" % exc
        if float(get_state(self.conn, "demo_start_equity", "0") or 0) > 0:      # not part of trading performance
            set_state(self.conn, "demo_deposits", float(get_state(self.conn, "demo_deposits", "0") or 0) + amount)
        return "Requested %s demo USDT. (Bybit allows this once per minute.)" % amount

    def cmd_verify(self, a):
        if self.guard is None:
            return "Simulation mode: there is no exchange account to verify."
        ok = self.run_verify(force_message=False)
        return ("Account check: %s\n%s\nAstra only talks to Bybit's demo server, and orders need a successful check in the last "
                "10 minutes.") % ("PASSED" if ok else "FAILED (" + self.guard.state + ")", self.guard.detail)

    def cmd_confirmaccount(self, a):
        if self.guard is None or not self.guard.pending_uid:
            return "Nothing to confirm."
        ok = self.guard.accept_new_account()
        return "New account accepted. Check: %s. Send /resume when ready." % ("passed" if ok else "failed - " + self.guard.detail)

    def cmd_reconcile(self, a):
        if self.guard is None:
            return "Simulation mode: Astra's records are the only copy, so there is nothing to compare."
        return self.run_reconcile(auto=False)

    def cmd_testtrade(self, a):
        """Buys about $25 of a coin on the Bybit DEMO account and sells it straight back,
        so you can confirm orders really appear in Bybit. Kept out of all reports."""
        if self.env != "exchange_demo":
            return "/testtrade only works in Bybit demo mode."
        if self.halted():
            return "Emergency stop is active. Send /resume first."
        sym = _norm(a[0]) if a else "BTC/USDT"
        try:
            price = self.market.get_price(sym)
            sig = Signal(sym, "1h", 0.0, price, price * 0.98, price * 1.04, 2.0, "test",
                         "order-flow test", True, "", "test")
            tid = self.broker.open_position(sig, 25.0 / price)
            if tid is None:
                return "Test buy was not placed: %s" % (self.broker.last_error or "unknown reason")
        except FillUncertain as exc:
            self.alert_and_halt("test order on %s: %s" % (sym, exc))
            return "Test not confirmed."
        except ExchangeError as exc:
            return "Test failed before buying: %s" % exc
        try:
            pnl = self.broker.close_trade(tid, price, "manual")
        except FillUncertain as exc:
            self.alert_and_halt("test sell on %s: %s" % (sym, exc))
            return "Test buy worked but the sell was not confirmed."
        except ExchangeError as exc:
            return ("Test buy worked, but the sell failed: %s\nThe test position stays open and Astra will "
                    "manage it. You can also send /close %s." % (exc, sym.split("/")[0]))
        t = self.conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
        self.conn.execute("UPDATE trades SET environment='demo_test' WHERE id=?", (tid,))
        self.conn.commit()
        self.backup_now("test trade")
        return ("TEST OK on %s\nBought and sold about $25. Entry %.6g, exit %.6g, result %s, fees $%.4f.\n"
                "Now open Bybit > Demo Trading > Orders to see both orders. Kept out of /report.") % (
            sym, t["entry_price"], t["exit_price"], _money(pnl), t["fees"])

    def cmd_strategies(self, a):
        base = self.broker.start_equity()
        out = []
        for name in STRATEGIES:
            on = get_state(self.conn, "strat_" + name, "1") == "1"
            out.append(format_stats("%s [%s]" % (name, "ON" if on else "OFF"),
                                    strategy_stats(self.conn, self.env, name, base)))
        return "\n\n".join(out) + "\n\nTurn one off with /strategy off NAME"

    def cmd_strategy(self, a):
        if len(a) < 2 or a[0].lower() not in ("on", "off") or a[1].lower() not in STRATEGIES:
            return "Use /strategy on NAME or /strategy off NAME. Names: " + ", ".join(STRATEGIES)
        set_state(self.conn, "strat_" + a[1].lower(), "1" if a[0].lower() == "on" else "0")
        return "%s is now %s." % (a[1].lower(), a[0].upper())

    def cmd_report(self, a):
        s = strategy_stats(self.conn, self.env, None, self.broker.start_equity())
        return format_stats("ALL STRATEGIES (%s)" % self.broker.label, s)

    # ---------- safety monitors ----------
    def run_verify(self, force_message=True):
        self.last_verify = time.time()
        ok = self.guard.verify()
        if ok:
            if self.clear_notice("bybit_unreachable") or self.clear_notice("account_problem"):
                self.say("Bybit demo account verified again (%s)." % self.guard.detail)
        elif self.guard.state == "unreachable":
            self.notify_once("bybit_unreachable", "API CONNECTION LOST: %s. No new orders until the account can be verified."
                             % self.guard.detail)
        elif force_message and get_state(self.conn, "notified_account_problem") != "1":
            set_state(self.conn, "notified_account_problem", "1")
            self.alert_and_halt("account verification failed: %s" % self.guard.detail)
        return ok

    def run_reconcile(self, auto=True):
        self.last_reconcile = time.time()
        symbols = self.watchlist()
        try:
            issues, checked = reconcile(self.conn, self.broker.client, self.env, symbols, self.live_prices(symbols))
        except ExchangeError as exc:
            return "Could not reconcile: %s" % exc
        crit = [i.text for i in issues if i.level == "CRITICAL"]
        warn = [i.text for i in issues if i.level == "WARNING"]
        sig = tuple(sorted(crit + warn))
        if auto and sig != self.last_issue_sig:
            if crit:
                self.alert_and_halt("reconciliation mismatch between Astra and Bybit:\n- " + "\n- ".join(crit + warn))
            elif warn:
                self.say("Reconciliation notice:\n- " + "\n- ".join(warn))
            elif self.last_issue_sig:
                self.say("Reconciliation is clean again. Send /resume if trading is still stopped.")
        self.last_issue_sig = sig
        if not issues:
            return "Reconciliation CLEAN. Checked %s." % checked
        return "Reconciliation found %d issue(s):\n- %s\nChecked %s." % (
            len(issues), "\n- ".join("%s: %s" % (i.level, i.text) for i in issues), checked)

    def track_connection(self, failed):
        self.fail_ticks = self.fail_ticks + 1 if failed else 0
        if self.fail_ticks >= CONNECTION_ALERT_TICKS and not self.conn_alerted:
            self.conn_alerted = True
            self.say("API CONNECTION LOST: no market data for about %d minutes. Astra cannot open new trades until it "
                     "returns." % self.fail_ticks)
        elif not failed and self.conn_alerted:
            self.conn_alerted = False
            self.say("Connection restored - market data is flowing again.")

    # ---------- buttons ----------
    def on_button(self, data):
        action, _, sid = data.partition(":")
        row = self.conn.execute("SELECT * FROM signals WHERE id=?", (sid,)).fetchone() if sid.isdigit() else None
        if row is None or row["status"] != "pending":
            return self.say("That signal is no longer pending.")
        if action == "no":
            self.set_signal_status(row["id"], "rejected", "rejected by you")
            return self.say("Rejected %s." % row["symbol"])
        sig = Signal(row["symbol"], row["timeframe"], row["score"], row["entry"], row["stop_loss"],
                     row["take_profit"], row["risk_reward"], row["market_regime"], row["reasoning"], True,
                     "", row["strategy"] or "trend_momentum")
        try:
            price = self.market.get_price(sig.symbol)
        except ExchangeError as exc:
            return self.say("Could not check the price, try again: %s" % exc)
        if abs(price - sig.entry) / sig.entry > 0.01:
            self.set_signal_status(row["id"], "expired", "price moved more than 1%")
            return self.say("%s signal expired: price moved more than 1%%." % sig.symbol)
        self.execute(row["id"], sig)

    # ---------- trading loop ----------
    def execute(self, sid, sig):
        eq = self.equity()
        qty = position_size(eq, sig.entry, sig.stop_loss, self.s.risk.risk_per_trade_pct)
        ok, why = can_open(self.conn, self.s, eq, sig.symbol, self.env, new_risk=qty * (sig.entry - sig.stop_loss))
        if not ok:
            self.set_signal_status(sid, "rejected", why)
            if "daily loss" in why:
                self.check_daily_limit(eq)
            return self.say("Skipped %s: %s." % (sig.symbol, why))
        self.say("ORDER SUBMITTED: BUY about %.6g %s at market [%s] (%s)" % (
            qty, sig.symbol.split("/")[0], sig.strategy, self.broker.label))
        try:
            tid = self.broker.open_position(sig, qty, sid)
        except FillUncertain as exc:
            self.set_signal_status(sid, "rejected", "fill not confirmed")
            return self.alert_and_halt("%s %s" % (sig.symbol, exc))
        if tid is None:
            reason = self.broker.last_error or "order not placed"
            self.set_signal_status(sid, "rejected", reason)
            return self.say("ORDER NOT PLACED for %s: %s." % (sig.symbol, reason))
        self.set_signal_status(sid, "executed")
        t = self.conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
        self.say("ORDER FILLED: %s [%s]\nQty %.6g at %.6g (fees $%.4f)\nStop-loss ARMED at %.6g | Take-profit ARMED at %.6g\n"
                 "Both are watched by Astra every minute (not resting orders on the exchange).\nRisk $%.2f | Score %.0f: %s" % (
                     sig.symbol, sig.strategy, t["qty"], t["entry_price"], t["fees"], sig.stop_loss, sig.take_profit,
                     t["qty"] * (t["entry_price"] - t["stop_loss"]), sig.score, sig.reasoning))
        self.backup_now("trade opened")

    def tick(self):
        if time.time() - self.last_scan < SCAN_EVERY:
            return
        self.last_scan = time.time()
        failed = False
        for sym in self.watchlist():
            try:
                self.check_exits(sym)
                if not self.halted():
                    self.scan(sym)
            except FillUncertain as exc:
                self.alert_and_halt("%s %s" % (sym, exc))
            except ExchangeError as exc:
                log.warning("scan problem %s: %s", sym, exc)
                failed = True
                break
            except Exception:
                log.error("scan failed:\n%s", traceback.format_exc())
        self.track_connection(failed)
        if self.guard is not None:
            if time.time() - self.last_verify >= VERIFY_EVERY:
                self.run_verify()
            if time.time() - self.last_reconcile >= RECONCILE_EVERY and self.guard.state != "unreachable":
                self.run_reconcile(auto=True)
        self.snapshot()
        if self.backup.due():
            self.backup_now("scheduled")

    def check_exits(self, sym):
        row = next((t for t in self.broker.open_trades() if t["symbol"] == sym), None)
        if not row:
            return
        opened_ms = datetime.strptime(row["opened_at"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp() * 1000
        price = self.market.get_price(sym)
        candles = [c for c in self.market.get_candles(sym, "15m", 6) if c["time"] >= opened_ms]
        for c in candles + [{"low": price, "high": price}]:
            done = self.broker.check_exits(sym, c)
            for _, pnl, reason in done:
                self.say("TRADE CLOSED %s by %s: %s" % (sym, reason.replace("_", " "), _money(pnl)))
            if done:
                self.check_daily_limit()
                self.backup_now("trade closed")
                return

    def scan(self, sym):
        recent = self.market.get_candles(sym, "1h", 3)
        if len(recent) < 2:
            return
        closed_time = str(recent[-2]["time"])          # the last FINISHED candle
        key = "last_candle_" + sym
        if get_state(self.conn, key) == closed_time:
            return
        c1 = self.market.get_candles(sym, "1h", 250)[:-1]
        c4 = self.market.get_candles(sym, "4h", 250)[:-1]
        if not c1:
            return
        set_state(self.conn, key, str(c1[-1]["time"]))
        results = []
        for sname, fn in STRATEGIES.items():
            if get_state(self.conn, "strat_" + sname, "1") != "1":
                continue
            try:
                results.append(fn(sym, c1, c4, self.s.strategy))
            except Exception:
                log.error("strategy %s failed:\n%s", sname, traceback.format_exc())
        accepted = [r for r in results if r.accepted]
        if not accepted:
            for r in results:
                self.record_signal(r, "rejected", r.reject_reason)
            return
        sig = max(accepted, key=lambda r: r.score)
        for r in results:
            if r is not sig:
                self.record_signal(r, "rejected", r.reject_reason or "a stronger signal was chosen")
        shift = self.market.get_price(sym) - sig.entry
        sig.entry += shift
        sig.stop_loss += shift
        sig.take_profit += shift
        eq = self.equity()
        ok, why = can_open(self.conn, self.s, eq, sym, self.env)
        if not ok:
            self.record_signal(sig, "rejected", why)
            if "daily loss" in why:
                self.check_daily_limit(eq)
            return
        sid = self.record_signal(sig, "pending")
        if self.mode() == "auto":
            self.execute(sid, sig)
        else:
            self.say("SIGNAL %s [%s] score %.0f\nEntry %.6g | Stop %.6g | Target %.6g (R:R %.1f)\n%s" % (
                sym, sig.strategy, sig.score, sig.entry, sig.stop_loss, sig.take_profit, sig.risk_reward, sig.reasoning),
                [{"text": "Approve", "callback_data": "ok:%d" % sid},
                 {"text": "Reject", "callback_data": "no:%d" % sid}])

    def snapshot(self):
        last = float(get_state(self.conn, "last_snapshot", "0"))
        if time.time() - last < SNAPSHOT_EVERY:
            return
        trades = self.broker.open_trades()
        self.conn.execute("INSERT INTO equity_snapshots(equity, open_trades) VALUES(?,?)",
                          (self.equity(), len(trades)))
        self.conn.commit()
        set_state(self.conn, "last_snapshot", str(time.time()))
