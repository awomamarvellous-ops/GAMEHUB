"""Layer 9: performance analytics. Every number is computed from closed trades only."""
MIN_SAMPLE = 30


def strategy_stats(conn, environment, name=None, baseline=10000.0):
    sql = "SELECT pnl, fees FROM trades WHERE status='closed' AND environment=?"
    args = [environment]
    if name:
        sql += " AND COALESCE(strategy,'trend_momentum')=?"
        args.append(name)
    rows = conn.execute(sql + " ORDER BY closed_at, id", args).fetchall()
    wins = [r["pnl"] for r in rows if r["pnl"] > 0]
    losses = [r["pnl"] for r in rows if r["pnl"] <= 0]
    gross_loss = -sum(losses)
    cum = peak = max_dd = 0.0
    for r in rows:
        cum += r["pnl"]
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    rej_sql = "SELECT COUNT(*) FROM signals WHERE status IN ('rejected','expired')"
    rej_args = []
    if name:
        rej_sql += " AND COALESCE(strategy,'trend_momentum')=?"
        rej_args.append(name)
    return {
        "n": len(rows), "wins": len(wins), "losses": len(losses),
        "win_rate": (len(wins) / len(rows) * 100) if rows else 0.0,
        "avg_win": (sum(wins) / len(wins)) if wins else 0.0,
        "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
        "profit_factor": (sum(wins) / gross_loss) if gross_loss > 0 else None,
        "net": sum(r["pnl"] for r in rows), "fees": sum(r["fees"] for r in rows),
        "max_dd": max_dd, "max_dd_pct": (max_dd / (baseline + peak) * 100) if baseline + peak > 0 else 0.0,
        "rejected": conn.execute(rej_sql, rej_args).fetchone()[0],
    }


def _m(x):
    return ("+" if x >= 0 else "-") + "$%.2f" % abs(x)


def format_stats(title, s):
    if s["n"] == 0:
        return "%s: no closed trades yet (%d rejected signals)" % (title, s["rejected"])
    pf = "%.2f" % s["profit_factor"] if s["profit_factor"] is not None else "n/a"
    text = ("%s: %d trades, win rate %.0f%%\n  avg win %s, avg loss %s, profit factor %s\n"
            "  net after fees %s (fees $%.2f), max drawdown $%.2f (%.1f%%)\n  rejected signals: %d") % (
        title, s["n"], s["win_rate"], _m(s["avg_win"]), _m(s["avg_loss"]), pf,
        _m(s["net"]), s["fees"], s["max_dd"], s["max_dd_pct"], s["rejected"])
    if s["n"] < MIN_SAMPLE:
        text += "\n  only %d trades - too few to judge (need %d+)" % (s["n"], MIN_SAMPLE)
    return text
