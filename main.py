import asyncio, collections, hmac, logging, time
from contextlib import asynccontextmanager
from datetime import timedelta
from fastapi import FastAPI, Header, HTTPException, Request
from sqlalchemy import select, delete, func
from aiogram.types import Update
from bot import bot, dp, restore_stock, kb
import arena, extras, shop
dp.include_router(arena.ar); dp.include_router(shop.sr); dp.include_router(extras.xr)
from config import settings, public_url
from db import init_db, engine, Session, Order, TEntry, MPay, Match, Setting, now
from services import move, safe_send

logging.basicConfig(level=logging.INFO)
last_remind = 0.0
SEM = asyncio.Semaphore(100)                      # at most 100 updates processed at the same moment
LOCKS = [asyncio.Lock() for _ in range(256)]    # one user's taps are handled in order, never in parallel
TASKS = set()
SEEN = collections.OrderedDict()      # recent update ids, so a Telegram retry is never processed twice

async def remind():
    """Nudge the owner about manual work that is waiting (payments, verification, payouts)."""
    global last_remind
    old = now() - timedelta(minutes=30)
    async with Session() as s:
        pay = await s.scalar(select(func.count()).select_from(Order).where(Order.status.in_(["PAYMENT_SUBMITTED", "UNDER_REVIEW"]), Order.updated_at < old))
        pay += await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.status == "submitted"))
        pay += await s.scalar(select(func.count()).select_from(MPay).where(MPay.status == "submitted"))
        ver = await s.scalar(select(func.count()).select_from(Match).where(Match.status.in_(["VERIFYING", "DISPUTED"])))
        due = await s.scalar(select(func.count()).select_from(Match).where(Match.payout_status == "due")) + await s.scalar(select(func.count()).select_from(MPay).where(MPay.status == "refund_due"))
    if pay + ver + due and time.monotonic() - last_remind > 3600:
        last_remind = time.monotonic()
        await safe_send(bot, settings.owner_id, text=f"⏰ <b>Waiting on you</b>\n💳 Payments to check: {pay}\n🔎 Matches to verify/resolve: {ver}\n💸 Payouts/refunds due: {due}", reply_markup=kb([[("Open admin", "adm")]]))

async def daily_backup():
    async with Session() as s:
        row = await s.get(Setting, "last_backup")
        if row and now() - __import__("datetime").datetime.fromisoformat(row.value) < timedelta(hours=24): return
    await extras.send_backup(settings.owner_id, "💾 Daily backup")
    async with Session() as s, s.begin():
        row = await s.get(Setting, "last_backup")
        if row: row.value = now().isoformat()
        else: s.add(Setting(key="last_backup", value=now().isoformat()))

async def housekeeping():
    while True:
        try:
            async with Session() as s, s.begin():
                for o in (await s.scalars(select(Order).where(Order.status == "AWAITING_PAYMENT", Order.created_at < now() - timedelta(hours=24)))).all():
                    if await move(s, o.id, "AWAITING_PAYMENT", "EXPIRED"): await restore_stock(s, o)
                await s.execute(delete(TEntry).where(TEntry.status == "pending", TEntry.created_at < now() - timedelta(hours=3)))
            await arena.sweep(); await remind(); await daily_backup(); await extras.affiliate_job(); await extras.retention_job(); await shop.plan_job()
        except Exception: logging.exception("housekeeping")
        await asyncio.sleep(600)

@asynccontextmanager
async def lifespan(app):
    await init_db()
    await bot.set_webhook(f"{public_url()}/webhook", secret_token=settings.webhook_secret, allowed_updates=dp.resolve_used_update_types())
    task = asyncio.create_task(housekeeping())
    yield
    task.cancel(); await bot.session.close(); await engine.dispose()

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

async def handle(upd):
    try:
        ev = getattr(upd, upd.event_type, None); uid = getattr(getattr(ev, "from_user", None), "id", 0) or 0
    except Exception: uid = 0
    async with LOCKS[uid % 256]:
        async with SEM:
            try: await dp.feed_update(bot, upd)
            except Exception: logging.exception("update failed")

@app.post("/webhook")
async def webhook(req: Request, x_telegram_bot_api_secret_token: str | None = Header(None)):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", settings.webhook_secret):
        raise HTTPException(403)
    upd = Update.model_validate(await req.json(), context={"bot": bot})
    if upd.update_id in SEEN: return {"ok": True}
    SEEN[upd.update_id] = 1
    if len(SEEN) > 3000: SEEN.popitem(last=False)
    t = asyncio.create_task(handle(upd)); TASKS.add(t); t.add_done_callback(TASKS.discard)   # answer Telegram at once, work in the background
    return {"ok": True}

@app.get("/health")
async def health(): return {"ok": True}
