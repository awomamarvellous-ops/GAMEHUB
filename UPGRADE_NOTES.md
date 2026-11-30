# Upgrading from v1.0.x to v1.1.0
Replace/add these files in your GitHub repo (same names overwrite): astra_config.py, astra_safety.py, astra_db.py,
astra_risk.py, astra_exchange.py, astra_brokers.py, astra_bot.py, main.py, config.yaml, README.md, test_astra.py
and add the NEW files astra_guard.py, astra_reconcile.py, astra_stats.py. Render redeploys by itself.
Your database upgrades automatically. Environment variables stay the same. After it restarts send /status
(it should say v1.1.0), then /verify and /reconcile.
