import asyncio, hmac, logging
from datetime import timedelta
from sqlalchemy import update, delete
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
from aiogram.types import Update
from bot import bot, dp
import arena
dp.include_router(arena.ar)
from config import settings, public_url
from db import init_db, engine, Session, Order, TEntry, now

logging.basicConfig(level=logging.INFO)

async def expire_loop():
    while True:                      # unpaid orders expire after 24 hours
        try:
            async with Session() as s, s.begin():
                await s.execute(update(Order).where(Order.status == "AWAITING_PAYMENT", Order.created_at < now() - timedelta(hours=24))
                                .values(status="EXPIRED", updated_at=now()))
                await s.execute(delete(TEntry).where(TEntry.status == "pending", TEntry.created_at < now() - timedelta(hours=3)))  # free held slots
        except Exception: logging.exception("expiry loop")
        await asyncio.sleep(600)

@asynccontextmanager
async def lifespan(app):
    await init_db()
    await bot.set_webhook(f"{public_url()}/webhook", secret_token=settings.webhook_secret,
                          allowed_updates=dp.resolve_used_update_types())
    task = asyncio.create_task(expire_loop())
    yield
    task.cancel()
    await bot.session.close(); await engine.dispose()

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

@app.post("/webhook")
async def webhook(req: Request, x_telegram_bot_api_secret_token: str | None = Header(None)):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", settings.webhook_secret):
        raise HTTPException(403)
    await dp.feed_update(bot, Update.model_validate(await req.json(), context={"bot": bot}))
    return {"ok": True}

@app.get("/health")
async def health(): return {"ok": True}
