"""Layer 3: SQLite persistence. Every signal (taken or rejected) and trade is stored."""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    strategy TEXT DEFAULT 'trend_momentum',
    score REAL NOT NULL,
    entry REAL, stop_loss REAL, take_profit REAL, risk_reward REAL,
    market_regime TEXT,
    reasoning TEXT,
    status TEXT NOT NULL,
    reject_reason TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    symbol TEXT NOT NULL,
    environment TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    strategy TEXT DEFAULT 'trend_momentum',
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    take_profit REAL NOT NULL,
    expected_entry REAL,
    opened_at TEXT NOT NULL DEFAULT (datetime('now')),
    exit_price REAL,
    closed_at TEXT,
    exit_reason TEXT,
    fees REAL DEFAULT 0,
    slippage REAL DEFAULT 0,
    pnl REAL,
    r_multiple REAL,
    status TEXT NOT NULL DEFAULT 'open',
    entry_order_id TEXT,
    exit_order_id TEXT
);
CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (datetime('now')),
    equity REAL NOT NULL,
    open_trades INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS runtime_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(db_path):
    folder = os.path.dirname(db_path)
    if folder and db_path != ":memory:":
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    wanted = {"signals": [("strategy", "TEXT DEFAULT 'trend_momentum'")],
              "trades": [("strategy", "TEXT DEFAULT 'trend_momentum'"), ("entry_order_id", "TEXT"),
                         ("exit_order_id", "TEXT")]}
    for table, columns in wanted.items():   # migrate databases created by earlier versions
        have = [r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)]
        for col, decl in columns:
            if col not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))
    conn.commit()
    return conn


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM runtime_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn, key, value):
    conn.execute(
        "INSERT INTO runtime_state(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    conn.commit()
