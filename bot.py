import asyncio, contextvars, html, time
from datetime import timedelta
from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import SendMessage, SendPhoto, SendVideo, SendDocument, EditMessageText, EditMessageCaption
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage
import logging
from aiogram.types import (ErrorEvent, CallbackQuery, Message, InlineKeyboardButton as B, InlineKeyboardMarkup as M,
                           LabeledPrice, PreCheckoutQuery)
from sqlalchemy import select, delete, func, update
from sqlalchemy.exc import IntegrityError
from config import settings
from db import *
from perms import *
from services import move, deliver, safe_send

bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher(storage=RedisStorage.from_url(settings.redis_url) if settings.redis_url else MemoryStorage())
r = Router(); dp.include_router(r)
# ---- one live menu per chat: when a new menu appears, the old buttons are removed (no scattered buttons) ----
CUR = contextvars.ContextVar("cur", default=0)         # the user whose update is being handled right now
LASTMENU = {}
KEEP = ("paid:", "tp:", "sp:")                          # payment prompts stay tappable until used
def _keeps(mk): return any((b.callback_data or "").startswith(KEEP) for row in mk.inline_keyboard for b in row)
async def _wipe(chat, mid):
    try: await bot.edit_message_reply_markup(chat_id=chat, message_id=mid)
    except Exception: pass
class MenuWipe(BaseRequestMiddleware):
    async def __call__(self, make_request, bot_, method):
        mk = getattr(method, "reply_markup", None); chat = getattr(method, "chat_id", None)
        live = isinstance(mk, M) and isinstance(chat, int) and chat == CUR.get() and not _keeps(mk)
        sending = isinstance(method, (SendMessage, SendPhoto, SendVideo, SendDocument)); editing = isinstance(method, (EditMessageText, EditMessageCaption))
        prev = LASTMENU.get(chat) if live else None
        resp = await make_request(bot_, method)
        if live and (sending or editing):
            res = getattr(resp, "result", resp)        # some aiogram versions return the Message itself, others wrap it
            mid = getattr(res, "message_id", None) if sending else method.message_id
            if not mid: return resp
            if prev and prev != mid: asyncio.create_task(_wipe(chat, prev))
            LASTMENU[chat] = mid
            if len(LASTMENU) > 20000: LASTMENU.clear()
        return resp
bot.session.middleware(MenuWipe())

esc = html.escape
def kb(rows):
    rows = [row for row in rows if row]
    labels = [t for row in rows for t, _ in row]; cbs = [d for row in rows for _, d in row]
    if len(labels) >= 2 and not any(t.startswith("⬅️") for t in labels) and "home" not in cbs and "adm" not in cbs:
        rows = rows + [[("🏠 Home", "home")]]          # every menu always has a way back
    return M(inline_keyboard=[[B(text=t, callback_data=d) for t, d in row] for row in rows])
money = lambda n, c: f"₦{n:,}" if c == "NGN" else f"{n} ★"
HOME = [[("🛍 Marketplace","mk"),("⭐ Featured","feat")],[("🆕 New arrivals","new"),("📦 My orders","my")],
        [("❤️ Favourites","favs"),("💬 Support","sup")],[("📜 Terms","terms")]]

MAINT = [None, 0.0]       # cached maintenance flag
_C = {}
async def cached(key, ttl, fn):
    """Tiny in-memory cache so thousands of users do not each hit the database for the same menu data."""
    v = _C.get(key)
    if v and time.monotonic() - v[0] < ttl: return v[1]
    val = await fn(); _C[key] = (time.monotonic(), val); return val
async def touch(uid):
    try:
        async with Session() as s, s.begin(): await s.execute(update(User).where(User.tg_id == uid).values(last_seen=now()))
    except Exception: logging.exception("last_seen")

CAT = {"stake": "💳 STAKE PAYMENT", "verify": "🔎 MATCH TO VERIFY", "dispute": "⚖️ DISPUTE", "payout": "💸 PAYOUT DUE", "refund": "↩️ REFUND DUE", "fraud": "⚠️ FRAUD ALERT",
       "order": "🛒 NEW ORDER", "plan_done": "✅ PLAN COMPLETED", "plan_late": "⏰ INSTALLMENT EXPIRED", "rent_late": "⏰ RENTAL OVERDUE"}
_QUIET = {}      # (staff id, category) -> [time of last ping, suppressed count]
async def _flush(i, cat, window, inbox):
    await asyncio.sleep(window)
    q = _QUIET.get((i, cat))
    if q and q[1] > 0:
        n = q[1]; q[1] = 0; q[0] = time.monotonic()
        await safe_send(bot, i, text=f"<b>{CAT[cat]}</b>\n📬 {n} more waiting. Open the inbox to see them all.", reply_markup=kb([[inbox]]))
async def notify(ids, cat, text, button=None, inbox=("📥 Inbox", "adm"), window=30):
    """Every staff alert is labelled with its category. A burst in the same category is folded into one summary,
    so 100 players acting at once never bury your chat."""
    for i in ids:
        q = _QUIET.setdefault((i, cat), [None, 0]); t = time.monotonic()
        if q[0] is not None and t - q[0] < window:
            q[1] += 1
            if q[1] == 1: asyncio.create_task(_flush(i, cat, window, inbox))
            continue
        q[0] = t; q[1] = 0
        await safe_send(bot, i, text=f"<b>{CAT[cat]}</b>\n{text}", reply_markup=kb([[button]]) if button else None)

RULES = {   # key: (label, on by default). Every restriction can be switched in Admin > Settings > Restrictions
    "sell_filter": ("Sell: block listings that mention accounts or logins", False),
    "sell_limit": ("Sell: max 3 submissions waiting per person", False),
    "sell_video": ("Sell: require a video (not only photos)", False),
    "arena_adult": ("1v1: 18+ confirmation before stake matches", True),
    "arena_bank": ("1v1: payout account needed before stake matches", True),
    "arena_cap": ("1v1: max 3 active matches per person", True),
    "arena_uid": ("1v1: one Free Fire ID per account, locked after first match", True),
    "arena_evidence": ("1v1: reject evidence files used in another match", True)}
async def _rules():
    async with Session() as s: rows = {r.key: r.value for r in (await s.scalars(select(Setting).where(Setting.key.startswith("rs_")))).all()}
    return {k: (rows.get("rs_" + k, "1" if d else "0") == "1") for k, (_, d) in RULES.items()}
async def rules_state(): return await cached("rules", 5, _rules)
async def rule_on(k): return (await rules_state())[k]
def bust_rules(): _C.pop("rules", None)
class Throttle(BaseMiddleware):          # rate limit, repeated-tap guard, block check, last-seen
    last: dict = {}; taps: dict = {}; cache: dict = {}; seen: dict = {}
    async def __call__(self, h, ev, data):
        u = data.get("event_from_user")
        if not u: return await h(ev, data)
        CUR.set(u.id)
        t = time.monotonic()
        if t - self.last.get(u.id, 0) < 0.4: return
        self.last[u.id] = t
        key = (u.id, ev.data if isinstance(ev, CallbackQuery) else getattr(ev, "text", None))
        if key[1] is not None:
            if t - self.taps.get(key, 0) < 2.5:           # same button or text again (slow network): do nothing twice
                if isinstance(ev, CallbackQuery):
                    try: await ev.answer()
                    except Exception: pass
                return
            self.taps[key] = t
        if len(self.last) > 5000: self.last.clear()
        if len(self.taps) > 8000: self.taps.clear()
        c = self.cache.get(u.id)
        if c is None or t - c[2] > 60:                    # database is checked at most once a minute per user
            new = False
            async with Session() as s, s.begin():
                row = await s.get(User, u.id)
                if row is None:
                    row = User(tg_id=u.id, name=u.full_name, username=u.username, last_seen=now()); s.add(row); new = True
                    await audit(s, u.id, "user.new", u.id)
            c = (row.status, row.role, t); self.cache[u.id] = c
            if new and not is_owner(u.id): await safe_send(bot, settings.owner_id, text=f"New customer: {esc(u.full_name)} (<code>{u.id}</code>)")
        status, role = c[0], c[1]
        if status in ("blocked", "suspended") and not is_owner(u.id):
            if status == "suspended":
                if isinstance(ev, CallbackQuery): await ev.answer("Your account is suspended.", show_alert=True)
                else: await ev.answer("Your account is suspended. Contact the administrator.")
            return
        if t - MAINT[1] > 15 or MAINT[1] == 0.0:
            async with Session() as s: mt = await s.get(Setting, "maintenance")
            MAINT[0], MAINT[1] = (mt.value if mt else "0"), t
        if MAINT[0] == "1" and not is_owner(u.id) and role != "moderator":
            if isinstance(ev, CallbackQuery): await ev.answer("GAMEHUB is under maintenance. Back soon.", show_alert=True)
            else: await ev.answer("GAMEHUB is under maintenance. Back soon.")
            return
        if t - self.seen.get(u.id, 0) > 300:
            self.seen[u.id] = t; asyncio.create_task(touch(u.id))    # background write: never slows the user
        return await h(ev, data)

r.message.middleware(Throttle()); r.callback_query.middleware(Throttle())

async def show(ev, text, markup=None):
    m = ev.message if isinstance(ev, CallbackQuery) else ev
    try:
        if isinstance(ev, CallbackQuery): await m.edit_text(text, reply_markup=markup)
        else: await m.answer(text, reply_markup=markup)
    except TelegramBadRequest: await m.answer(text, reply_markup=markup)
    if isinstance(ev, CallbackQuery): await ev.answer()

async def _features():
    async with Session() as s: return {f.key: f.enabled for f in (await s.scalars(select(Feature))).all()}
async def _pages():
    async with Session() as s: return (await s.scalars(select(Page).where(Page.active).order_by(Page.sort, Page.id))).all()
async def _cats():
    async with Session() as s: return (await s.scalars(select(Category).where(Category.active).order_by(Category.id))).all()
async def home_kb(uid):
    async with Session() as s: p = await perms_of(s, uid)
    on = await cached("features", 10, _features)
    items = [("🛍 Shop", "mk")]
    if on.get("tournaments"): items.append(("🏆 Tournaments", "tour"))
    if on.get("arena_1v1"): items.append(("⚔️ 1v1 Arena", "v1"))
    items.append(("📦 My orders", "my"))
    if on.get("support"): items.append(("💬 Support", "sup"))
    items.append(("➕ More", "more"))
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    if p: rows.append([("⚙️ Admin", "adm")])
    return kb(rows)
async def feature_on(s, k): f = await s.get(Feature, k); return bool(f and f.enabled)

# ---------------- customer ----------------
DEFAULT_WELCOME = ("<b>Welcome to GAMEHUB, {name}!</b> 🎮\nGaming gear, services and tournaments, all in one place.\n\n"
                   "✅ Every payment is checked by a real person\n🔒 We never sell or transfer game accounts\n\nChoose an option below 👇")
async def send_home(m, uid, name):
    async with Session() as s:
        t = await s.get(Setting, "welcome_text"); ph = await s.get(Setting, "welcome_photo")
    text = esc(t.value).replace("{name}", esc(name)) if t else DEFAULT_WELCOME.replace("{name}", esc(name))
    mk = await home_kb(uid)
    if ph:
        try: return await m.answer_photo(ph.value, caption=text[:1024], reply_markup=mk)
        except TelegramBadRequest: pass
    await m.answer(text, reply_markup=mk)

@r.message(CommandStart())
async def start(m: Message, state: FSMContext, command: CommandObject):
    await state.clear()
    if command.args and command.args.startswith("ref_"): await track_referral(m.from_user.id, command.args[4:])
    await send_home(m, m.from_user.id, m.from_user.first_name or "friend")
@r.callback_query(F.data == "home")
async def home(c: CallbackQuery, state: FSMContext):
    await state.clear(); await send_home(c.message, c.from_user.id, c.from_user.first_name or "friend"); await c.answer()

@r.callback_query(F.data == "terms")
async def terms(c: CallbackQuery):
    async with Session() as s: t = await s.get(Setting, "terms")
    await show(c, t.value if t else "Terms are not set yet.", kb([[("⬅️ Back","home")]]))
@r.callback_query(F.data == "mk")
async def mk(c: CallbackQuery):
    cats = await cached("cats", 10, _cats); on = await cached("features", 10, _features)
    items = [(x.name, f"c:{x.id}") for x in cats]; per = 3 if len(items) > 6 else 2
    rows = [items[i:i + per] for i in range(0, len(items), per)]
    sub = [b for b in [("⭐ Featured", "feat") if on.get("featured") else None, ("🆕 New", "new") if on.get("new_arrivals") else None,
                       ("❤️ Saved", "favs") if on.get("favourites") else None] if b]
    if sub: rows.append(sub)
    await show(c, "🛍 <b>Shop</b>\nPick a category" if cats else "🛍 <b>Shop</b>\nNo categories yet.", kb(rows + [[("⬅️ Back", "home")]]))

INSTOCK = Product.stock.is_(None) | (Product.stock > 0)
def fmt(n): return f"{n // 1000}k" if n >= 1000 and n % 1000 == 0 else str(n)
def nice(n):
    if n < 100: return max(n, 1)
    mag = 10 ** (len(str(n)) - 2); return round(n / mag) * mag
async def edges_for(s, cat):
    """Price steps for ONE category: the owner's own steps, else worked out from that category's prices."""
    if cat.ranges:
        try: return sorted({int(x) for x in cat.ranges.split(",") if x.strip()})[:5]
        except ValueError: pass
    prices = sorted((await s.scalars(select(Product.price).where(Product.category_id == cat.id, Product.status == "published", INSTOCK))).all())
    if len(prices) < 6: return []
    return sorted({nice(prices[len(prices) // 3]), nice(prices[2 * len(prices) // 3])})
def make_buckets(edges):
    b = {"0": ("All prices", None, None)}
    if not edges: return b
    b["1"] = (f"Under {fmt(edges[0])}", None, edges[0])
    for i in range(1, len(edges)): b[str(i + 1)] = (f"{fmt(edges[i-1])}–{fmt(edges[i])}", edges[i - 1], edges[i])
    b[str(len(edges) + 1)] = (f"{fmt(edges[-1])}+", edges[-1], None)
    return b
async def plist(c, title, q, base="", f="0", o="n", edges=()):
    bk = make_buckets(list(edges)); f = f if f in bk else "0"
    q = q.where(Product.status == "published", INSTOCK)           # sold-out items never show
    _, lo, hi = bk[f]
    if lo is not None: q = q.where(Product.price >= lo)
    if hi is not None: q = q.where(Product.price < hi)
    q = q.order_by({"n": Product.id.desc(), "l": Product.price.asc(), "h": Product.price.desc()}.get(o, Product.id.desc()))
    async with Session() as s: ps = (await s.scalars(q.limit(30))).all()
    rows = [[(f"{p.name} · {money(p.price,'NGN' if p.method=='bank' else 'XTR')}", f"p:{p.id}")] for p in ps]
    if base:
        pr = [(("• " if k == f else "") + v[0], f"{base}:{k}:{o}") for k, v in bk.items()] if len(bk) > 1 else []
        rows = [pr[i:i + 2] for i in range(0, len(pr), 2)] + [[(("• " if k == o else "") + lab, f"{base}:{f}:{k}") for k, lab in (("n", "🆕 Newest"), ("l", "⬆️ Price"), ("h", "⬇️ Price"))]] + rows
    await show(c, title if ps else "Nothing matches. Try another price range.", kb(rows + [[("⬅️ Back", "mk")]]))
@r.callback_query(F.data.startswith("c:"))
async def cat(c: CallbackQuery):
    parts = c.data[2:].split(":"); cid = int(parts[0]); f = parts[1] if len(parts) > 1 else "0"; o = parts[2] if len(parts) > 2 else "n"
    async with Session() as s:
        ct = await s.get(Category, cid)
        if not ct: return await c.answer("Not found", show_alert=True)
        edges = await edges_for(s, ct)
    await plist(c, f"<b>{esc(ct.name)}</b>", select(Product).where(Product.category_id == cid), base=f"c:{cid}", f=f, o=o, edges=edges)
@r.callback_query(F.data == "feat")
async def feat(c: CallbackQuery): await plist(c, "Featured", select(Product).where(Product.featured))
@r.callback_query(F.data == "new")
async def new(c: CallbackQuery): await plist(c, "New arrivals", select(Product).order_by(Product.id.desc()))
@r.callback_query(F.data == "favs")
async def favs(c: CallbackQuery):
    await plist(c, "Your favourites", select(Product).where(Product.id.in_(select(Fav.product_id).where(Fav.user_id == c.from_user.id))))

@r.callback_query(F.data.startswith("p:"))
async def product(c: CallbackQuery):
    async with Session() as s:
        p = await s.get(Product, int(c.data[2:]))
        if not p or p.status != "published" or (p.stock is not None and p.stock <= 0): return await c.answer("Sorry, this item is sold out.", show_alert=True)
        fav = await s.get(Fav, (c.from_user.id, p.id))
    cur = "NGN" if p.method == "bank" else "XTR"
    txt = (f"✨ <b>{esc(p.name)}</b>\n" + (f"🏷 {esc(p.tier)}   " if p.tier else "") + f"🆔 <code>GH-P-{p.id:04d}</code>\n\n{esc(p.description or '')}\n\n"
           f"💰 <b>{money(p.price,cur)}</b>   {'⭐ Telegram Stars' if cur=='XTR' else '🏦 Bank transfer'}")
    if p.allow_inst: txt += "\n📅 Installments available (pay 50% to start)"
    if p.rent_price: txt += f"\n🔁 Rent from ₦{p.rent_price:,} for {p.rent_days or 1} day(s)"
    mk_ = kb([[("🛒 Buy", f"buy:{p.id}"), ("💔 Unfavourite" if fav else "❤️ Favourite", f"fv:{p.id}")], [("⬅️ Back","mk")]])
    if p.video_id: await c.message.answer_video(p.video_id, caption=txt[:1024], reply_markup=mk_)
    elif p.photo_id: await c.message.answer_photo(p.photo_id, caption=txt[:1024], reply_markup=mk_)
    else: await c.message.answer(txt, reply_markup=mk_)
    await c.answer()
@r.callback_query(F.data.startswith("fv:"))
async def fv(c: CallbackQuery):
    pid = int(c.data[3:])
    async with Session() as s, s.begin():
        if not await feature_on(s, "favourites"): return await c.answer("Favourites are off", show_alert=True)
        f = await s.get(Fav, (c.from_user.id, pid))
        if f: await s.delete(f)
        else: s.add(Fav(user_id=c.from_user.id, product_id=pid))
    await c.answer("Updated")

class Pay(StatesGroup): ref = State(); receipt = State()
@r.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery):
    from shop import wa_mode, buy_plans          # late import: shop imports this module
    if await wa_mode(int(c.data[4:])): return await buy_plans(c)      # WhatsApp checkout with payment plans
    fresh = False
    async with Session() as s, s.begin():
        p = await s.get(Product, int(c.data[4:]))
        if not p or p.status != "published": return await c.answer("Not available", show_alert=True)
        cur = "NGN" if p.method == "bank" else "XTR"
        o = (await s.scalars(select(Order).where(Order.user_id == c.from_user.id, Order.product_id == p.id, Order.status == "AWAITING_PAYMENT"))).first()
        if o is None:                # a repeated tap reuses the open order instead of making another one
            if p.stock is not None:      # reserve one unit atomically so two buyers cannot get the same item
                got = await s.execute(update(Product).where(Product.id == p.id, Product.stock > 0).values(stock=Product.stock - 1))
                if got.rowcount != 1: return await c.answer("Sorry, this item just sold out.", show_alert=True)
            o = Order(user_id=c.from_user.id, product_id=p.id, product_name=p.name, amount=p.price, cost=p.cost, currency=cur)
            s.add(o); await s.flush(); o.ref = f"GH-{now().year}-{o.id:06d}"; fresh = True
            await audit(s, c.from_user.id, "order.create", o.ref)
        bank = await s.get(Setting, "bank")
    if fresh: await safe_send(bot, settings.owner_id, text=f"🆕 New order <b>{o.ref}</b>\n{esc(o.product_name)} · {money(o.amount,cur)}\n{esc(c.from_user.full_name)}")
    if cur == "XTR":
        await bot.send_invoice(c.from_user.id, title=p.name[:32], description=f"Order {o.ref}", payload=o.ref, currency="XTR",
                               prices=[LabeledPrice(label=p.name[:32], amount=o.amount)], provider_token="")
    else:
        b = bank.value if bank else "Bank details not set. Contact support."
        await c.message.answer(f"Order <b>{o.ref}</b>\nPay exactly <b>{money(o.amount,cur)}</b> to:\n\n{esc(b)}\n\nUse <b>{o.ref}</b> as the narration, then tap below.",
                               reply_markup=kb([[("✅ I have paid", f"paid:{o.id}")]]))
    await c.answer()
@r.pre_checkout_query()
async def pre(q: PreCheckoutQuery):
    pl = q.invoice_payload
    if pl.startswith("T-"):                       # tournament entry fee
        _, tid, uid = pl.split("-"); tid, uid = int(tid), int(uid)
        async with Session() as s:
            t = await s.get(Tournament, tid); j = await s.get(TEntry, (tid, uid))
            n = await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.tournament_id == tid))
        ok = bool(t and t.status == "open" and not j and n < t.slots and t.fee == q.total_amount and uid == q.from_user.id)
        return await q.answer(ok=ok, error_message="Registration is closed, full, or you are already in.")
    async with Session() as s: o = (await s.scalars(select(Order).where(Order.ref == pl))).first()
    await q.answer(ok=bool(o and o.status == "AWAITING_PAYMENT" and o.amount == q.total_amount and o.user_id == q.from_user.id), error_message="Order is no longer payable")
@r.message(F.successful_payment)
async def stars_paid(m: Message):
    sp = m.successful_payment
    if sp.invoice_payload.startswith("T-"): return await tourn_paid(m, sp)
    aff = None
    async with Session() as s, s.begin():                     # Telegram itself verified this payment
        o = (await s.scalars(select(Order).where(Order.ref == sp.invoice_payload))).first()
        if not o or sp.total_amount != o.amount: return
        if await move(s, o.id, "AWAITING_PAYMENT", "PAYMENT_CONFIRMED", pay_ref=sp.telegram_payment_charge_id, reviewed_by=0):
            await audit(s, 0, "stars.confirmed", o.ref); await deliver(bot, s, o)
            aff = await mark_valid(s, o.user_id, "shop")
    await m.answer("Payment received. Thank you.")
    if aff: await notify_valid(aff)
@r.callback_query(F.data.startswith("paid:"))
async def paid(c: CallbackQuery, state: FSMContext):
    await state.update_data(oid=int(c.data[5:])); await state.set_state(Pay.ref)
    await c.message.answer("Send your bank transaction reference as text."); await c.answer()
@r.message(Pay.ref, F.text)
async def pay_ref(m: Message, state: FSMContext):
    ref = m.text.strip().upper()
    if len(ref) < 6: return await m.answer("That looks too short. Send the full reference.")
    await state.update_data(pref=ref); await state.set_state(Pay.receipt)
    await m.answer("Now send a photo or file of your receipt.")
@r.message(Pay.receipt, F.photo | F.document)
async def pay_receipt(m: Message, state: FSMContext):
    d = await state.get_data(); fid = m.photo[-1].file_id if m.photo else m.document.file_id
    try:
        async with Session() as s, s.begin():
            o = await s.get(Order, d["oid"])
            if o.user_id != m.from_user.id: return
            if not await move(s, o.id, "AWAITING_PAYMENT", "PAYMENT_SUBMITTED", pay_ref=d["pref"], receipt_id=fid):
                return await m.answer("This order was already submitted.")
            await audit(s, m.from_user.id, "payment.submit", o.ref)
    except IntegrityError: return await m.answer("This reference was already used. Check it and send again, or contact support.")
    await state.clear(); await m.answer(f"Submitted for {o.ref}. A person will verify it against the bank record. You will be notified.")
    await notify_reviewers(o)
async def notify_reviewers(o):
    async with Session() as s:
        ids = {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == "payments.review")))
    for i in ids: await safe_send(bot, i, text=f"💳 Payment submitted for <b>{o.ref}</b>", reply_markup=kb([[("Open", f"ao:{o.id}")]]))

@r.callback_query(F.data == "my_old")
async def my(c: CallbackQuery):
    async with Session() as s: os_ = (await s.scalars(select(Order).where(Order.user_id == c.from_user.id).order_by(Order.id.desc()).limit(15))).all()
    t = "\n".join(f"{o.ref} · {esc(o.product_name)} · {o.status.replace('_',' ').title()}" for o in os_) or "No orders yet."
    await show(c, t, kb([[("⬅️ Back","home")]]))

# support + relay: customers <-> staff, owner's personal account is never exposed
class Relay(StatesGroup): to_customer = State(); to_staff = State()
@r.callback_query(F.data == "sup")
async def sup(c: CallbackQuery, state: FSMContext):
    await state.set_state(Relay.to_staff); await c.message.answer("Type your message for support."); await c.answer()
@r.message(Relay.to_staff, F.text)
async def to_staff(m: Message, state: FSMContext):
    async with Session() as s:
        ids = {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == "support.reply")))
    for i in ids: await safe_send(bot, i, text=f"💬 <b>{esc(m.from_user.full_name)}</b> (<code>{m.from_user.id}</code>):\n{esc(m.text)}", reply_markup=kb([[("Reply", f"rp:{m.from_user.id}")]]))
    await state.clear(); await m.answer("Sent. We will reply here.")
@r.callback_query(F.data.startswith("rp:"))
async def rp(c: CallbackQuery, state: FSMContext):
    async with Session() as s:
        if not await can(s, c.from_user.id, "customers.reply"): return await c.answer("Access denied", show_alert=True)
    await state.update_data(uid=int(c.data[3:])); await state.set_state(Relay.to_customer); await c.message.answer("Type your reply."); await c.answer()
@r.message(Relay.to_customer, F.text)
async def to_customer(m: Message, state: FSMContext):
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "customers.reply"): return await m.answer("Access denied")
        await audit(s, m.from_user.id, "reply.customer", d["uid"])
    await safe_send(bot, d["uid"], text=f"💬 <b>GAMEHUB support:</b>\n{esc(m.text)}", reply_markup=kb([[("Reply", "sup")]]))
    await state.clear(); await m.answer("Sent.")

# ---------------- admin ----------------
async def need(c, perm):
    async with Session() as s: ok = await can(s, c.from_user.id, perm)
    if not ok: await c.answer("Access denied", show_alert=True)
    return ok

@r.callback_query(F.data == "apay")
async def apay(c: CallbackQuery):
    if not await need(c, "payments.review"): return
    async with Session() as s:
        os_ = (await s.scalars(select(Order).where(Order.status.in_(["PAYMENT_SUBMITTED", "UNDER_REVIEW"])).order_by(Order.id))).all()
        es = (await s.execute(select(TEntry, Tournament.name).join(Tournament, Tournament.id == TEntry.tournament_id).where(TEntry.status == "submitted"))).all()
        ms = (await s.execute(select(MPay, Match.code, Match.stake).join(Match, Match.id == MPay.match_id).where(MPay.status == "submitted"))).all()
    rows = ([[(f"{o.ref} · {money(o.amount, o.currency)}", f"ao:{o.id}")] for o in os_] + [[(f"🏆 {nm} · ₦{e.amount:,}", f"te:{e.tournament_id}:{e.user_id}")] for e, nm in es]
            + [[(f"⚔️ M-{cd} stake · ₦{sk:,}", f"sq:{p.match_id}:{p.user_id}")] for p, cd, sk in ms])
    await show(c, "💳 <b>Payments waiting</b>" if rows else "💳 Nothing waiting.", kb(rows + [[("⬅️ Back", "adm")]]))
@r.callback_query(F.data.startswith("ao:"))
async def ao(c: CallbackQuery):
    if not await need(c, "payments.review"): return
    async with Session() as s: o = await s.get(Order, int(c.data[3:])); u = await s.get(User, o.user_id)
    rows = []
    if o.status == "PAYMENT_SUBMITTED": rows.append([("🔎 Start review", f"ar:{o.id}")])
    if o.status == "UNDER_REVIEW": rows.append([("✅ Confirm", f"ac:{o.id}"), ("❌ Reject", f"ax:{o.id}")])
    rows.append([("💬 Reply to customer", f"rp:{o.user_id}")])
    await c.message.answer(f"<b>{o.ref}</b> · {o.status.replace('_',' ').title()}\n{esc(o.product_name)} · {money(o.amount,o.currency)}\nCustomer: {esc(u.name or '')} (<code>{u.tg_id}</code>)\nBank reference: <code>{esc(o.pay_ref or '-')}</code>\n\nA receipt is not proof. Check your bank app.", reply_markup=kb(rows))
    if o.receipt_id:
        try: await c.message.answer_photo(o.receipt_id)
        except TelegramBadRequest: await c.message.answer_document(o.receipt_id)
    await c.answer()
@r.callback_query(F.data.startswith("ar:"))
async def ar(c: CallbackQuery):
    if not await need(c, "payments.review"): return
    async with Session() as s, s.begin():
        o = await s.get(Order, int(c.data[3:]))
        if await move(s, o.id, "PAYMENT_SUBMITTED", "UNDER_REVIEW", reviewed_by=c.from_user.id): await audit(s, c.from_user.id, "payment.review", o.ref)
    await c.answer("Under review"); await c.message.edit_reply_markup(reply_markup=kb([[("✅ Confirm", f"ac:{o.id}"), ("❌ Reject", f"ax:{o.id}")]]))
@r.callback_query(F.data.startswith("ac:"))
async def ac(c: CallbackQuery):                                  # fresh confirmation before money action
    if not await need(c, "payments.confirm"): return
    async with Session() as s: o = await s.get(Order, int(c.data[3:]))
    await c.message.answer(f"Did {money(o.amount,o.currency)} for <b>{o.ref}</b> actually arrive in your bank account?", reply_markup=kb([[("Yes, it arrived", f"ac2:{o.id}"), ("Cancel", "home")]])); await c.answer()
@r.callback_query(F.data.startswith("ac2:"))
async def ac2(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    aff = None
    try:
        async with Session() as s, s.begin():
            o = await s.get(Order, int(c.data[4:]))
            if not await move(s, o.id, "UNDER_REVIEW", "PAYMENT_CONFIRMED", reviewed_by=c.from_user.id): return await c.answer("Already handled", show_alert=True)
            await audit(s, c.from_user.id, "payment.confirm", o.ref)
            await s.refresh(o); await deliver(bot, s, o)
            aff = await mark_valid(s, o.user_id, "shop")
    except Exception as e:
        return await c.message.answer(f"Delivery failed, nothing was marked delivered. Try again. ({esc(str(e))[:100]})")
    await safe_send(bot, o.user_id, text=f"✅ Payment for {o.ref} confirmed.")
    if aff: await notify_valid(aff)
    await c.message.answer(f"{o.ref} confirmed and delivered."); await c.answer()
@r.callback_query(F.data.startswith("ax:"))
async def ax(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    async with Session() as s, s.begin():
        o = await s.get(Order, int(c.data[3:]))
        if not await move(s, o.id, "UNDER_REVIEW", "PAYMENT_REJECTED", reviewed_by=c.from_user.id): return await c.answer("Already handled", show_alert=True)
        await audit(s, c.from_user.id, "payment.reject", o.ref)
        await restore_stock(s, o)
    await safe_send(bot, o.user_id, text=f"❌ We could not verify payment for {o.ref}. Please contact support.")
    await c.answer("Rejected")

class New(StatesGroup): name = State(); cat = State(); tier = State(); price = State(); cost = State(); stock = State(); desc = State(); method = State(); media = State(); deliv = State()
@r.callback_query(F.data == "anew")
async def anew(c: CallbackQuery, state: FSMContext):
    if not await need(c, "products.create"): return
    await state.set_state(New.name); await c.message.answer("Product name?"); await c.answer()
@r.message(New.name, F.text)
async def n1(m: Message, state: FSMContext):
    await state.update_data(name=m.text[:120]); await state.set_state(New.cat)
    async with Session() as s: cats = (await s.scalars(select(Category).where(Category.active))).all()
    await m.answer("Category?" if cats else "No categories. Add one in /admin first.", reply_markup=kb([[(x.name, f"nc:{x.id}")] for x in cats]))
@r.callback_query(New.cat, F.data.startswith("nc:"))
async def n2(c: CallbackQuery, state: FSMContext):
    await state.update_data(cat=int(c.data[3:])); await state.set_state(New.tier); await c.message.answer("Tier (for example Prime 1)? Send - to skip."); await c.answer()
@r.message(New.tier, F.text)
async def n3(m: Message, state: FSMContext):
    await state.update_data(tier=None if m.text == "-" else m.text[:30]); await state.set_state(New.method)
    await m.answer("Payment method?", reply_markup=kb([[("Bank transfer (NGN)","nm:bank"),("Telegram Stars","nm:stars")]]))
@r.callback_query(New.method, F.data.startswith("nm:"))
async def n4(c: CallbackQuery, state: FSMContext):
    await state.update_data(method=c.data[3:]); await state.set_state(New.price)
    await c.message.answer("Price (whole number, in Naira or in Stars)?"); await c.answer()
@r.message(New.price, F.text)
async def n5(m: Message, state: FSMContext):
    if not m.text.isdigit() or int(m.text) <= 0: return await m.answer("Send a whole number above zero.")
    await state.update_data(price=int(m.text)); await state.set_state(New.cost)
    await m.answer("What does this item cost YOU? (whole number, 0 if nothing). For profit tracking only. Customers never see it.")
@r.message(New.cost, F.text)
async def n5b(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Send a whole number, or 0.")
    await state.update_data(cost=int(m.text)); await state.set_state(New.stock)
    await m.answer("How many are in stock? Send 1 for a one-off item, or - for unlimited. Sold-out items disappear from the shop by themselves.")
@r.message(New.stock, F.text)
async def n5c(m: Message, state: FSMContext):
    if m.text.strip() == "-": await state.update_data(stock=None)
    elif m.text.isdigit() and int(m.text) > 0: await state.update_data(stock=int(m.text))
    else: return await m.answer("Send a number like 1, or - for unlimited.")
    await state.set_state(New.desc); await m.answer("Description?")
@r.message(New.desc, F.text)
async def n6(m: Message, state: FSMContext):
    await state.update_data(desc=m.text[:3000]); await state.set_state(New.media); await m.answer("Send a photo or video for the listing, or - to skip.")
@r.message(New.media, F.photo | F.video | F.text)
async def n7(m: Message, state: FSMContext):
    if m.photo: await state.update_data(photo=m.photo[-1].file_id)
    elif m.video: await state.update_data(video=m.video.file_id)
    elif m.text != "-": return await m.answer("Send a photo, a video, or -")
    await state.set_state(New.deliv); await m.answer("Delivery content sent to the buyer after approved payment: text, photo or file. Send - for none (staff delivers manually).")
@r.message(New.deliv, F.text | F.photo | F.document)
async def n8(m: Message, state: FSMContext):
    d = await state.get_data(); kind = content = None
    if m.photo: kind, content = "photo", m.photo[-1].file_id
    elif m.document: kind, content = "document", m.document.file_id
    elif m.text != "-": kind, content = "text", m.text
    async with Session() as s, s.begin():
        pub = await can(s, m.from_user.id, "products.publish")
        p = Product(category_id=d["cat"], name=d["name"], tier=d.get("tier"), price=d["price"], cost=d.get("cost", 0), stock=d.get("stock"), method=d["method"], description=d["desc"],
                    photo_id=d.get("photo"), video_id=d.get("video"), delivery_kind=kind, delivery_content=content,
                    status="published" if pub else "pending_review", created_by=m.from_user.id)
        s.add(p); await s.flush(); await audit(s, m.from_user.id, "product.create", p.id)
    await state.clear(); await m.answer(f"Saved as {p.status.replace('_',' ')}.")
    if not pub: await safe_send(bot, settings.owner_id, text=f"📝 Product awaiting review: {esc(p.name)}", reply_markup=kb([[("Open", f"pm:{p.id}")]]))

@r.callback_query(F.data == "aprod")
async def aprod(c: CallbackQuery):
    if not await need(c, "products.view"): return
    async with Session() as s: ps = (await s.scalars(select(Product).order_by(Product.id.desc()).limit(30))).all()
    await show(c, "Products", kb([[(f"{p.name} · {p.status}", f"pm:{p.id}")] for p in ps]))
@r.callback_query(F.data.startswith("pm:"))
async def pm(c: CallbackQuery):
    if not await need(c, "products.view"): return
    async with Session() as s: p = await s.get(Product, int(c.data[3:]))
    await show(c, f"<b>{esc(p.name)}</b> · {p.status} · {'featured' if p.featured else ''} · stock {p.stock if p.stock is not None else '∞'} · cost {p.cost} · plan {'✅' if p.allow_inst else '—'} · rent {p.rent_price or '—'}", kb([
        [("Publish", f"ps:{p.id}:published"), ("Unpublish", f"ps:{p.id}:unavailable")],
        [("Archive", f"ps:{p.id}:archived"), ("⭐ Feature on/off", f"ps:{p.id}:feat")],
        [("✏️ Name", f"pe:{p.id}:name"), ("✏️ Price", f"pe:{p.id}:price"), ("✏️ Description", f"pe:{p.id}:description")],
        [("✏️ Cost", f"pe:{p.id}:cost"), ("📦 Stock", f"pe:{p.id}:stock")],
        [("📅 Installments on/off", f"ps:{p.id}:inst"), ("🕒 Plan days", f"pe:{p.id}:inst_days")],
        [("🔁 Rent price", f"pe:{p.id}:rent_price"), ("📆 Rent days", f"pe:{p.id}:rent_days")],
        [("🗑 Delete", f"pd:{p.id}")]]))
@r.callback_query(F.data.startswith("ps:"))
async def ps(c: CallbackQuery):
    _, pid, val = c.data.split(":")
    need_p = {"published": "products.publish", "archived": "products.archive"}.get(val, "products.edit")
    if not await need(c, need_p): return
    async with Session() as s, s.begin():
        p = await s.get(Product, int(pid))
        if val == "feat": p.featured = not p.featured
        elif val == "inst": p.allow_inst = not p.allow_inst
        else: p.status = val
        await audit(s, c.from_user.id, "product.update", pid, {"to": val})
    await c.answer("Done")

class Cat(StatesGroup): name = State()
@r.callback_query(F.data == "acat")
async def acat(c: CallbackQuery):
    if not await need(c, "categories.manage"): return
    async with Session() as s: cs = (await s.scalars(select(Category))).all()
    await show(c, "Categories (tap to show/hide)", kb([[(("✅ " if x.active else "🚫 ") + x.name, f"cm:{x.id}")] for x in cs] + [[("➕ Add category","cadd"), ("⚡ Prime 0–8", "cprime")]]))
@r.callback_query(F.data.startswith("ct:"))
async def ct(c: CallbackQuery):
    if not await need(c, "categories.manage"): return
    async with Session() as s, s.begin():
        x = await s.get(Category, int(c.data[3:])); x.active = not x.active; await audit(s, c.from_user.id, "category.toggle", x.id)
    await acat(c)
@r.callback_query(F.data == "cadd")
async def cadd(c: CallbackQuery, state: FSMContext):
    if not await need(c, "categories.manage"): return
    await state.set_state(Cat.name); await c.message.answer("New category name?"); await c.answer()
@r.message(Cat.name, F.text)
async def cname(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "categories.manage"): return
        s.add(Category(name=m.text[:80])); await audit(s, m.from_user.id, "category.add", m.text[:80])
    await state.clear(); await m.answer("Added. Open /admin to see it.")

@r.callback_query(F.data == "afeat")
async def afeat(c: CallbackQuery):
    if not await need(c, "features.toggle"): return
    async with Session() as s: fs = (await s.scalars(select(Feature))).all()
    await show(c, "Features (tap to switch)", kb([[(("🟢 " if f.enabled else "⚪ ") + f.label, f"ft:{f.key}")] for f in fs]))
@r.callback_query(F.data.startswith("ft:"))
async def ft(c: CallbackQuery):
    if not await need(c, "features.toggle"): return
    async with Session() as s, s.begin():
        f = await s.get(Feature, c.data[3:]); f.enabled = not f.enabled; await audit(s, c.from_user.id, "feature.toggle", f.key, {"on": f.enabled})
    await afeat(c)

class Mod(StatesGroup): uid = State()
@r.callback_query(F.data == "amod")
async def amod(c: CallbackQuery):
    if not await need(c, "moderators.manage"): return
    async with Session() as s: ms = (await s.scalars(select(User).where(User.role == "moderator"))).all()
    await show(c, "Moderators", kb([[(f"{u.name or u.tg_id} · {u.status}", f"mm:{u.tg_id}")] for u in ms] + [[("➕ Add by Telegram ID","madd")]]))
@r.callback_query(F.data == "madd")
async def madd(c: CallbackQuery, state: FSMContext):
    if not await need(c, "moderators.manage"): return
    await state.set_state(Mod.uid); await c.message.answer("Send the person's numeric Telegram ID. They must have started this bot once."); await c.answer()
@r.message(Mod.uid, F.text)
async def muid(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "moderators.manage"): return
        if not m.text.isdigit() or is_owner(int(m.text)): return await m.answer("Invalid ID.")
        u = await s.get(User, int(m.text))
        if not u: return await m.answer("That person has not started the bot yet.")
        u.role = "moderator"; u.status = "active"; await audit(s, m.from_user.id, "moderator.add", u.tg_id)
    await state.clear(); await m.answer("Added with no permissions. Open Moderators to grant access.")
async def modview(c, uid):
    async with Session() as s: have = await perms_of(s, uid); u = await s.get(User, uid)
    rows = [[(("✅ " if p in have else "⬜ ") + p, f"mt:{uid}:{i}")] for i, p in enumerate(GRANTABLE)]
    rows.append([("⏸ Suspend / reactivate", f"msu:{uid}"), ("🗑 Remove", f"mrm:{uid}")])
    await show(c, f"<b>{esc(u.name or str(uid))}</b> · {u.status}\nTap to grant or revoke.", kb(rows))
@r.callback_query(F.data.startswith("mm:"))
async def mm(c: CallbackQuery):
    if await need(c, "permissions.manage"): await modview(c, int(c.data[3:]))
@r.callback_query(F.data.startswith("mt:"))
async def mt(c: CallbackQuery):
    if not await need(c, "permissions.manage"): return
    _, uid, i = c.data.split(":"); uid, perm = int(uid), GRANTABLE[int(i)]
    async with Session() as s, s.begin():
        row = await s.get(UserPermission, (uid, perm))
        if row: await s.delete(row)
        else: s.add(UserPermission(tg_id=uid, perm=perm))
        await audit(s, c.from_user.id, "permission.toggle", uid, {"perm": perm, "on": row is None})
    await modview(c, uid)
@r.callback_query(F.data.startswith("msu:"))
async def msu(c: CallbackQuery):
    if not await need(c, "moderators.manage"): return
    async with Session() as s, s.begin():
        u = await s.get(User, int(c.data[4:])); u.status = "suspended" if u.status == "active" else "active"; await audit(s, c.from_user.id, "moderator.status", u.tg_id, {"to": u.status})
    await modview(c, u.tg_id)
@r.callback_query(F.data.startswith("mrm:"))
async def mrm(c: CallbackQuery):
    if not await need(c, "moderators.manage"): return
    uid = int(c.data[4:])
    async with Session() as s, s.begin():
        u = await s.get(User, uid); u.role = "customer"
        await s.execute(delete(UserPermission).where(UserPermission.tg_id == uid)); await audit(s, c.from_user.id, "moderator.remove", uid)
    await amod(c)

class Set(StatesGroup): bank = State(); terms = State()
@r.callback_query(F.data.in_({"abank", "aterms"}))
async def aset(c: CallbackQuery, state: FSMContext):
    if not await need(c, "bank.edit"): return
    k = c.data[1:]; await state.set_state(Set.bank if k == "bank" else Set.terms)
    await c.message.answer("Send the new bank details (bank, account name, account number)." if k == "bank" else "Send the new terms text."); await c.answer()
@r.message(Set.bank, F.text)
@r.message(Set.terms, F.text)
async def sset(m: Message, state: FSMContext):
    key = "bank" if await state.get_state() == Set.bank.state else "terms"
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "bank.edit"): return
        row = await s.get(Setting, key)
        if row: row.value = m.text
        else: s.add(Setting(key=key, value=m.text))
        await audit(s, m.from_user.id, f"setting.{key}")
    await state.clear(); await m.answer("Saved.")
@r.callback_query(F.data == "aaud")
async def aaud(c: CallbackQuery):
    if not await need(c, "audit.view"): return
    async with Session() as s: rows = (await s.scalars(select(Audit).order_by(Audit.id.desc()).limit(25))).all()
    await show(c, "\n".join(f"{a.at:%d %b %H:%M} · <code>{a.actor}</code> · {a.action} {esc(a.target or '')}" for a in rows) or "Empty.")

@r.errors()
async def on_error(e: ErrorEvent):
    if "query is too old" in str(e.exception) or "query ID is invalid" in str(e.exception): return True   # harmless: slow tap on a sleeping server
    logging.exception("handler error", exc_info=e.exception)
    await safe_send(bot, settings.owner_id, text=f"⚠️ Error: {esc(repr(e.exception))[:300]}")
    return True

# ---------------- maintenance + product editing ----------------
@r.callback_query(F.data == "amaint")
async def amaint(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    async with Session() as s, s.begin():
        row = await s.get(Setting, "maintenance")
        if row: row.value = "0" if row.value == "1" else "1"
        else: s.add(Setting(key="maintenance", value="1")); row = None
        on = (row.value == "1") if row else True
        await audit(s, c.from_user.id, "maintenance", detail={"on": on})
    MAINT[1] = 0.0
    await c.answer("Maintenance ON" if on else "Maintenance OFF", show_alert=True)

INTF = ("price", "cost", "stock", "inst_days", "rent_price", "rent_days")     # fields edited as whole numbers
class Edit(StatesGroup): val = State()
@r.callback_query(F.data.startswith("pe:"))
async def pe(c: CallbackQuery, state: FSMContext):
    if not await need(c, "products.edit"): return
    _, pid, field = c.data.split(":")
    await state.update_data(pid=int(pid), field=field); await state.set_state(Edit.val)
    await c.message.answer(f"Send the new {field}."); await c.answer()
@r.message(Edit.val, F.text)
async def pe_val(m: Message, state: FSMContext):
    d = await state.get_data(); f = d["field"]
    if f in INTF and not m.text.isdigit(): return await m.answer("Send a whole number.")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "products.edit"): return await m.answer("Access denied")
        p = await s.get(Product, d["pid"])
        setattr(p, f, int(m.text) if f in INTF else m.text[:3000 if f == "description" else 120])
        await audit(s, m.from_user.id, "product.edit", p.id, {"field": f})
    await state.clear(); await m.answer("Updated. Existing orders keep their original price.")

# ================= v2: admin panel, tournaments, category/product delete, overview, broadcast =================
GROUPS = [("📦 Store", "ag:store", {"products.view", "products.create", "categories.manage", "sellers.review"}), ("🏆 Events", "ag:events", {"tournaments.manage"}),
          ("⚔️ 1v1", "ag:arena", {"arena.manage"}), ("👥 People", "ag:people", {"moderators.manage", "announcements.send", "users.manage"}),
          ("📊 Reports", "ag:reports", {"analytics.view", "audit.view"}), ("🤝 Affiliates", "aaf", {"affiliate.manage"}),
          ("⚙️ Settings", "ag:settings", {"settings.edit", "bank.edit", "pages.manage", "features.toggle", "backup.manage", "stakes.settings", "partner.manage"})]
SUB = {"store": ("📦 Store", [("📦 Products", "aprod", "products.view"), ("➕ New product", "anew", "products.create"), ("🗂 Categories", "acat", "categories.manage"), ("💼 Seller submissions", "sl", "sellers.review")]),
       "events": ("🏆 Events", [("🏆 Tournaments", "atour", "tournaments.manage")]),
       "arena": ("⚔️ 1v1", [("📥 Inbox", "vin", "arena.manage"), ("🔎 Verification", "vvl", "arena.manage"), ("📎 Evidence", "veq", "arena.manage"), ("⚖️ Disputes", "vq", "arena.manage"),
                            ("📜 Match history", "vhl", "arena.manage"), ("💸 Payouts & refunds", "pol", "arena.manage")]),
       "people": ("👥 People", [("👮 Moderators", "amod", "moderators.manage"), ("🚫 Users", "aus", "users.manage"), ("📣 Broadcast", "abc", "announcements.send")]),
       "reports": ("📊 Reports", [("📈 Analytics", "ana", "analytics.view"), ("💰 Sales & profit", "rpt", "analytics.view"), ("🧾 Expenses", "aexp", "analytics.view"), ("📊 Overview", "aover", "analytics.view"), ("🧾 Audit log", "aaud", "audit.view")]),
       "settings": ("⚙️ Settings", [("🏦 Bank details", "abank", "bank.edit"), ("📜 Terms", "aterms", "bank.edit"), ("👋 Welcome", "awel", "settings.edit"),
                                    ("🛠 Maintenance", "amaint", "settings.edit"), ("💼 Sell page", "asell", "settings.edit"), ("🚦 Restrictions", "ars", "settings.edit"), ("💬 WhatsApp numbers", "wal", "settings.edit"), ("🧩 Custom pages", "apg", "pages.manage"), ("🎚 Features", "afeat", "features.toggle"),
                                    ("⚔️ 1v1 money", "asm", "stakes.settings"), ("🤝 Partner split", "apsplit", "partner.manage"), ("💾 Backup", "abk", "backup.manage")])}
async def admin_kb(p):
    async with Session() as s:
        pay = (await s.scalar(select(func.count()).select_from(Order).where(Order.status.in_(["PAYMENT_SUBMITTED", "UNDER_REVIEW"])))) \
            + (await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.status == "submitted"))) + (await s.scalar(select(func.count()).select_from(MPay).where(MPay.status == "submitted")))
        dis = (await s.scalar(select(func.count()).select_from(Match).where(Match.status.in_(["DISPUTED", "VERIFYING"])))) + (await s.scalar(select(func.count()).select_from(Match).where(Match.payout_status == "due"))) \
            + (await s.scalar(select(func.count()).select_from(MPay).where(MPay.status.in_(["submitted", "refund_due"]))))
        ordn = await s.scalar(select(func.count()).select_from(Order).where(Order.status.in_(["AWAITING_PAYMENT", "INSTALLMENT_OVERDUE", "RENT_OVERDUE"]), Order.wa_id.is_not(None)))
    bd = lambda n: f" ({n})" if n else ""
    rows = []
    if "payments.review" in p: rows.append([(f"💳 Payments{bd(pay)}", "apay")])
    if "partner.view" in p: rows.append([("💼 My earnings", "myearn")])
    if "orders.manage" in p: rows.append([(f"🧾 Orders{bd(ordn)}", "oh")])
    if "arena.manage" in p: rows.append([(f"⚔️ 1v1 Inbox{bd(dis)}", "vin")])
    g = [(l, cb) for l, cb, req in GROUPS if p & req]
    rows += [g[i:i + 2] for i in range(0, len(g), 2)]
    rows.append([("⬅️ Main menu", "home")])
    return kb(rows)
async def admin_text(uid):
    if not is_owner(uid): return "<b>⚙️ Admin</b>"
    from extras import pnums               # late import: extras itself imports this module
    async with Session() as s: _, _, _, _, _, _, mine = await pnums(s)
    return f"<b>⚙️ Admin</b>\n💰 Your balance: <b>₦{mine:,}</b>"
@r.message(Command("admin"))
async def admin(m: Message, state: FSMContext):
    await state.clear()
    async with Session() as s: p = await perms_of(s, m.from_user.id)
    if not p: return await m.answer("Access denied.")
    await m.answer(await admin_text(m.from_user.id), reply_markup=await admin_kb(p))
@r.callback_query(F.data == "adm")
async def adm(c: CallbackQuery, state: FSMContext):
    await state.clear()
    async with Session() as s: p = await perms_of(s, c.from_user.id)
    if not p: return await c.answer("Access denied", show_alert=True)
    await show(c, await admin_text(c.from_user.id), await admin_kb(p))
@r.callback_query(F.data.startswith("ag:"))
async def ag(c: CallbackQuery):
    async with Session() as s: p = await perms_of(s, c.from_user.id)
    title, defs = SUB.get(c.data[3:], ("", []))
    items = [(l, cb) for l, cb, req in defs if req in p]
    if not items: return await c.answer("Access denied", show_alert=True)
    await show(c, f"<b>{title}</b>", kb([items[i:i + 2] for i in range(0, len(items), 2)] + [[("⬅️ Back", "adm")]]))

# ---- categories: manage / rename / delete
@r.callback_query(F.data.startswith("cm:"))
async def cm(c: CallbackQuery):
    if not await need(c, "categories.manage"): return
    async with Session() as s: x = await s.get(Category, int(c.data[3:]))
    await show(c, f"<b>{esc(x.name)}</b> · {'visible' if x.active else 'hidden'}", kb([
        [("👁 Show/Hide", f"ct:{x.id}"), ("✏️ Rename", f"cr:{x.id}")], [("💰 Price ranges", f"crg:{x.id}"), ("🗑 Delete", f"cd:{x.id}")], [("⬅️ Back", "acat")]]))
class CatEdit(StatesGroup): val = State()
@r.callback_query(F.data.startswith("cr:"))
async def cr(c: CallbackQuery, state: FSMContext):
    if not await need(c, "categories.manage"): return
    await state.update_data(cid=int(c.data[3:])); await state.set_state(CatEdit.val)
    await c.message.answer("Send the new category name."); await c.answer()
@r.message(CatEdit.val, F.text)
async def cr_val(m: Message, state: FSMContext):
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "categories.manage"): return await m.answer("Access denied")
        x = await s.get(Category, d["cid"]); x.name = m.text[:80]; await audit(s, m.from_user.id, "category.rename", x.id)
    await state.clear(); await m.answer("Renamed.", reply_markup=kb([[("⚙️ Admin panel", "adm")]]))
@r.callback_query(F.data.startswith("cd:"))
async def cd(c: CallbackQuery):
    if not await need(c, "categories.manage"): return
    await c.message.answer("Delete this category permanently?", reply_markup=kb([[("Yes, delete", f"cdy:{c.data[3:]}"), ("Cancel", "adm")]])); await c.answer()
@r.callback_query(F.data.startswith("cdy:"))
async def cdy(c: CallbackQuery):
    if not await need(c, "categories.manage"): return
    cid = int(c.data[4:])
    async with Session() as s, s.begin():
        n = await s.scalar(select(func.count()).select_from(Product).where(Product.category_id == cid))
        if n: return await c.answer("Products use this category. Hide it instead.", show_alert=True)
        await s.execute(delete(Category).where(Category.id == cid)); await audit(s, c.from_user.id, "category.delete", cid)
    await c.answer("Deleted"); await acat(c)

# ---- product delete
@r.callback_query(F.data.startswith("pd:"))
async def pd(c: CallbackQuery):
    if not await need(c, "products.archive"): return
    await c.message.answer("Delete this product permanently?", reply_markup=kb([[("Yes, delete", f"pdy:{c.data[3:]}"), ("Cancel", "adm")]])); await c.answer()
@r.callback_query(F.data.startswith("pdy:"))
async def pdy(c: CallbackQuery):
    if not await need(c, "products.archive"): return
    pid = int(c.data[4:])
    async with Session() as s, s.begin():
        n = await s.scalar(select(func.count()).select_from(Order).where(Order.product_id == pid))
        if n: return await c.answer("This product has orders. Archive it instead.", show_alert=True)
        await s.execute(delete(Fav).where(Fav.product_id == pid)); await s.execute(delete(Product).where(Product.id == pid))
        await audit(s, c.from_user.id, "product.delete", pid)
    await c.answer("Deleted"); await aprod(c)

# ---- overview
@r.callback_query(F.data == "aover")
async def aover(c: CallbackQuery):
    if not await need(c, "analytics.view"): return
    async with Session() as s:
        users = await s.scalar(select(func.count()).select_from(User))
        pubs = await s.scalar(select(func.count()).select_from(Product).where(Product.status == "published"))
        st = (await s.execute(select(Order.status, func.count()).group_by(Order.status))).all()
        ngn = await s.scalar(select(func.coalesce(func.sum(Order.amount), 0)).where(Order.status == "COMPLETED", Order.currency == "NGN"))
        xtr = await s.scalar(select(func.coalesce(func.sum(Order.amount), 0)).where(Order.status == "COMPLETED", Order.currency == "XTR"))
    lines = "\n".join(f"• {k.replace('_', ' ').title()}: {v}" for k, v in st) or "• No orders yet"
    await show(c, f"<b>📊 Overview</b>\nCustomers: {users}\nPublished products: {pubs}\n\n<b>Orders</b>\n{lines}\n\n<b>Completed sales</b>\n₦{ngn:,} · {xtr} ★", kb([[("⬅️ Back", "adm")]]))

# ---- broadcast
class Bc(StatesGroup): text = State()
@r.callback_query(F.data == "abcm")
async def abc(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    await state.set_state(Bc.text); await c.message.answer("Type the announcement. It goes to every active customer."); await c.answer()
@r.message(Bc.text, F.text)
async def bc_send(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "announcements.send"): return await m.answer("Access denied")
        ids = list(await s.scalars(select(User.tg_id).where(User.status == "active", User.alerts_ok.is_not(False))))
        await audit(s, m.from_user.id, "broadcast", detail={"n": len(ids)})
    await state.clear(); await m.answer(f"Sending to {len(ids)} people...")
    asyncio.create_task(_bc(ids, m.text, m.from_user.id))
async def _bc(ids, text, by):
    ok = 0
    for i in ids:
        try:
            if await safe_send(bot, i, text=f"📣 <b>GAMEHUB</b>\n{esc(text)}"): ok += 1
        except Exception: pass
        await asyncio.sleep(0.06)
    await safe_send(bot, by, text=f"Broadcast finished: {ok}/{len(ids)} delivered.")

# ---- tournaments (customer)
@r.callback_query(F.data == "tour")
async def tour(c: CallbackQuery):
    async with Session() as s:
        if not await feature_on(s, "tournaments"): return await c.answer("Tournaments are not available yet.", show_alert=True)
        ts = (await s.scalars(select(Tournament).where(Tournament.status == "open").order_by(Tournament.id.desc()))).all()
        cnt = dict((await s.execute(select(TEntry.tournament_id, func.count()).group_by(TEntry.tournament_id))).all())
    lab = lambda t: f"{t.name} · " + ("FULL" if cnt.get(t.id, 0) >= t.slots else f"{t.slots - cnt.get(t.id, 0)} left")
    await show(c, "🏆 <b>Tournaments</b>" if ts else "No tournaments right now. Check back soon.",
               kb([[(lab(t), f"tv:{t.id}")] for t in ts] + [[("📋 My registrations", "tmy"), ("🏅 Leaderboard", "tlb")], [("⬅️ Back", "home")]]))
async def view(c, text, mk, photo=None):
    m = c.message
    try:
        if photo and m.photo: await m.edit_caption(caption=text[:1024], reply_markup=mk)
        elif photo: await m.answer_photo(photo, caption=text[:1024], reply_markup=mk)
        elif m.photo: await m.answer(text, reply_markup=mk)
        else: await m.edit_text(text, reply_markup=mk)
    except TelegramBadRequest as e:
        if "not modified" not in str(e): await m.answer(text, reply_markup=mk)
    await c.answer()

@r.callback_query(F.data.startswith(("tv:", "tj:", "tl:")))      # all three prefixes are 3 characters
async def tv(c: CallbackQuery):
    act, tid, uid = c.data[:2], int(c.data[3:]), c.from_user.id
    others = []
    async with Session() as s, s.begin():
        t = await s.get(Tournament, tid, with_for_update=True)    # locks this tournament so simultaneous joins can never overfill it
        if not t or t.status != "open": return await c.answer("This tournament is closed.", show_alert=True)
        n = await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.tournament_id == tid))
        e = await s.get(TEntry, (tid, uid))
        if act == "tj" and not e and n < t.slots:
            e = TEntry(tournament_id=tid, user_id=uid, status="pending" if t.fee > 0 else "confirmed", amount=t.fee); s.add(e); n += 1
        elif act == "tl" and e and (e.status == "pending" or (e.status == "confirmed" and t.fee == 0)):
            await s.delete(e); n -= 1; e = None
        bank = await s.get(Setting, "bank")
        if n >= t.slots and not e:          # full: suggest other open tournaments that still have room
            cnt = dict((await s.execute(select(TEntry.tournament_id, func.count()).group_by(TEntry.tournament_id))).all())
            alt = (await s.scalars(select(Tournament).where(Tournament.status == "open", Tournament.id != tid).order_by(Tournament.id.desc()))).all()
            others = [(x, x.slots - cnt.get(x.id, 0)) for x in alt if cnt.get(x.id, 0) < x.slots][:3]
    st = e.status if e else None
    head = (f"🏆 <b>{esc(t.name)}</b>\n{esc(t.description or '')}\n\n" + (f"🎁 <b>Prizes:</b> {esc(t.prize)}\n" if t.prize else "")
            + f"💰 <b>Entry:</b> {'₦' + format(t.fee, ',') if t.fee else 'Free'}\n🗓 {esc(t.starts or 'TBA')}\n👥 {n}/{t.slots} registered")
    if st == "pending":
        body = (f"\n\n💳 <b>Pay ₦{t.fee:,}</b> to:\n{esc(bank.value if bank else 'Bank details not set. Contact support.')}\nNarration: <b>GH-T{tid}-{uid}</b>\n"
                "Then tap “I have paid”. Your slot is held for 3 hours.")
        rows = [[("✅ I have paid", f"tp:{tid}")], [("Cancel registration", f"tl:{tid}")]]
    elif st == "submitted": body, rows = "\n\n⏳ Payment submitted. A person will verify it against the bank record.", []
    elif st == "confirmed": body, rows = "\n\n✅ You are registered. Room details will be sent here before the start.", ([[("Leave", f"tl:{tid}")]] if t.fee == 0 else [])
    elif n < t.slots: body, rows = "", [[(f"✅ Join · ₦{t.fee:,}" if t.fee else "✅ Join · free", f"tj:{tid}")]]
    else:
        body = "\n\n🚫 <b>This tournament is full.</b>" + ("\nOther tournaments with space:" if others else "\nNo other tournament has space right now.")
        rows = [[(f"{x.name} · {left} left", f"tv:{x.id}")] for x, left in others]
    await view(c, head + body, kb(rows + [[("⬅️ Back", "tour")]]), t.flyer_id)

# ---- tournaments (admin)
class NT(StatesGroup): name = State(); desc = State(); starts = State(); slots = State(); fee = State(); prize = State(); flyer = State()
@r.callback_query(F.data == "atour")
async def atour(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    async with Session() as s: ts = (await s.scalars(select(Tournament).order_by(Tournament.id.desc()))).all()
    await show(c, "🏆 Tournaments\n(Customers see this menu only when the Tournaments feature is switched on under Features.)",
               kb([[(f"{t.name} · {t.status}", f"atm:{t.id}")] for t in ts] + [[("➕ New tournament", "antour")], [("⬅️ Back", "adm")]]))
@r.callback_query(F.data == "antour")
async def antour(c: CallbackQuery, state: FSMContext):
    if not await need(c, "tournaments.manage"): return
    await state.set_state(NT.name); await c.message.answer("Tournament name?"); await c.answer()
@r.message(NT.name, F.text)
async def nt1(m: Message, state: FSMContext):
    await state.update_data(name=m.text[:120]); await state.set_state(NT.desc); await m.answer("Description and rules?")
@r.message(NT.desc, F.text)
async def nt2(m: Message, state: FSMContext):
    await state.update_data(desc=m.text[:3000]); await state.set_state(NT.starts); await m.answer("When does it start? Example: Sat 7 Dec, 6pm")
@r.message(NT.starts, F.text)
async def nt3(m: Message, state: FSMContext):
    await state.update_data(starts=m.text[:80]); await state.set_state(NT.slots); await m.answer("How many player slots? (number)")
@r.message(NT.slots, F.text)
async def nt4(m: Message, state: FSMContext):
    if not m.text.isdigit() or int(m.text) < 1: return await m.answer("Send a number, like 32.")
    await state.update_data(slots=int(m.text)); await state.set_state(NT.fee)
    await m.answer("Entry fee in Naira (₦)? Send 0 for free entry.")
@r.message(NT.fee, F.text)
async def nt5(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Send a whole number, like 100, or 0 for free.")
    await state.update_data(fee=int(m.text)); await state.set_state(NT.prize)
    await m.answer("Prizes? Example: 1st ₦50,000 · 2nd ₦20,000. Send - to skip.")
@r.message(NT.prize, F.text)
async def nt6(m: Message, state: FSMContext):
    await state.update_data(prize=None if m.text == "-" else m.text[:500]); await state.set_state(NT.flyer)
    await m.answer("Send the tournament flyer as a photo, or - to skip.")
@r.message(NT.flyer, F.photo | F.text)
async def nt7(m: Message, state: FSMContext):
    if not m.photo and m.text != "-": return await m.answer("Send the flyer as a photo, or -")
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "tournaments.manage"): return await m.answer("Access denied")
        t = Tournament(name=d["name"], description=d["desc"], starts=d["starts"], slots=d["slots"], fee=d["fee"], prize=d["prize"],
                       flyer_id=m.photo[-1].file_id if m.photo else None, status="open")
        s.add(t); await s.flush(); await audit(s, m.from_user.id, "tournament.create", t.id)
    await state.clear(); await m.answer("Tournament created and open for registration.", reply_markup=kb([[("🏆 Tournaments", "atour")]]))
async def tmenu(c, tid):
    async with Session() as s:
        t = await s.get(Tournament, tid); n = await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.tournament_id == tid))
    await show(c, f"🏆 <b>{esc(t.name)}</b> · {t.status}\n🗓 {esc(t.starts or '')}\n👥 {n}/{t.slots}", kb([
        [("Open/Close", f"tst:{tid}"), ("👥 Players", f"tpl:{tid}")], [("📨 Message players", f"tms:{tid}"), ("🗑 Delete", f"tdl:{tid}")], [("🏅 Record results", f"trs:{tid}"), ("💸 Set cost", f"tco:{tid}")], [("🎁 Prizes paid", f"tpp:{tid}"), ("✅ Settle", f"tse:{tid}")], [("⬅️ Back", "atour")]]))
@r.callback_query(F.data.startswith("atm:"))
async def atm(c: CallbackQuery):
    if await need(c, "tournaments.manage"): await tmenu(c, int(c.data[4:]))
@r.callback_query(F.data.startswith("tst:"))
async def tst(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    tid = int(c.data[4:])
    async with Session() as s, s.begin():
        t = await s.get(Tournament, tid); t.status = "closed" if t.status == "open" else "open"; await audit(s, c.from_user.id, "tournament.status", tid, {"to": t.status})
    await tmenu(c, tid)
@r.callback_query(F.data.startswith("tpl:"))
async def tpl(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    async with Session() as s:
        rows = (await s.execute(select(User.name, User.username, User.tg_id, TEntry.status).join(TEntry, TEntry.user_id == User.tg_id)
                                .where(TEntry.tournament_id == int(c.data[4:])).limit(100))).all()
    ic = {"confirmed": "✅", "submitted": "⏳", "pending": "🕓"}
    await c.message.answer("\n".join(f"{ic.get(st, '')} {i+1}. {esc(n or '')} {('@' + u) if u else ''} <code>{t}</code>" for i, (n, u, t, st) in enumerate(rows)) or "No players yet."); await c.answer()
@r.callback_query(F.data.startswith("tdl:"))
async def tdl(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    await c.message.answer("Delete this tournament and its registrations? Players who already paid must be refunded by you manually.", reply_markup=kb([[("Yes, delete", f"tdy:{c.data[4:]}"), ("Cancel", "adm")]])); await c.answer()
@r.callback_query(F.data.startswith("tdy:"))
async def tdy(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    tid = int(c.data[4:])
    async with Session() as s, s.begin():
        ents = (await s.scalars(select(TEntry).where(TEntry.tournament_id == tid, TEntry.charge_id.is_not(None)))).all()
        for e in ents:                                           # paid players get their Stars back
            try: await bot.refund_star_payment(e.user_id, e.charge_id)
            except Exception: logging.exception("refund failed")
        await s.execute(delete(TEntry).where(TEntry.tournament_id == tid)); await s.execute(delete(Tournament).where(Tournament.id == tid))
        await audit(s, c.from_user.id, "tournament.delete", tid, {"refunded": len(ents)})
    await c.answer("Deleted. Paid entries were refunded."); await atour(c)

async def tourn_paid(m, sp):
    _, tid, uid = sp.invoice_payload.split("-"); tid, uid = int(tid), int(uid)
    async with Session() as s, s.begin():
        t = await s.get(Tournament, tid)
        if await s.get(TEntry, (tid, uid)): return
        n = await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.tournament_id == tid))
        if n >= t.slots:
            try: await bot.refund_star_payment(uid, sp.telegram_payment_charge_id)
            except Exception: logging.exception("refund failed")
            return await m.answer("Sorry, the tournament just filled up. Your Stars were refunded.")
        s.add(TEntry(tournament_id=tid, user_id=uid, charge_id=sp.telegram_payment_charge_id))
        await audit(s, uid, "tournament.paid", tid, {"stars": sp.total_amount})
    await m.answer(f"✅ You are registered for <b>{esc(t.name)}</b>. Room details will be sent here before the start.")
    await safe_send(bot, settings.owner_id, text=f"🏆 {esc(m.from_user.full_name)} paid {sp.total_amount} ★ for {esc(t.name)}")

# ---- message all players of a tournament (room ID, password, reminders)
class TM(StatesGroup): text = State()
@r.callback_query(F.data.startswith("tms:"))
async def tms(c: CallbackQuery, state: FSMContext):
    if not await need(c, "tournaments.manage"): return
    await state.update_data(tid=int(c.data[4:])); await state.set_state(TM.text)
    await c.message.answer("Type the message for all registered players (for example the room ID and password)."); await c.answer()
@r.message(TM.text, F.text)
async def tm_send(m: Message, state: FSMContext):
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "tournaments.manage"): return await m.answer("Access denied")
        t = await s.get(Tournament, d["tid"]); ids = list(await s.scalars(select(TEntry.user_id).where(TEntry.tournament_id == d["tid"], TEntry.status == "confirmed")))
        await audit(s, m.from_user.id, "tournament.message", d["tid"], {"n": len(ids)})
    await state.clear(); await m.answer(f"Sending to {len(ids)} players...")
    asyncio.create_task(_bc(ids, f"{t.name}\n\n{m.text}", m.from_user.id))

# ---- welcome message + image
async def put(s, key, val):
    row = await s.get(Setting, key)
    if row: row.value = val
    else: s.add(Setting(key=key, value=val))
class Wel(StatesGroup): text = State(); photo = State()
@r.callback_query(F.data == "awel")
async def awel(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    await show(c, "👋 <b>Welcome message</b>\nCustomers see this after /start. Use {name} where their first name should appear.", kb([
        [("✏️ Edit text", "awt"), ("🖼 Set image", "awp")], [("👀 Preview", "awv"), ("♻️ Reset", "awr")], [("⬅️ Back", "adm")]]))
@r.callback_query(F.data == "awt")
async def awt(c: CallbackQuery, state: FSMContext):
    if not await need(c, "settings.edit"): return
    await state.set_state(Wel.text); await c.message.answer("Send the new welcome text (up to 900 characters)."); await c.answer()
@r.message(Wel.text, F.text)
async def wel_text(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "settings.edit"): return await m.answer("Access denied")
        await put(s, "welcome_text", m.text[:900]); await audit(s, m.from_user.id, "welcome.text")
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("👀 Preview", "awv")]]))
@r.callback_query(F.data == "awp")
async def awp(c: CallbackQuery, state: FSMContext):
    if not await need(c, "settings.edit"): return
    await state.set_state(Wel.photo); await c.message.answer("Send the welcome image as a photo."); await c.answer()
@r.message(Wel.photo, F.photo)
async def wel_photo(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "settings.edit"): return await m.answer("Access denied")
        await put(s, "welcome_photo", m.photo[-1].file_id); await audit(s, m.from_user.id, "welcome.photo")
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("👀 Preview", "awv")]]))
@r.callback_query(F.data == "awv")
async def awv(c: CallbackQuery):
    await send_home(c.message, c.from_user.id, c.from_user.first_name or "friend"); await c.answer()
@r.callback_query(F.data == "awr")
async def awr(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    async with Session() as s, s.begin():
        await s.execute(delete(Setting).where(Setting.key.in_(["welcome_text", "welcome_photo"]))); await audit(s, c.from_user.id, "welcome.reset")
    await c.answer("Reset to default", show_alert=True)

# ---- custom pages: new menu buttons the owner creates without code
class PG(StatesGroup): title = State(); body = State(); photo = State()
@r.callback_query(F.data.startswith("pg:"))
async def pg(c: CallbackQuery):
    async with Session() as s: x = await s.get(Page, int(c.data[3:]))
    if not x or not x.active: return await c.answer("Not available", show_alert=True)
    txt, mk_ = f"<b>{esc(x.title)}</b>\n\n{esc(x.body)}", kb([[("⬅️ Back", "home")]])
    if x.photo_id: await c.message.answer_photo(x.photo_id, caption=txt[:1024], reply_markup=mk_)
    else: await c.message.answer(txt, reply_markup=mk_)
    await c.answer()
@r.callback_query(F.data == "apg")
async def apg(c: CallbackQuery):
    if not await need(c, "pages.manage"): return
    async with Session() as s: ps_ = (await s.scalars(select(Page).order_by(Page.id))).all()
    await show(c, "🧩 <b>Custom pages</b>\nEach page becomes a button on the main menu: rules, winners, contacts, FAQ, anything.",
               kb([[(f"{'✅' if x.active else '🚫'} {x.title}", f"apm:{x.id}")] for x in ps_] + [[("➕ New page", "apn")], [("⬅️ Back", "adm")]]))
@r.callback_query(F.data == "apn")
async def apn(c: CallbackQuery, state: FSMContext):
    if not await need(c, "pages.manage"): return
    await state.set_state(PG.title); await c.message.answer("Button title? Example: 📋 Tournament rules"); await c.answer()
@r.message(PG.title, F.text)
async def pg1(m: Message, state: FSMContext):
    await state.update_data(title=m.text[:40]); await state.set_state(PG.body); await m.answer("Page text?")
@r.message(PG.body, F.text)
async def pg2(m: Message, state: FSMContext):
    await state.update_data(body=m.text[:900]); await state.set_state(PG.photo); await m.answer("Send an image for the page, or - to skip.")
@r.message(PG.photo, F.photo | F.text)
async def pg3(m: Message, state: FSMContext):
    if not m.photo and m.text != "-": return await m.answer("Send a photo, or -")
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "pages.manage"): return await m.answer("Access denied")
        x = Page(title=d["title"], body=d["body"], photo_id=m.photo[-1].file_id if m.photo else None); s.add(x); await s.flush()
        await audit(s, m.from_user.id, "page.create", x.id)
    await state.clear(); await m.answer("Page added to the main menu.", reply_markup=kb([[("🧩 Custom pages", "apg")]]))
@r.callback_query(F.data.startswith("apm:"))
async def apm(c: CallbackQuery):
    if not await need(c, "pages.manage"): return
    async with Session() as s: x = await s.get(Page, int(c.data[4:]))
    await show(c, f"<b>{esc(x.title)}</b> · {'visible' if x.active else 'hidden'}", kb([[("👁 Show/Hide", f"apt:{x.id}"), ("🗑 Delete", f"apd:{x.id}")], [("⬅️ Back", "apg")]]))
@r.callback_query(F.data.startswith("apt:"))
async def apt(c: CallbackQuery):
    if not await need(c, "pages.manage"): return
    async with Session() as s, s.begin():
        x = await s.get(Page, int(c.data[4:])); x.active = not x.active; await audit(s, c.from_user.id, "page.toggle", x.id)
    await apg(c)
@r.callback_query(F.data.startswith("apd:"))
async def apd(c: CallbackQuery):
    if not await need(c, "pages.manage"): return
    async with Session() as s, s.begin():
        await s.execute(delete(Page).where(Page.id == int(c.data[4:]))); await audit(s, c.from_user.id, "page.delete", c.data[4:])
    await c.answer("Deleted"); await apg(c)

# ================= v4: More menu + tournament bank payments =================
@r.callback_query(F.data == "more")
async def more(c: CallbackQuery):
    on = await cached("features", 10, _features); pages = await cached("pages", 10, _pages)
    items = ([("❤️ Favourites", "favs")] if on.get("favourites") else []) + ([("🤝 Affiliate", "aff")] if on.get("affiliate") else []) \
            + ([("💼 Sell", "sell")] if on.get("sell") else []) + [(pg.title, f"pg:{pg.id}") for pg in pages] + [("🔔 Alerts", "alerts"), ("📜 Terms", "terms")]
    await show(c, "➕ <b>More</b>", kb([items[i:i + 2] for i in range(0, len(items), 2)] + [[("⬅️ Back", "home")]]))

class TP(StatesGroup): ref = State(); receipt = State()
@r.callback_query(F.data.startswith("tp:"))
async def tp(c: CallbackQuery, state: FSMContext):
    await state.update_data(tid=int(c.data[3:])); await state.set_state(TP.ref)
    await c.message.answer("Send your bank transaction reference as text."); await c.answer()
@r.message(TP.ref, F.text)
async def tp_ref(m: Message, state: FSMContext):
    ref = m.text.strip().upper()
    if len(ref) < 6: return await m.answer("That looks too short. Send the full reference.")
    await state.update_data(pref=ref); await state.set_state(TP.receipt); await m.answer("Now send a photo or file of your receipt.")
@r.message(TP.receipt, F.photo | F.document)
async def tp_receipt(m: Message, state: FSMContext):
    d = await state.get_data(); fid = m.photo[-1].file_id if m.photo else m.document.file_id
    try:
        async with Session() as s, s.begin():
            e = await s.get(TEntry, (d["tid"], m.from_user.id))
            if not e or e.status != "pending": return await m.answer("Nothing to submit for this tournament.")
            e.status = "submitted"; e.pay_ref = d["pref"]; e.receipt_id = fid
            await audit(s, m.from_user.id, "tournament.pay_submit", d["tid"])
            ids = {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == "payments.review")))
    except IntegrityError: return await m.answer("This reference was already used. Check it and send again, or contact support.")
    await state.clear(); await m.answer("Submitted. A person will verify it against the bank record. You will be notified.")
    for i in ids: await safe_send(bot, i, text="💳 Tournament payment submitted", reply_markup=kb([[("Open", f"te:{d['tid']}:{m.from_user.id}")]]))
@r.callback_query(F.data.startswith("te:"))
async def te(c: CallbackQuery):
    if not await need(c, "payments.review"): return
    _, tid, uid = c.data.split(":")
    async with Session() as s:
        e = await s.get(TEntry, (int(tid), int(uid))); t = await s.get(Tournament, int(tid)); u = await s.get(User, int(uid))
    if not e: return await c.answer("Not found", show_alert=True)
    rows = [[("✅ Confirm", f"tc:{tid}:{uid}"), ("❌ Reject", f"tx:{tid}:{uid}")]] if e.status == "submitted" else []
    await c.message.answer(f"🏆 <b>{esc(t.name)}</b>\n{esc(u.name or '')} (<code>{uid}</code>)\nAmount: ₦{e.amount:,}\nReference: <code>{esc(e.pay_ref or '-')}</code>\nStatus: {e.status}\n\nA receipt is not proof. Check your bank app.", reply_markup=kb(rows))
    if e.receipt_id:
        try: await c.message.answer_photo(e.receipt_id)
        except TelegramBadRequest: await c.message.answer_document(e.receipt_id)
    await c.answer()
@r.callback_query(F.data.startswith("tc:"))
async def tc(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, tid, uid = c.data.split(":")
    async with Session() as s: e = await s.get(TEntry, (int(tid), int(uid)))
    await c.message.answer(f"Did ₦{e.amount:,} actually arrive in your bank account?", reply_markup=kb([[("Yes, it arrived", f"tc2:{tid}:{uid}"), ("Cancel", "adm")]])); await c.answer()
@r.callback_query(F.data.startswith("tc2:"))
async def tc2(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, tid, uid = c.data.split(":"); tid, uid = int(tid), int(uid)
    async with Session() as s, s.begin():
        x = await s.execute(update(TEntry).where(TEntry.tournament_id == tid, TEntry.user_id == uid, TEntry.status == "submitted").values(status="confirmed", reviewed_by=c.from_user.id))
        if x.rowcount != 1: return await c.answer("Already handled", show_alert=True)
        t = await s.get(Tournament, tid); await audit(s, c.from_user.id, "tournament.pay_confirm", tid, {"user": uid})
        aff = await mark_valid(s, uid, "tournament")
    await safe_send(bot, uid, text=f"✅ Payment confirmed. You are registered for <b>{esc(t.name)}</b>. Room details will be sent here before the start.")
    if aff: await notify_valid(aff)
    await c.message.answer("Confirmed. Player notified."); await c.answer()
@r.callback_query(F.data.startswith("tx:"))
async def tx(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, tid, uid = c.data.split(":"); tid, uid = int(tid), int(uid)
    async with Session() as s, s.begin():
        x = await s.execute(delete(TEntry).where(TEntry.tournament_id == tid, TEntry.user_id == uid, TEntry.status == "submitted"))
        if x.rowcount != 1: return await c.answer("Already handled", show_alert=True)
        await audit(s, c.from_user.id, "tournament.pay_reject", tid, {"user": uid})
    await safe_send(bot, uid, text="❌ We could not verify your tournament payment. Please contact support.")
    await c.answer("Rejected")

async def restore_stock(s, o):
    """Give the reserved unit back when an order is rejected or expires."""
    await s.execute(update(Product).where(Product.id == o.product_id, Product.stock.is_not(None)).values(stock=Product.stock + 1))

# ================= affiliate tracking hooks =================
async def track_referral(uid, payload):
    """Record who brought a brand-new user. One referrer per user, never yourself, never an existing customer."""
    code = payload[:16].upper()
    async with Session() as s, s.begin():
        if not await feature_on(s, "affiliate"): return
        u = await s.get(User, uid)
        if not u or now() - u.created_at > timedelta(hours=1): return
        if await s.get(Referral, uid): return
        a = (await s.scalars(select(Affiliate).where(Affiliate.code == code, Affiliate.status == "approved"))).first()
        if not a or a.tg_id == uid: return
        s.add(Referral(user_id=uid, affiliate_id=a.tg_id)); await audit(s, uid, "affiliate.referral", a.tg_id)
async def mark_valid(s, uid, via):
    """Call after a payment is CONFIRMED by a person (or by Telegram for Stars). Returns the affiliate to notify."""
    r = await s.execute(update(Referral).where(Referral.user_id == uid, Referral.valid_at.is_(None)).values(valid_at=now(), valid_via=via))
    if r.rowcount != 1: return None
    return (await s.get(Referral, uid)).affiliate_id
async def notify_valid(aff):
    await safe_send(bot, aff, text="🎉 One of your referrals just made a confirmed payment. It counts after the review period.")
