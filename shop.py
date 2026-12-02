"""Shop on WhatsApp: payment plans (full / installments / rent), an orders hub for you, automatic reminders.
Customers are sent to a WhatsApp number to pay and collect. You confirm each payment here, and the bot does the rest."""
import asyncio, math
from datetime import timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton as B, InlineKeyboardMarkup as M
from sqlalchemy import select, update, func
from bot import bot, kb, show, esc, safe_send, need, Throttle, cached, feature_on, notify, restore_stock, mark_valid, notify_valid, _C
from config import settings
from db import *
from perms import audit, can
from services import move, deliver

sr = Router(); sr.message.middleware(Throttle()); sr.callback_query.middleware(Throttle())
LAGOS = ZoneInfo("Africa/Lagos")
n_ = lambda v: f"₦{v:,}"
DOWN_PCT = 50                                   # an installment plan needs at least this much up front
PLAN = {"full": "💵 Full payment", "installment": "📅 Installments", "rent": "🔁 Rental"}
STAT = {"AWAITING_PAYMENT": "🕓 Awaiting payment", "INSTALLMENT_ACTIVE": "📅 Installment running", "INSTALLMENT_OVERDUE": "⚠️ Installment overdue", "RENTED": "🔁 On rent",
        "RENT_OVERDUE": "⚠️ Rental overdue", "PAYMENT_CONFIRMED": "✅ Paid", "COMPLETED": "✅ Completed", "CANCELLED": "🚫 Cancelled", "EXPIRED": "⌛ Expired", "DEFAULTED": "🚫 Defaulted",
        "RETURNED": "↩️ Returned", "PAYMENT_SUBMITTED": "⏳ Payment being checked", "UNDER_REVIEW": "⏳ Payment being checked", "PAYMENT_REJECTED": "❌ Payment rejected"}
date_ = lambda d: d.astimezone(LAGOS).strftime("%d %b %Y")

# ---------------- WhatsApp numbers ----------------
async def _contacts():
    async with Session() as s: return (await s.scalars(select(WaContact).where(WaContact.active).order_by(WaContact.id))).all()
async def contacts_for(purpose):
    return [x for x in await cached("wa", 10, _contacts) if x.purpose in (purpose, "all")]
def wa_url(number, text): return f"https://wa.me/{number}?text={quote(text)}"
async def wa_mode(pid):
    async with Session() as s:
        p = await s.get(Product, pid); on = await feature_on(s, "shop_whatsapp")
    return bool(on and p and p.method == "bank" and await contacts_for("shop"))
def wa_text(o, kind):
    if kind == "balance": return f"Hello GAMEHUB! I want to pay my balance of {n_(o.amount - o.paid_amount)} for order {o.ref} ({o.product_name})."
    if kind == "renew": return f"Hello GAMEHUB! I want to renew my rental for order {o.ref} ({o.product_name})."
    return (f"Hello GAMEHUB! Order {o.ref}: {o.product_name}. Plan: {PLAN[o.plan]}. Amount: {n_(o.amount)}."
            + (f" I will pay at least {n_(math.ceil(o.amount * DOWN_PCT / 100))} now." if o.plan == "installment" else ""))
async def wa_btn(o, kind):
    cs = await contacts_for("shop")
    if not cs: return None
    x = next((y for y in cs if y.id == o.wa_id), cs[o.id % len(cs)])
    return B(text="💬 Continue on WhatsApp", url=wa_url(x.number, wa_text(o, kind)))
async def staff(s, perm): return {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == perm)))

# ---------------- customer: choose how to pay ----------------
async def buy_plans(c: CallbackQuery):
    pid = int(c.data[4:])
    async with Session() as s: p = await s.get(Product, pid)
    if not p or p.status != "published" or (p.stock is not None and p.stock <= 0): return await c.answer("Sorry, this item is sold out.", show_alert=True)
    rows = [[(f"💵 Pay in full · {n_(p.price)}", f"bp:{pid}:full")]]
    if p.allow_inst: rows.append([(f"📅 Installments · {n_(math.ceil(p.price * DOWN_PCT / 100))} to start", f"bp:{pid}:installment")])
    if p.rent_price: rows.append([(f"🔁 Rent · {n_(p.rent_price)} for {p.rent_days or 1} day(s)", f"bp:{pid}:rent")])
    await show(c, f"🛒 <b>{esc(p.name)}</b>\nHow would you like to pay?" + (f"\n\n📅 Installments: pay at least {DOWN_PCT}% now and finish within {p.inst_days or 30} days." if p.allow_inst else ""), kb(rows + [[("⬅️ Back", f"p:{pid}")]]))
@sr.callback_query(F.data.startswith("bp:"))
async def bp(c: CallbackQuery):
    _, pid, plan = c.data.split(":"); fresh = False
    async with Session() as s, s.begin():
        p = await s.get(Product, int(pid))
        if not p or p.status != "published" or plan not in PLAN or (plan == "installment" and not p.allow_inst) or (plan == "rent" and not p.rent_price): return await c.answer("Not available.", show_alert=True)
        o = (await s.scalars(select(Order).where(Order.user_id == c.from_user.id, Order.product_id == p.id, Order.plan == plan, Order.status == "AWAITING_PAYMENT"))).first()
        if o is None:                         # a repeated tap reuses the open order
            if p.stock is not None:
                got = await s.execute(update(Product).where(Product.id == p.id, Product.stock > 0).values(stock=Product.stock - 1))
                if got.rowcount != 1: return await c.answer("Sorry, this item just sold out.", show_alert=True)
            cs = await contacts_for("shop")
            o = Order(user_id=c.from_user.id, product_id=p.id, product_name=p.name, amount=p.rent_price if plan == "rent" else p.price, cost=0 if plan == "rent" else p.cost, currency="NGN", plan=plan)
            s.add(o); await s.flush(); o.ref = f"GH-{now().year}-{o.id:06d}"; o.wa_id = cs[o.id % len(cs)].id if cs else None; fresh = True
            await audit(s, c.from_user.id, "order.create", o.ref, {"plan": plan}); ids = await staff(s, "orders.manage")
    if fresh: await notify(ids, "order", f"{o.ref} · {esc(o.product_name)} · {PLAN[plan]} · {n_(o.amount)}\nCustomer: {esc(c.from_user.full_name)} (<code>{c.from_user.id}</code>)", ("Open", f"od:{o.id}"), ("📥 Orders", "oh"))
    info = {"full": f"Pay <b>{n_(o.amount)}</b> in full.", "installment": f"Pay at least <b>{n_(math.ceil(o.amount * DOWN_PCT / 100))}</b> now ({DOWN_PCT}%). The rest is due within {p.inst_days or 30} days.",
            "rent": f"Rental fee <b>{n_(o.amount)}</b> covers {p.rent_days or 1} day(s)."}[plan]
    b = await wa_btn(o, "new")
    await show(c, f"🛒 <b>Order {o.ref}</b>\n{esc(o.product_name)} · {PLAN[plan]}\n\n{info}\n\nTap below to pay and finish on WhatsApp. We confirm your payment here and you will get a message.",
               M(inline_keyboard=([[b]] if b else []) + [[B(text="📦 My orders", callback_data="my"), B(text="🛍 Shop", callback_data="mk")]]))

# ---------------- customer: my orders ----------------
@sr.callback_query(F.data == "my")
async def my(c: CallbackQuery):
    async with Session() as s: os_ = (await s.scalars(select(Order).where(Order.user_id == c.from_user.id).order_by(Order.id.desc()).limit(15))).all()
    await show(c, "📦 <b>My orders</b>" if os_ else "No orders yet. Pick something in the shop.", kb([[(f"{o.ref[-6:]} · {o.product_name[:20]} · {STAT.get(o.status, o.status)}", f"myo:{o.id}")] for o in os_] + [[("⬅️ Back", "home")]]))
@sr.callback_query(F.data.startswith("myo:"))
async def myo(c: CallbackQuery):
    async with Session() as s: o = await s.get(Order, int(c.data[4:]))
    if not o or o.user_id != c.from_user.id: return await c.answer("Not found.", show_alert=True)
    t = f"🧾 <b>{o.ref}</b> · {STAT.get(o.status, o.status)}\n{esc(o.product_name)} · {PLAN.get(o.plan, '')}\nTotal {n_(o.amount)}"
    if o.plan == "installment" and o.paid_amount: t += f"\nPaid {n_(o.paid_amount)} · Balance <b>{n_(o.amount - o.paid_amount)}</b>"
    if o.due_at and o.status in ("INSTALLMENT_ACTIVE", "INSTALLMENT_OVERDUE", "RENTED", "RENT_OVERDUE"): t += f"\n⏰ {'Ends' if o.plan == 'rent' else 'Due'}: {date_(o.due_at)}"
    kind = {"AWAITING_PAYMENT": "new", "INSTALLMENT_ACTIVE": "balance", "INSTALLMENT_OVERDUE": "balance", "RENTED": "renew", "RENT_OVERDUE": "renew"}.get(o.status)
    b = await wa_btn(o, kind) if kind else None
    await show(c, t, M(inline_keyboard=([[b]] if b else []) + [[B(text="⬅️ Back", callback_data="my")]]))

# ---------------- admin: orders hub ----------------
GROUPS_ = [("AWAITING_PAYMENT", "🕓 Awaiting payment"), ("INSTALLMENT_ACTIVE", "📅 Installments running"), ("INSTALLMENT_OVERDUE", "⚠️ Installments overdue"),
           ("RENTED", "🔁 Active rentals"), ("RENT_OVERDUE", "⚠️ Rentals overdue"), ("COMPLETED", "✅ Completed")]
@sr.callback_query(F.data == "oh")
async def oh(c: CallbackQuery):
    if not await need(c, "orders.manage"): return
    async with Session() as s: cnt = dict((await s.execute(select(Order.status, func.count()).where(Order.status.in_([g for g, _ in GROUPS_])).group_by(Order.status))).all())
    items = [(f"{lab} ({cnt.get(k, 0)})" if cnt.get(k) else lab, f"ol:{k}") for k, lab in GROUPS_]
    await show(c, "🧾 <b>Orders</b>\nEach group is separate, so nothing gets mixed up.", kb([items[i:i + 2] for i in range(0, len(items), 2)] + [[("⬅️ Back", "adm")]]))
@sr.callback_query(F.data.startswith("ol:"))
async def ol(c: CallbackQuery):
    if not await need(c, "orders.manage"): return
    st = c.data[3:]
    async with Session() as s:
        q = select(Order).where(Order.status == st)
        q = q.order_by(Order.due_at.asc().nulls_last(), Order.id) if st != "COMPLETED" and st != "AWAITING_PAYMENT" else q.order_by(Order.id.desc())
        os_ = (await s.scalars(q.limit(25))).all()
    await show(c, f"{dict(GROUPS_).get(st, st)}" if os_ else "Nothing here. 🎉", kb([[(f"{o.ref[-6:]} · {o.product_name[:16]} · {n_(o.amount - o.paid_amount)}" + (f" · {o.due_at.astimezone(LAGOS):%d %b}" if o.due_at else ""), f"od:{o.id}")] for o in os_] + [[("⬅️ Back", "oh")]]))
@sr.callback_query(F.data.startswith("od:"))
async def od(c: CallbackQuery):
    if not await need(c, "orders.manage"): return
    async with Session() as s:
        o = await s.get(Order, int(c.data[3:])); u = await s.get(User, o.user_id)
        pays = (await s.scalars(select(OrderPayment).where(OrderPayment.order_id == o.id).order_by(OrderPayment.id.desc()).limit(5))).all()
    left = o.amount - o.paid_amount
    t = (f"🧾 <b>{o.ref}</b> · {STAT.get(o.status, o.status)}\n{esc(o.product_name)} · {PLAN.get(o.plan, '')}\nCustomer: {esc(u.name or '')} (<code>{u.tg_id}</code>)\n"
         f"Total {n_(o.amount)} · Paid {n_(o.paid_amount)} · Left {n_(left)}")
    if o.due_at: t += f"\n⏰ {'Ends' if o.plan == 'rent' else 'Due'}: {date_(o.due_at)}"
    if pays: t += "\n\n" + "\n".join(f"• {n_(x.amount)} {x.kind} · {x.at.astimezone(LAGOS):%d %b}" for x in pays)
    rows = []; st = o.status
    if st == "AWAITING_PAYMENT": rows += [[("✅ Payment received", f"oc:{o.id}:first")], [("🚫 Cancel order", f"ocn:{o.id}")]]
    if st in ("INSTALLMENT_ACTIVE", "INSTALLMENT_OVERDUE"): rows += [[("➕ Record payment", f"oc:{o.id}:more"), ("⏳ Extend deadline", f"oext:{o.id}")], [("🚫 Mark defaulted", f"odef:{o.id}")]]
    if st in ("RENTED", "RENT_OVERDUE"): rows += [[("🔁 Renewed (paid again)", f"oc:{o.id}:renew"), ("↩️ Returned", f"oret:{o.id}")]]
    rows.append([("💬 Message customer", f"rp:{o.user_id}")])
    await show(c, t, kb(rows + [[("⬅️ Back", "oh")]]))

# ---------------- admin: record a payment received on WhatsApp ----------------
class OA(StatesGroup): amt = State(); days = State()
@sr.callback_query(F.data.startswith("oc:"))
async def oc(c: CallbackQuery, state: FSMContext):
    if not await need(c, "payments.confirm"): return
    _, oid, mode = c.data.split(":")
    async with Session() as s: o = await s.get(Order, int(oid))
    if mode == "renew":
        await c.message.answer(f"Did the renewal payment of {n_(o.amount)} arrive on WhatsApp?", reply_markup=kb([[("Yes, it arrived", f"ocf:{oid}:renew:{o.amount}"), ("Cancel", "oh")]])); return await c.answer()
    hint = (f"between {n_(math.ceil(o.amount * DOWN_PCT / 100))} ({DOWN_PCT}%) and {n_(o.amount)}" if (mode == "first" and o.plan == "installment") else f"exactly {n_(o.amount)}" if mode == "first" else f"up to {n_(o.amount - o.paid_amount)}")
    await state.update_data(oid=int(oid), mode=mode); await state.set_state(OA.amt); await c.message.answer(f"How much did the customer pay on WhatsApp? ({hint})"); await c.answer()
@sr.message(OA.amt, F.text)
async def oa_amt(m: Message, state: FSMContext):
    if not m.text.replace(",", "").isdigit() or int(m.text.replace(",", "")) <= 0: return await m.answer("Send a whole number.")
    d = await state.get_data(); amt = int(m.text.replace(",", "")); await state.set_state(None)
    await m.answer(f"Did {n_(amt)} actually arrive?", reply_markup=kb([[("Yes, it arrived", f"ocf:{d['oid']}:{d['mode']}:{amt}"), ("Cancel", "oh")]]))
async def apply_payment(s, o, amt, by, mode):
    """The one place money is recorded. Returns (error, event, affiliate)."""
    p = await s.get(Product, o.product_id); t = now()
    if mode == "first":
        if o.status != "AWAITING_PAYMENT": return "This order is not awaiting payment.", None, None
        if o.plan == "installment":
            lo = math.ceil(o.amount * DOWN_PCT / 100)
            if not lo <= amt <= o.amount: return f"Installments need at least {n_(lo)} ({DOWN_PCT}%) and at most {n_(o.amount)}.", None, None
        elif amt != o.amount: return f"The amount must be exactly {n_(o.amount)}.", None, None
        kind = "rent" if o.plan == "rent" else "down" if (o.plan == "installment" and amt < o.amount) else "full"
        if o.plan == "rent": ok, ev = await move(s, o.id, "AWAITING_PAYMENT", "RENTED", paid_amount=amt, due_at=t + timedelta(days=p.rent_days or 1), remind_state=0), "rent_start"
        elif amt < o.amount: ok, ev = await move(s, o.id, "AWAITING_PAYMENT", "INSTALLMENT_ACTIVE", paid_amount=amt, due_at=t + timedelta(days=p.inst_days or 30), remind_state=0), "plan_start"
        else: ok, ev = await move(s, o.id, "AWAITING_PAYMENT", "PAYMENT_CONFIRMED", paid_amount=amt), "paid"
        if not ok: return "Already handled.", None, None
        s.add(OrderPayment(order_id=o.id, amount=amt, kind=kind, by=by)); aff = await mark_valid(s, o.user_id, "shop")
    elif mode == "more":
        if o.status not in ("INSTALLMENT_ACTIVE", "INSTALLMENT_OVERDUE"): return "No installment is running on this order.", None, None
        bal = o.amount - o.paid_amount
        if not 0 < amt <= bal: return f"The amount must be between ₦1 and {n_(bal)}.", None, None
        s.add(OrderPayment(order_id=o.id, amount=amt, kind="installment", by=by)); aff = None
        if amt == bal: ok, ev = await move(s, o.id, o.status, "PAYMENT_CONFIRMED", paid_amount=o.paid_amount + amt), "plan_done"
        else:
            r = await s.execute(update(Order).where(Order.id == o.id, Order.status == o.status).values(paid_amount=o.paid_amount + amt, updated_at=t)); ok, ev = r.rowcount == 1, "plan_paid"
        if not ok: return "Already handled.", None, None
    else:                                           # renew a rental
        if o.status not in ("RENTED", "RENT_OVERDUE"): return "This order is not on rent.", None, None
        if amt != o.amount: return f"A renewal is exactly {n_(o.amount)}.", None, None
        base = max(o.due_at or t, t)
        r = await s.execute(update(Order).where(Order.id == o.id, Order.status.in_(["RENTED", "RENT_OVERDUE"])).values(status="RENTED", due_at=base + timedelta(days=p.rent_days or 1), remind_state=0, paid_amount=Order.paid_amount + amt, updated_at=t))
        if r.rowcount != 1: return "Already handled.", None, None
        s.add(OrderPayment(order_id=o.id, amount=amt, kind="rent", by=by)); ev, aff = "rent_renew", None
    await audit(s, by, f"order.{ev}", o.ref, {"amount": amt})
    if ev in ("paid", "plan_done"): await s.refresh(o); await deliver(bot, s, o)      # delivery content, or a payment-confirmed message
    return None, ev, aff
@sr.callback_query(F.data.startswith("ocf:"))
async def ocf(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, oid, mode, amt = c.data.split(":"); oid, amt = int(oid), int(amt)
    try:
        async with Session() as s, s.begin():
            o = await s.get(Order, oid, with_for_update=True)
            err, ev, aff = await apply_payment(s, o, amt, c.from_user.id, mode)
            if err: return await c.answer(err, show_alert=True)
            ids = await staff(s, "orders.manage")
    except Exception as e: return await c.message.answer(f"That did not go through, nothing was changed. ({esc(str(e))[:120]})")
    async with Session() as s: o = await s.get(Order, oid)
    left = o.amount - o.paid_amount
    msg = {"rent_start": f"✅ Rental confirmed for <b>{esc(o.product_name)}</b>. It ends on {date_(o.due_at) if o.due_at else ''}." ,
           "plan_start": f"✅ We received {n_(amt)} for <b>{esc(o.product_name)}</b>. Balance {n_(left)}, due by {date_(o.due_at) if o.due_at else ''}.",
           "plan_paid": f"✅ We received {n_(amt)}. Balance {n_(left)}, due by {date_(o.due_at) if o.due_at else ''}.",
           "plan_done": f"🎉 Your installment plan for <b>{esc(o.product_name)}</b> is fully paid. Thank you!",
           "rent_renew": f"✅ Rental renewed. It now ends on {date_(o.due_at) if o.due_at else ''}.", "paid": None}.get(ev)
    if msg:
        kind = {"plan_start": "balance", "plan_paid": "balance", "rent_start": "renew", "rent_renew": "renew"}.get(ev); b = await wa_btn(o, kind) if kind else None
        await safe_send(bot, o.user_id, text=msg, reply_markup=M(inline_keyboard=[[b]]) if b else None)
    if ev == "plan_done": await notify(ids, "plan_done", f"{o.ref} · {esc(o.product_name)} · fully paid {n_(o.amount)}", ("Open", f"od:{o.id}"), ("📥 Completed", "ol:COMPLETED"))
    if aff: await notify_valid(aff)
    await c.message.answer("Recorded.", reply_markup=kb([[("🧾 Back to order", f"od:{oid}")]])); await c.answer()
@sr.callback_query(F.data.startswith("ocn:"))
async def ocn(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    oid = int(c.data[4:])
    async with Session() as s, s.begin():
        o = await s.get(Order, oid)
        if not await move(s, oid, "AWAITING_PAYMENT", "CANCELLED"): return await c.answer("Already handled.", show_alert=True)
        await restore_stock(s, o); await audit(s, c.from_user.id, "order.cancel", o.ref)
    await safe_send(bot, o.user_id, text=f"🚫 Your order {o.ref} was cancelled."); await c.answer("Cancelled"); await oh(c)
@sr.callback_query(F.data.startswith("oret:"))
async def oret(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    oid = int(c.data[5:])
    async with Session() as s, s.begin():
        o = await s.get(Order, oid)
        if not await move(s, oid, o.status, "RETURNED"): return await c.answer("Already handled.", show_alert=True)
        await restore_stock(s, o); await audit(s, c.from_user.id, "order.returned", o.ref)
    await safe_send(bot, o.user_id, text=f"↩️ Thank you. {esc(o.product_name)} is marked as returned."); await c.answer("Marked returned"); await oh(c)
@sr.callback_query(F.data.startswith("odef:"))
async def odef(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    await c.message.answer("Mark this installment plan as defaulted? The item goes back on sale.", reply_markup=kb([[("Yes, defaulted", f"odef2:{c.data[5:]}"), ("Cancel", "oh")]])); await c.answer()
@sr.callback_query(F.data.startswith("odef2:"))
async def odef2(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    oid = int(c.data[6:])
    async with Session() as s, s.begin():
        o = await s.get(Order, oid)
        if o.status not in ("INSTALLMENT_ACTIVE", "INSTALLMENT_OVERDUE") or not await move(s, oid, o.status, "DEFAULTED"): return await c.answer("Already handled.", show_alert=True)
        await restore_stock(s, o); await audit(s, c.from_user.id, "order.defaulted", o.ref)
    await safe_send(bot, o.user_id, text=f"🚫 Your installment plan for {esc(o.product_name)} has been closed. Please contact us on WhatsApp."); await c.answer("Closed"); await oh(c)
@sr.callback_query(F.data.startswith("oext:"))
async def oext(c: CallbackQuery, state: FSMContext):
    if not await need(c, "payments.confirm"): return
    await state.update_data(oid=int(c.data[5:])); await state.set_state(OA.days); await c.message.answer("Extend the deadline by how many days?"); await c.answer()
@sr.message(OA.days, F.text)
async def oa_days(m: Message, state: FSMContext):
    if not m.text.isdigit() or not 1 <= int(m.text) <= 120: return await m.answer("Send a number of days from 1 to 120.")
    d = await state.get_data(); days = int(m.text)
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "payments.confirm"): return await m.answer("Access denied")
        o = await s.get(Order, d["oid"])
        if o.status not in ("INSTALLMENT_ACTIVE", "INSTALLMENT_OVERDUE"): await state.clear(); return await m.answer("No installment is running on this order.")
        if o.status == "INSTALLMENT_OVERDUE": await move(s, o.id, "INSTALLMENT_OVERDUE", "INSTALLMENT_ACTIVE")
        r = await s.execute(update(Order).where(Order.id == o.id).values(due_at=max(o.due_at or now(), now()) + timedelta(days=days), remind_state=0)); await audit(s, m.from_user.id, "order.extend", o.ref, {"days": days})
    await state.clear(); await safe_send(bot, o.user_id, text=f"⏳ Good news: the deadline for {esc(o.product_name)} was extended by {days} days.")
    await m.answer("Extended.", reply_markup=kb([[("🧾 Back to order", f"od:{o.id}")]]))

# ---------------- automatic reminders and expiry (runs in the background loop) ----------------
async def plan_job():
    t = now()
    async with Session() as s: ids = await staff(s, "orders.manage")
    for st, over, what in (("INSTALLMENT_ACTIVE", "INSTALLMENT_OVERDUE", "installment"), ("RENTED", "RENT_OVERDUE", "rental")):
        for level, horizon, when in ((2, timedelta(days=1), "tomorrow"), (1, timedelta(days=3), "in 3 days")):
            async with Session() as s, s.begin():
                os_ = (await s.scalars(select(Order).where(Order.status == st, Order.due_at > t, Order.due_at <= t + horizon, Order.remind_state < level).limit(500))).all()
                for o in os_: o.remind_state = level
            for o in os_:
                b = await wa_btn(o, "renew" if st == "RENTED" else "balance")
                txt = (f"⏰ Your rental of <b>{esc(o.product_name)}</b> ends {when}. Renew or return it." if st == "RENTED" else f"⏰ Your installment for <b>{esc(o.product_name)}</b> is due {when}. Balance {n_(o.amount - o.paid_amount)}.")
                await safe_send(bot, o.user_id, text=txt, reply_markup=M(inline_keyboard=[[b]]) if b else None); await asyncio.sleep(0.05)
        moved = []
        async with Session() as s, s.begin():
            for o in (await s.scalars(select(Order).where(Order.status == st, Order.due_at <= t).limit(500))).all():
                if await move(s, o.id, st, over): moved.append(o)
        for o in moved:
            b = await wa_btn(o, "renew" if st == "RENTED" else "balance")
            await safe_send(bot, o.user_id, text=(f"⚠️ Your rental of <b>{esc(o.product_name)}</b> has ended. Please return it or renew on WhatsApp." if st == "RENTED"
                            else f"⚠️ Your installment plan for <b>{esc(o.product_name)}</b> has expired with {n_(o.amount - o.paid_amount)} unpaid. Please contact us on WhatsApp."), reply_markup=M(inline_keyboard=[[b]]) if b else None)
            await notify(ids, "rent_late" if st == "RENTED" else "plan_late", f"{o.ref} · {esc(o.product_name)} · customer <code>{o.user_id}</code> · unpaid {n_(o.amount - o.paid_amount)}", ("Open", f"od:{o.id}"), ("📥 Overdue", f"ol:{over}")); await asyncio.sleep(0.05)

# ---------------- admin: WhatsApp numbers ----------------
class WN(StatesGroup): label = State(); number = State()
NEXT_P = {"all": "sell", "sell": "shop", "shop": "all"}
@sr.callback_query(F.data == "wal")
async def wal(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    async with Session() as s: cs = (await s.scalars(select(WaContact).order_by(WaContact.id))).all()
    await show(c, "💬 <b>WhatsApp numbers</b>\nCustomers are sent to these numbers. <b>all</b> = used for selling and for shop orders; <b>sell</b> or <b>shop</b> = only that. Shop orders are spread across the shop numbers.",
               kb([[(f"{'🟢' if x.active else '⚪'} {x.label} · {x.purpose}", f"wam:{x.id}")] for x in cs] + [[("➕ Add number", "wan")], [("⬅️ Back", "ag:settings")]]))
@sr.callback_query(F.data == "wan")
async def wan(c: CallbackQuery, state: FSMContext):
    if not await need(c, "settings.edit"): return
    await state.set_state(WN.label); await c.message.answer("A name for this number? Example: Sales 1"); await c.answer()
@sr.message(WN.label, F.text)
async def wn1(m: Message, state: FSMContext): await state.update_data(label=m.text[:40]); await state.set_state(WN.number); await m.answer("The WhatsApp number with country code, digits only. Example: 2348012345678")
@sr.message(WN.number, F.text)
async def wn2(m: Message, state: FSMContext):
    num = "".join(ch for ch in m.text if ch.isdigit())
    if not 8 <= len(num) <= 15: return await m.answer("That does not look right. Send the full number with country code, like 2348012345678.")
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "settings.edit"): return await m.answer("Access denied")
        s.add(WaContact(label=d["label"], number=num)); await audit(s, m.from_user.id, "wa.add", num)
    _C.pop("wa", None); await state.clear(); await m.answer("Added. Tap it in the list to change what it is used for.", reply_markup=kb([[("💬 WhatsApp numbers", "wal")]]))
@sr.callback_query(F.data.startswith("wam:"))
async def wam(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    async with Session() as s: x = await s.get(WaContact, int(c.data[4:]))
    await show(c, f"💬 <b>{esc(x.label)}</b>\n+{x.number}\nUsed for: <b>{x.purpose}</b> · {'active' if x.active else 'off'}", M(inline_keyboard=[
        [B(text="🔗 Test the link", url=wa_url(x.number, "Test from GAMEHUB"))], [B(text="🟢 Turn on/off", callback_data=f"wat:{x.id}"), B(text="🔀 Change use", callback_data=f"wap:{x.id}")],
        [B(text="🗑 Delete", callback_data=f"wad:{x.id}")], [B(text="⬅️ Back", callback_data="wal")]]))
@sr.callback_query(F.data.startswith(("wat:", "wap:", "wad:")))
async def wa_act(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    act, wid = c.data[:3], int(c.data[4:])
    async with Session() as s, s.begin():
        x = await s.get(WaContact, wid)
        if act == "wat": x.active = not x.active
        elif act == "wap": x.purpose = NEXT_P[x.purpose]
        else: await s.delete(x)
        await audit(s, c.from_user.id, f"wa.{act}", wid)
    _C.pop("wa", None); await (wal(c) if act == "wad" else wam(c))
