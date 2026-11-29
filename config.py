from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")
    bot_token: str
    owner_id: int            # the ONLY owner. Lives in env, never in the database.
    webhook_secret: str
    base_url: str
    database_url: str
    redis_url: str | None = None

    @field_validator("database_url")
    @classmethod
    def fix_db(cls, v: str) -> str:      # Render gives postgres://, SQLAlchemy async needs the asyncpg driver
        for a in ("postgres://", "postgresql://"):
            if v.startswith(a): return "postgresql+asyncpg://" + v[len(a):]
        return v

settings = Settings()
