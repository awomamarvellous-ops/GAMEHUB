"""ASTRA entry point: wires everything together and never stops on a transient error."""
import logging
import sys
import time

from astra_backup import BackupManager
from astra_bot import Bot
from astra_brokers import DemoBroker, SimBroker
from astra_config import VERSION, ConfigError, load_env_file, load_settings
from astra_db import connect
from astra_exchange import DemoClient, ExchangeError
from astra_guard import AccountGuard
from astra_health import start_health_server, start_self_ping
from astra_market import MultiSourceClient
from astra_safety import validate_safety
from astra_tg import TelegramAPI

log = logging.getLogger("astra")


def build_broker(settings, conn):
    """Returns (broker, note, guard). The guard exists only for the Bybit demo account."""
    if settings.exchange.environment == "exchange_demo":
        if settings.bybit_key and settings.bybit_secret:
            client = DemoClient(settings.bybit_key, settings.bybit_secret)
            guard = AccountGuard(conn, client)
            return DemoBroker(conn, settings.strategy.version, client, guard=guard), "", guard
        return SimBroker(conn, settings.strategy.version), \
            "Bybit demo keys not set, so Astra is using its own simulation.", None
    return SimBroker(conn, settings.strategy.version), "", None


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s")
    load_env_file()
    try:
        settings = load_settings()
        validate_safety(settings)
    except ConfigError as exc:
        log.error("Configuration problem: %s", exc)
        sys.exit(1)
    if not settings.telegram_token:
        log.error("TELEGRAM_BOT_TOKEN is not set.")
        sys.exit(1)

    start_health_server(settings.port)          # first, so the host sees the service is alive
    start_self_ping(settings.public_url)

    api = TelegramAPI(settings.telegram_token)
    delay = 5
    while True:
        try:
            me = api.call("getMe")
            api.call("deleteWebhook")
            log.info("Connected as @%s", me.get("username"))
            break
        except ExchangeError as exc:
            log.warning("%s - retrying in %ss", exc, delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)

    backup = BackupManager(api, settings.owner_id, settings.backup_enabled)
    restore_note = backup.restore_if_missing(settings.db_path)
    log.info("Database: %s", restore_note)
    conn = connect(settings.db_path)
    backup.attach(conn)

    broker, broker_note, guard = build_broker(settings, conn)
    bot = Bot(settings, conn, api, MultiSourceClient(), broker, backup, guard)
    bot.say("ASTRA v%s is online - %s.\nDatabase: %s.%s\nSend /status or /help" % (
        VERSION, broker.label, restore_note, ("\n" + broker_note) if broker_note else ""))
    log.info("Astra is running.")
    while True:
        try:
            bot.poll()
        except Exception:
            log.exception("main loop error (continuing)")
            time.sleep(5)


if __name__ == "__main__":
    main()
