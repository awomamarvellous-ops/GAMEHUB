# ASTRA v1.1.0 - Reliability & Risk-Control Edition (demo only)

Trades four strategies on live prices, controlled from Telegram. **Live trading does not exist in this
code**: the exchange client is hard-wired to Bybit's *demo* server, and startup refuses any setting that
allows live trading or withdrawals.

## Files (upload ALL of them to the root of your GitHub repo, no folders)
main.py, astra_*.py (16 files), config.yaml, requirements.txt, render.yaml, Procfile, README.md,
test_astra.py. (.gitignore and .env.example are hidden files: optional, skip them if your file picker cannot see them.)

## Deploy free on Render (from a phone)
1. **GitHub**: Chrome > github.com > menu > *Desktop site* > your repo > *Add file* > *Upload files*.
   Select every file (not the zip) > *Commit changes*.
2. **Render**: render.com > sign up with GitHub > *New +* > *Web Service* > pick the repo.
   - Region: **Frankfurt** (or Singapore). Not a US region - Bybit blocks US servers.
   - Instance type: **Free**
   - Build command: `pip install -r requirements.txt`
   - Start command: `python main.py`
   - Advanced > Health Check Path: `/healthz`
   - Environment variables: `TELEGRAM_BOT_TOKEN` = your token, `PYTHON_VERSION` = `3.11.9`
3. **Stop it sleeping**: Render's free service sleeps after 15 minutes with no web traffic. Astra pings
   itself, and you should also add a free monitor at uptimerobot.com: *HTTP(s)* monitor, URL
   `https://<your-service>.onrender.com/healthz`, every 5 minutes.
4. Open your bot in Telegram: it says "ASTRA is online". Send `/status`.

## Your data survives restarts
Free hosts wipe their disk on every restart. Astra sends its database to your Telegram chat and pins it
(after every trade and every 3 hours). On a fresh start it restores the pinned copy. **Do not unpin or
delete that file.** `/backup` forces one. `/status` shows the time of the last backup.

## Switch to the Bybit demo account
1. Bybit: switch to *Demo Trading* > hover your avatar > *API* > create a key (trading permission only).
2. Render > Environment: add `BYBIT_DEMO_API_KEY`, `BYBIT_DEMO_API_SECRET`, and `ASTRA_ENV` = `exchange_demo`.
3. After it restarts, send `/fund 10000` (adds demo USDT), then `/status` should say "Bybit demo account".
Simulation and demo results are kept separate in `/report` and `/strategies`.

## Commands
/status /auto on|off /mode /watchlist /watch add SOL /signals /positions /close SOL /report
/strategies /strategy off breakout /risk /verify /reconcile /confirmaccount /backup /fund 10000 /testtrade /stop /resume

## What v1.1.0 adds
- **Account verification** (`/verify`): before any order, Astra proves the key works on Bybit's demo server, can
  trade Spot, is not read-only, has no withdrawal permission, and belongs to the same account as before (the
  account ID is remembered; a change stops trading until you send `/confirmaccount`). Orders need a successful
  check within the last 10 minutes, otherwise Astra places none.
- **Reconciliation** (`/reconcile`, automatic every 5 minutes): compares the database with Bybit's wallet,
  open orders and the last 24h of executions. A critical mismatch stops new orders and alerts you.
  Spot trading has no "positions" or "trading stop" endpoints (those exist only for futures), so the spot
  equivalents are used.
- **Equity**: `/status` shows equity, the starting balance, realised and unrealised P&L and fees. Money added
  with `/fund` after the first balance is not counted as profit.
- **Risk** (`/risk`): 0.5% per trade, reward:risk at least 1:2, up to 4 open trades, all open stops combined risk
  at most 2% of equity, daily loss limit 2%, leverage fixed at 1x (spot, no borrowing).
- **Alerts**: order submitted, order filled, stop-loss and take-profit armed, trade closed, connection lost and
  restored, daily loss limit reached, emergency stop, account or reconciliation problems.
- **Analytics** (`/strategies`, `/report`): per strategy win rate, average win and loss, profit factor, net after
  fees, max drawdown and rejected signals, with a warning until a strategy has 30+ trades.

## Known limits (read these)
- Stop-loss and take-profit are "armed" inside Astra and checked every minute; they are not resting orders on
  Bybit. Spot has no position-level stop endpoint, and exchange-side spot conditional orders have not been
  tested against Bybit demo yet.
- With tight stops, 4 open trades can need more cash than the account has (no leverage); Astra then skips the trade.
- Free hosting is best-effort: it can restart at any time. The pinned backup protects your records,
  but a restart can delay a trade by about a minute.
- In demo mode, stops and targets are watched by Astra (checked every minute), not placed as resting orders
  on Bybit. If Astra is down, open positions are unprotected until it is back.
- The Bybit order flow was written from Bybit's documentation and tested against a simulated exchange,
  not the real demo server. The first real orders are the real test: watch the first few closely.
- Market data comes from Bybit; if that is unreachable it falls back to Binance's public feed (prices are
  very close but not identical).
- Profit is not guaranteed. The 90-day record (`/report`, `/strategies`) is how you find out whether a
  strategy has an edge, and which ones to switch off.

## Tests
`python -m unittest -v test_astra` - 64 offline tests (strategies, risk, brokers, backup, bot commands).
