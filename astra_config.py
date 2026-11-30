"""Layer 1: typed, immutable configuration (config.yaml + environment variables)."""
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

VERSION = "1.1.0"
ALLOWED_ENVIRONMENTS = ("simulation", "exchange_demo")
ALLOWED_MODES = ("manual", "auto")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ExchangeConfig:
    name: str
    market: str
    environment: str


@dataclass(frozen=True)
class TradingConfig:
    mode: str
    enabled: bool


@dataclass(frozen=True)
class StrategyConfig:
    name: str
    version: str
    timeframe: str
    confirmation_timeframe: str
    minimum_score: int
    min_risk_reward: float


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade_pct: float
    maximum_open_trades: int
    daily_loss_limit_pct: float
    max_open_risk_pct: float = 2.0
    leverage: int = 1


@dataclass(frozen=True)
class SafetyConfig:
    allow_live_trading: bool
    allow_withdrawals: bool
    require_stop_loss: bool


@dataclass(frozen=True)
class Settings:
    exchange: ExchangeConfig
    trading: TradingConfig
    strategy: StrategyConfig
    risk: RiskConfig
    safety: SafetyConfig
    watchlist: tuple
    owner_id: int
    db_path: str
    telegram_token: str
    bybit_key: str
    bybit_secret: str
    port: int
    backup_enabled: bool
    public_url: str


def load_env_file(path=".env"):
    """Optional: read KEY=VALUE lines (handy on a phone). Real env vars win."""
    if os.path.exists(path):
        for line in open(path).read().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def load_settings(path="config.yaml", env=None):
    env = os.environ if env is None else env
    p = Path(path)
    if not p.exists():
        raise ConfigError("Config file not found: %s" % p)
    raw = yaml.safe_load(p.read_text())
    try:
        exchange = dict(raw["exchange"])
        exchange["environment"] = env.get("ASTRA_ENV", exchange["environment"]).strip().lower()
        return Settings(
            exchange=ExchangeConfig(**exchange),
            trading=TradingConfig(**raw["trading"]),
            strategy=StrategyConfig(**raw["strategy"]),
            risk=RiskConfig(**raw["risk"]),
            safety=SafetyConfig(**raw["safety"]),
            watchlist=tuple(raw["watchlist"]),
            owner_id=int(env.get("ASTRA_OWNER_ID", raw["telegram"]["owner_id"])),
            db_path=env.get("ASTRA_DB_PATH", raw["database"]["path"]),
            telegram_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
            bybit_key=env.get("BYBIT_DEMO_API_KEY", "").strip(),
            bybit_secret=env.get("BYBIT_DEMO_API_SECRET", "").strip(),
            port=int(env.get("PORT", "8080")),
            backup_enabled=env.get("ASTRA_BACKUP", "on").strip().lower() != "off",
            public_url=env.get("ASTRA_PUBLIC_URL", env.get("RENDER_EXTERNAL_URL", "")).strip(),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError("Invalid configuration: %r" % (exc,)) from exc
