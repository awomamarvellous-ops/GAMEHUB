import asyncio, html
from datetime import datetime, timezone
from sqlalchemy import update
from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError
from db import Order, Product, now

# Only these moves are legal. Anything else is rejected.
FLOW = {
 "AWAITING_PAYMENT": {"PAYMENT_SUBMITTED", "PAYMENT_CONFIRMED", "CANCELLED", "EXPIRED", "INSTALLMENT_ACTIVE", "RENTED"},
 "INSTALLMENT_ACTIVE": {"INSTALLMENT_OVERDUE", "PAYMENT_CONFIRMED", "DEFAULTED"}, "INSTALLMENT_OVERDUE": {"INSTALLMENT_ACTIVE", "PAYMENT_CONFIRMED", "DEFAULTED"},
 "RENTED": {"RENT_OVERDUE", "RETURNED"}, "RENT_OVERDUE": {"RENTED", "RETURNED"},
 "PAYMENT_SUBMITTED": {"UNDER_REVIEW", "CANCELLED"},
 "UNDER_REVIEW": {"PAYMENT_CONFIRMED", "PAYMENT_REJECTED"},
 "PAYMENT_CONFIRMED": {"COMPLETED", "REFUND_PENDING"},
 "COMPLETED": {"DISPUTED"}, "DISPUTED": {"REFUND_PENDING"}, "REFUND_PENDING": {"REFUNDED"},
}

async def move(s, order_id: int, frm: str, to: str, **vals) -> bool:
    """Atomic compare-and-set. False means someone else already moved it (no double approval)."""
    if to not in FLOW.get(frm, ()): raise ValueError(f"illegal {frm} -> {to}")
    r = await s.execute(update(Order).where(Order.id == order_id, Order.status == frm)
                        .values(status=to, updated_at=now(), **vals))
    return r.rowcount == 1

async def safe_send(bot, chat_id, method="send_message", **kw):
    for i in range(3):
        try: return await getattr(bot, method)(chat_id, **kw)
        except TelegramRetryAfter as e: await asyncio.sleep(e.retry_after)
        except TelegramForbiddenError: return None       # user blocked the bot
        except Exception:
            if i == 2: raise
            await asyncio.sleep(1 + i)

async def deliver(bot, s, o: Order) -> bool:
    """Deliver exactly once. Runs inside the caller's transaction: if sending fails, nothing is marked delivered."""
    p = await s.get(Product, o.product_id)
    r = await s.execute(update(Order).where(Order.id == o.id, Order.delivered_at.is_(None),
          Order.status == "PAYMENT_CONFIRMED").values(delivered_at=now(), status="COMPLETED", updated_at=now()))
    if r.rowcount != 1: return False
    cap = f"Your order {o.ref}: {html.escape(o.product_name)}"
    if p.delivery_kind == "text": await bot.send_message(o.user_id, f"{cap}\n\n{html.escape(p.delivery_content)}")
    elif p.delivery_kind == "photo": await bot.send_photo(o.user_id, p.delivery_content, caption=cap)
    elif p.delivery_kind == "document": await bot.send_document(o.user_id, p.delivery_content, caption=cap)
    else: await bot.send_message(o.user_id, f"{cap}\n\nPayment confirmed. Our team will contact you to deliver this.")
    return True
