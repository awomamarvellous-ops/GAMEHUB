"""Finance and safety tools: users (suspend/block), sales + profit reports, expenses, backup/restore,
1v1 money settings, tournament results + leaderboard + registrations."""
import asyncio, io, json, random, re, secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, BufferedInputFile, InlineKeyboardButton as B, InlineKeyboardMarkup as M
from sqlalchemy import select, func, text, update, delete, or_, and_, DateTime
from sqlalchemy.dialects.postgresql import insert as pg_insert
from bot import bot, kb, show, esc, safe_send, need, Throttle, acat, feature_on, cached, rule_on, rules_state, bust_rules, RULES
from config import settings
from db import *
from perms import audit, can

xr = Router()
xr.message.middleware(Throttle()); xr.callback_query.middleware(Throttle())
LAGOS = ZoneInfo("Africa/Lagos")
n_ = lambda v: f"₦{v:,}"

# ================= users: suspend / block =================
class FU(StatesGroup): uid = State()
@xr.callback_query(F.data == "aus")
async def aus(c: CallbackQuery):
    if not await need(c, "users.manage"): return
    async with Session() as s: bad = (await s.scalars(select(User).where(User.status != "active").limit(10))).all()
    await show(c, "🚫 <b>Users</b>\nSuspended or blocked accounts are shown below.", kb([[(f"{u.status}: {u.name or u.tg_id}", f"us:{u.tg_id}:v")] for u in bad] + [[("🔎 Find by Telegram ID", "ausf")], [("⬅️ Back", "ag:people")]]))
@xr.callback_query(F.data == "ausf")
async def ausf(c: CallbackQuery, state: FSMContext):
    if not await need(c, "users.manage"): return
    await state.set_state(FU.uid); await c.message.answer("Send the person's numeric Telegram ID."); await c.answer()
async def user_card(target, uid):
    async with Session() as s:
        u = await s.get(User, uid)
        if not u: return None, None
        orders = await s.scalar(select(func.count()).select_from(Order).where(Order.user_id == uid))
        spent = await s.scalar(select(func.coalesce(func.sum(Order.amount), 0)).where(Order.user_id == uid, Order.status == "COMPLETED", Order.currency == "NGN"))
    return (f"👤 <b>{esc(u.name or '')}</b> {('@' + u.username) if u.username else ''}\nID: <code>{uid}</code>\nStatus: <b>{u.status}</b> · role: {u.role}\nOrders: {orders} · spent {n_(spent)}",
            kb([[("✅ Active", f"us:{uid}:active"), ("⏸ Suspend", f"us:{uid}:suspended"), ("⛔ Block", f"us:{uid}:blocked")], [("⬅️ Back", "aus")]]))
@xr.message(FU.uid, F.text)
async def fu_uid(m: Message, state: FSMContext):
    async with Session() as s:
        if not await can(s, m.from_user.id, "users.manage"): return await m.answer("Access denied")
    if not m.text.strip().isdigit(): return await m.answer("Send numbers only.")
    t, mk = await user_card(m, int(m.text.strip()))
    await state.clear(); await m.answer(t or "No user with that ID has used the bot.", reply_markup=mk)
@xr.callback_query(F.data.startswith("us:"))
async def us(c: CallbackQuery):
    if not await need(c, "users.manage"): return
    _, uid, st = c.data.split(":"); uid = int(uid)
    if st != "v":
        if uid == settings.owner_id: return await c.answer("The owner cannot be restricted.", show_alert=True)
        async with Session() as s, s.begin():
            u = await s.get(User, uid); u.status = st; await audit(s, c.from_user.id, "user.status", uid, {"to": st})
        Throttle.cache.pop(uid, None)      # the change applies on their very next tap
        if st != "active": await safe_send(bot, uid, text="Your account has been restricted. Contact the administrator.") if st == "suspended" else None
    t, mk = await user_card(c, uid); await show(c, t, mk)

# ================= reports =================
@xr.callback_query(F.data == "rpt")
async def rpt(c: CallbackQuery):
    if not await need(c, "analytics.view"): return
    await show(c, "💰 <b>Sales and profit</b>\nPick a period.", kb([[("Today", "rpd:1"), ("Last 7 days", "rpd:7"), ("Last 30 days", "rpd:30")], [("⬅️ Back", "ag:reports")]]))
@xr.callback_query(F.data.startswith("rpd:"))
async def rpd(c: CallbackQuery):
    if not await need(c, "analytics.view"): return
    d = int(c.data[4:]); nowl = datetime.now(LAGOS)
    start = nowl.replace(hour=0, minute=0, second=0, microsecond=0) if d == 1 else nowl - timedelta(days=d)
    async with Session() as s:
        x = await calc(s, start)
        st = (await s.execute(select(func.count(), func.coalesce(func.sum(Order.amount), 0), func.coalesce(func.sum(Order.cost), 0)).where(Order.status == "COMPLETED", Order.currency == "XTR", Order.updated_at >= start))).one()
    label = {1: "Today", 7: "Last 7 days", 30: "Last 30 days"}[d]
    t = (f"💰 <b>{label}</b>\n\n🛍 Shop: {x['sn']} sales · revenue {n_(x['sr'])} · cost {n_(x['sc'])}\n"
         f"🏆 Tournaments settled: {x['tn']} · fees {n_(x['tf'])} − prizes {n_(x['tp'])} − event costs {n_(x['tc'])}\n"
         f"🔁 Rentals: {n_(x['rent'])}\n⚔️ 1v1 commission: {n_(x['fee'])}\n🧾 Other expenses: {n_(x['exp'])}\n\n<b>Revenue {n_(x['rev'])}\nCosts {n_(x['cost'])}\nNet profit {n_(x['profit'])}</b>")
    if st[0]: t += f"\n\n⭐ Stars shop: {st[0]} sales · {st[1]} ★ revenue · {st[2]} ★ cost · {st[1] - st[2]} ★ profit"
    t += f"\n\n💼 Tournament money held, not yet settled (NOT profit): {n_(x['held'])}\n<i>1v1 stakes belong to the players, so only the commission counts.</i>"
    await show(c, t, kb([[("⬅️ Back", "rpt")]]))

# ================= expenses =================
class EX(StatesGroup): label = State(); amount = State()
@xr.callback_query(F.data == "aexp")
async def aexp(c: CallbackQuery):
    if not await need(c, "analytics.view"): return
    async with Session() as s: es = (await s.scalars(select(Expense).order_by(Expense.id.desc()).limit(10))).all()
    await show(c, "🧾 <b>Expenses</b>\nOther costs that reduce your profit.\n\n" + ("\n".join(f"• {esc(e.label)} · {n_(e.amount)}" for e in es) or "None yet."), kb([[("➕ Add expense", "aexn")], [("⬅️ Back", "ag:reports")]]))
@xr.callback_query(F.data == "aexn")
async def aexn(c: CallbackQuery, state: FSMContext):
    if not await need(c, "analytics.view"): return
    await state.set_state(EX.label); await c.message.answer("What is the expense for? Example: Prize payout, ads, data."); await c.answer()
@xr.message(EX.label, F.text)
async def ex1(m: Message, state: FSMContext): await state.update_data(label=m.text[:120]); await state.set_state(EX.amount); await m.answer("Amount in ₦?")
@xr.message(EX.amount, F.text)
async def ex2(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Send a whole number.")
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "analytics.view"): return await m.answer("Access denied")
        s.add(Expense(label=d["label"], amount=int(m.text), by=m.from_user.id)); await audit(s, m.from_user.id, "expense.add", d["label"], {"amount": int(m.text)})
    await state.clear(); await m.answer("Recorded.", reply_markup=kb([[("🧾 Expenses", "aexp")]]))

# ================= backup / restore =================
async def dump() -> bytes:
    data = {}
    async with Session() as s:
        for t in Base.metadata.sorted_tables:
            rows = (await s.execute(select(t))).mappings().all()
            data[t.name] = [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in rows]
    return json.dumps({"v": 1, "at": now().isoformat(), "tables": data}, default=str).encode()
async def restore(raw: bytes) -> int:
    obj = json.loads(raw); total = 0
    async with Session() as s, s.begin():
        for t in Base.metadata.sorted_tables:
            if t.name == "audit_logs": continue          # the audit log is append-only and never restored over
            pk = [c.name for c in t.primary_key.columns]
            for row in obj["tables"].get(t.name, []):
                vals = {}
                for col in t.columns:
                    v = row.get(col.name)
                    vals[col.name] = datetime.fromisoformat(v) if v is not None and isinstance(col.type, DateTime) else v
                st = pg_insert(t).values(**vals); rest = {k: v for k, v in vals.items() if k not in pk}
                await s.execute(st.on_conflict_do_update(index_elements=pk, set_=rest) if rest else st.on_conflict_do_nothing()); total += 1
        for t in Base.metadata.sorted_tables:            # keep auto-numbering ahead of restored ids
            if "id" in t.columns and t.columns["id"].primary_key:
                await s.execute(text(f"SELECT setval(pg_get_serial_sequence('{t.name}','id'), COALESCE((SELECT MAX(id) FROM {t.name}),1))"))
    return total
async def send_backup(chat, note="💾 GAMEHUB backup"):
    raw = await dump(); await bot.send_document(chat, BufferedInputFile(raw, filename=f"gamehub-backup-{now():%Y%m%d-%H%M}.json"), caption=note + "\nKeep this file private. It contains customer data.")
class BK(StatesGroup): file = State()
@xr.callback_query(F.data == "abk")
async def abk(c: CallbackQuery):
    if not await need(c, "backup.manage"): return
    await show(c, "💾 <b>Backup and restore</b>\nA backup is sent to you automatically every day. You can also take one now.", kb([[("📤 Back up now", "abn")], [("📥 Restore from file", "abr")], [("⬅️ Back", "ag:settings")]]))
@xr.callback_query(F.data == "abn")
async def abn(c: CallbackQuery):
    if not await need(c, "backup.manage"): return
    await send_backup(c.from_user.id, "💾 Manual backup")
    async with Session() as s, s.begin(): await audit(s, c.from_user.id, "backup.manual")
    await c.answer("Sent")
@xr.callback_query(F.data == "abr")
async def abr(c: CallbackQuery, state: FSMContext):
    if not await need(c, "backup.manage"): return
    await state.set_state(BK.file); await c.message.answer("Send the backup file (.json). Records in it will overwrite matching records here. Nothing is deleted."); await c.answer()
@xr.message(BK.file, F.document)
async def bk_file(m: Message, state: FSMContext):
    async with Session() as s:
        if not await can(s, m.from_user.id, "backup.manage"): return
    await state.update_data(fid=m.document.file_id)
    await m.answer("Restore this file now?", reply_markup=kb([[("✅ Yes, restore", "abr2"), ("Cancel", "adm")]]))
@xr.callback_query(F.data == "abr2")
async def abr2(c: CallbackQuery, state: FSMContext):
    if not await need(c, "backup.manage"): return
    d = await state.get_data()
    if not d.get("fid"): return await c.answer("Send the file first.", show_alert=True)
    buf = io.BytesIO(); await bot.download(d["fid"], destination=buf)
    try: n = await restore(buf.getvalue())
    except Exception as e: return await c.message.answer(f"Restore failed, nothing was changed. ({esc(str(e))[:150]})")
    async with Session() as s, s.begin(): await audit(s, c.from_user.id, "backup.restore", detail={"rows": n})
    await state.clear(); await c.message.answer(f"✅ Restored {n} records."); await c.answer()

# ================= 1v1 money settings (owner only) =================
class SM(StatesGroup): val = State()
KEYS = {"stake_min": "Minimum stake (₦)", "stake_max": "Maximum stake (₦)", "commission": "Commission (%)"}
async def sm_text():
    async with Session() as s:
        g = {}
        for k, d in (("stakes_on", "0"), ("stake_min", "500"), ("stake_max", "20000"), ("commission", "10")):
            r = await s.get(Setting, k); g[k] = r.value if r else d
    return (f"⚔️ <b>1v1 money</b>\nStake matches: <b>{'ON' if g['stakes_on'] == '1' else 'OFF'}</b>\nMin stake: {n_(int(g['stake_min']))}\nMax stake: {n_(int(g['stake_max']))}\nCommission: {g['commission']}%\n\n"
            "<i>Players pay your bank account, staff confirm, staff pay winners and mark it paid. Real-money matches can need a licence and can breach game or platform rules. Turn it on only when you have approval.</i>"), g["stakes_on"] == "1"
@xr.callback_query(F.data == "asm")
async def asm(c: CallbackQuery):
    if not await need(c, "stakes.settings"): return
    t, on = await sm_text()
    await show(c, t, kb([[("Turn OFF" if on else "Turn ON", "smt")], [(l, f"sms:{k}") for k, l in list(KEYS.items())[:2]], [("Commission %", "sms:commission")], [("⬅️ Back", "ag:settings")]]))
@xr.callback_query(F.data == "smt")
async def smt(c: CallbackQuery):
    if not await need(c, "stakes.settings"): return
    async with Session() as s, s.begin():
        r = await s.get(Setting, "stakes_on"); new = "0" if r and r.value == "1" else "1"
        if r: r.value = new
        else: s.add(Setting(key="stakes_on", value=new))
        await audit(s, c.from_user.id, "stakes.toggle", detail={"on": new})
    await c.answer("Stake matches are now " + ("ON" if new == "1" else "OFF"), show_alert=True); await asm(c)
@xr.callback_query(F.data.startswith("sms:"))
async def sms(c: CallbackQuery, state: FSMContext):
    if not await need(c, "stakes.settings"): return
    await state.update_data(key=c.data[4:]); await state.set_state(SM.val); await c.message.answer(f"Send the new value for {KEYS[c.data[4:]]} (whole number)."); await c.answer()
@xr.message(SM.val, F.text)
async def sm_val(m: Message, state: FSMContext):
    d = await state.get_data()
    if not m.text.isdigit() or (d["key"] == "commission" and int(m.text) > 50): return await m.answer("Send a whole number (commission up to 50).")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "stakes.settings"): return await m.answer("Access denied")
        r = await s.get(Setting, d["key"])
        if r: r.value = m.text
        else: s.add(Setting(key=d["key"], value=m.text))
        await audit(s, m.from_user.id, "stakes.setting", d["key"], {"v": m.text})
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("⚔️ 1v1 money", "asm")]]))

# ================= tournaments: my registrations, results, leaderboard, cost =================
ICON = {"confirmed": "✅ confirmed", "submitted": "⏳ payment being checked", "pending": "🕓 awaiting your payment"}
@xr.callback_query(F.data == "tmy")
async def tmy(c: CallbackQuery):
    async with Session() as s:
        rows = (await s.execute(select(Tournament, TEntry.status).join(TEntry, TEntry.tournament_id == Tournament.id).where(TEntry.user_id == c.from_user.id).order_by(Tournament.id.desc()).limit(10))).all()
    await show(c, "📋 <b>My registrations</b>" if rows else "You have not registered for any tournament yet.", kb([[(f"{t.name} · {ICON.get(st, st)}", f"tv:{t.id}")] for t, st in rows] + [[("⬅️ Back", "tour")]]))
@xr.callback_query(F.data == "tlb")
async def tlb(c: CallbackQuery):
    pts = {1: 5, 2: 3, 3: 1}
    async with Session() as s:
        rs = (await s.scalars(select(TResult))).all(); score = {}
        for r in rs:
            d = score.setdefault(r.user_id, [0, 0, 0, 0]); d[0] += pts.get(r.place, 0); d[r.place] += 1
        top = sorted(score.items(), key=lambda kv: -kv[1][0])[:10]; lines = []
        for i, (u, d) in enumerate(top):
            x = await s.get(User, u); lines.append(f"{i+1}. {esc((x.name if x else None) or str(u))} · {d[0]} pts · 🥇{d[1]} 🥈{d[2]} 🥉{d[3]}")
        champs = (await s.execute(select(Tournament.name, TResult.user_id).join(TResult, TResult.tournament_id == Tournament.id).where(TResult.place == 1).order_by(Tournament.id.desc()).limit(5))).all()
        ch = [f"🏆 {esc(n)} — {esc(((await s.get(User, u)).name) or str(u))}" for n, u in champs]
    await show(c, "🏅 <b>Tournament leaderboard</b>\n<i>Verified results recorded by GAMEHUB staff. 🥇5 🥈3 🥉1 points.</i>\n\n" + ("\n".join(lines) or "No results yet.") + ("\n\n<b>Recent champions</b>\n" + "\n".join(ch) if ch else ""), kb([[("⬅️ Back", "tour")]]))
class TR(StatesGroup): ids = State()
class TC(StatesGroup): val = State()
@xr.callback_query(F.data.startswith("trs:"))
async def trs(c: CallbackQuery, state: FSMContext):
    if not await need(c, "tournaments.manage"): return
    await state.update_data(tid=int(c.data[4:])); await state.set_state(TR.ids)
    await c.message.answer("Send the Telegram IDs of 1st, 2nd and 3rd place, separated by commas. Use - to skip a place.\nExample: 111111, 222222, -\nOnly confirmed players can be recorded."); await c.answer()
@xr.message(TR.ids, F.text)
async def tr_ids(m: Message, state: FSMContext):
    d = await state.get_data(); parts = [p.strip() for p in m.text.split(",")][:3]
    if not parts or any(p != "-" and not p.isdigit() for p in parts): return await m.answer("Send IDs separated by commas, like: 111, 222, -")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "tournaments.manage"): return await m.answer("Access denied")
        t = await s.get(Tournament, d["tid"]); saved = []
        for place, p in enumerate(parts, 1):
            if p == "-": continue
            e = await s.get(TEntry, (d["tid"], int(p)))
            if not e or e.status != "confirmed": return await m.answer(f"{p} is not a confirmed player in this tournament.")
            saved.append((place, int(p)))
        for place, uid in saved:
            old = await s.get(TResult, (d["tid"], place))
            if old: old.user_id = uid
            else: s.add(TResult(tournament_id=d["tid"], place=place, user_id=uid))
        t.status = "closed"; await audit(s, m.from_user.id, "tournament.results", d["tid"], {"places": saved})
    await state.clear()
    for place, uid in saved: await safe_send(bot, uid, text=f"{['🥇','🥈','🥉'][place-1]} Congratulations! You placed #{place} in <b>{esc(t.name)}</b>.")
    await m.answer("Results recorded and the tournament is closed. It now counts on the leaderboard.", reply_markup=kb([[("🏆 Tournaments", "atour")]]))
@xr.callback_query(F.data.startswith("tco:"))
async def tco(c: CallbackQuery, state: FSMContext):
    if not await need(c, "tournaments.manage"): return
    await state.update_data(tid=int(c.data[4:])); await state.set_state(TC.val)
    await c.message.answer("Total cost of this event to you in ₦ (prize money, ads, etc.). Used for profit only."); await c.answer()
@xr.message(TC.val, F.text)
async def tc_val(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Send a whole number.")
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "tournaments.manage"): return await m.answer("Access denied")
        t = await s.get(Tournament, d["tid"]); t.cost = int(m.text); await audit(s, m.from_user.id, "tournament.cost", d["tid"], {"cost": int(m.text)})
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("🏆 Tournaments", "atour")]]))

# ================= per-category price ranges =================
class RG(StatesGroup): val = State()
@xr.callback_query(F.data.startswith("crg:"))
async def crg(c: CallbackQuery, state: FSMContext):
    if not await need(c, "categories.manage"): return
    await state.update_data(cid=int(c.data[4:])); await state.set_state(RG.val)
    await c.message.answer("Send the price steps for THIS category, separated by commas (up to 5).\nExample: <code>5000, 20000, 50000</code> gives Under 5k, 5k–20k, 20k–50k, 50k+.\nSend - to let the bot work the ranges out from the category's prices."); await c.answer()
@xr.message(RG.val, F.text)
async def rg_val(m: Message, state: FSMContext):
    d = await state.get_data(); t = m.text.strip()
    if t == "-": val = None
    else:
        try: nums = sorted({int(x) for x in t.replace(" ", "").split(",") if x})
        except ValueError: return await m.answer("Send numbers separated by commas, like: 5000, 20000, 50000")
        if not nums or len(nums) > 5 or nums[0] <= 0: return await m.answer("Send 1 to 5 numbers above zero.")
        val = ",".join(map(str, nums))
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "categories.manage"): return await m.answer("Access denied")
        x = await s.get(Category, d["cid"]); x.ranges = val; await audit(s, m.from_user.id, "category.ranges", d["cid"], {"ranges": val})
    await state.clear(); await m.answer("Saved. Customers now see these price filters in that category.", reply_markup=kb([[("🗂 Categories", "acat")]]))

# ================= partner profit share (owner 60% / partner 40% by default) =================
EPOCH = datetime(2000, 1, 1, tzinfo=LAGOS)
class PS(StatesGroup): pid = State(); pct = State(); pay = State()
async def calc(s, start):
    async def one(q): return (await s.execute(q)).one()
    sn, sr, sc_ = await one(select(func.count(), func.coalesce(func.sum(Order.amount), 0), func.coalesce(func.sum(Order.cost), 0)).where(Order.status == "COMPLETED", Order.currency == "NGN", Order.updated_at >= start))
    ts = (await s.scalars(select(Tournament).where(Tournament.settled.is_(True), Tournament.settled_at >= start))).all(); tf = tp = tc_ = 0
    for t in ts:     # a tournament only becomes profit once settled: fees minus prizes paid minus event cost
        tf += await s.scalar(select(func.coalesce(func.sum(TEntry.amount), 0)).where(TEntry.tournament_id == t.id, TEntry.status == "confirmed")); tp += t.prize_paid; tc_ += t.cost
    held = await s.scalar(select(func.coalesce(func.sum(TEntry.amount), 0)).select_from(TEntry).join(Tournament, Tournament.id == TEntry.tournament_id).where(Tournament.settled.is_not(True), TEntry.status == "confirmed"))
    fee = await s.scalar(select(func.coalesce(func.sum(Match.fee), 0)).where(Match.status == "COMPLETED", Match.stake > 0, Match.created_at >= start))
    exp = await s.scalar(select(func.coalesce(func.sum(Expense.amount), 0)).where(Expense.at >= start))
    rent = await s.scalar(select(func.coalesce(func.sum(OrderPayment.amount), 0)).where(OrderPayment.kind == "rent", OrderPayment.at >= start))
    rev = sr + tf + fee + rent; cost = sc_ + tp + tc_ + exp
    return dict(rent=rent, sn=sn, sr=sr, sc=sc_, tn=len(ts), tf=tf, tp=tp, tc=tc_, held=held, fee=fee, exp=exp, rev=rev, cost=cost, profit=rev - cost)
async def pnums(s):
    pid = await s.get(Setting, "partner_id"); pc = await s.get(Setting, "partner_pct")
    pid = int(pid.value) if pid else None; pct = (int(pc.value) if pc else 40) if pid else 0     # no partner set: the owner keeps 100%
    profit = (await calc(s, EPOCH))["profit"]; pool = max(profit, 0)       # a loss is not shared out as a debt
    earned = pool * pct // 100
    paid = await s.scalar(select(func.coalesce(func.sum(PartnerPayout.amount), 0)))
    return pid, pct, profit, earned, paid, earned - paid, pool - earned
@xr.callback_query(F.data == "myearn")
async def myearn(c: CallbackQuery):
    if not await need(c, "partner.view"): return
    async with Session() as s: bal = (await pnums(s))[5]
    await show(c, f"💼 <b>My balance</b>\n\n💰 <b>{n_(bal)}</b>", kb([[("🔄 Refresh", "myearn")], [("⬅️ Back", "adm")]]))
@xr.callback_query(F.data == "apsplit")
async def apsplit(c: CallbackQuery):
    if not await need(c, "partner.manage"): return
    async with Session() as s:
        pid, pct, profit, earned, paid, bal, mine = await pnums(s)
        who = await s.get(User, pid) if pid else None
    await show(c, f"🤝 <b>Partner split</b>\nPartner: {esc((who.name or '') if who else 'not set')} {f'(<code>{pid}</code>)' if pid else ''}\nShares: partner <b>{pct}%</b> · you <b>{100 - pct}%</b>\n\n"
                  f"All-time net profit: {n_(profit)}\nYour share: {n_(mine)}\nPartner earned: {n_(earned)} · paid out: {n_(paid)} · <b>balance {n_(bal)}</b>",
               kb([[("👤 Set partner", "apsid"), ("% Set share", "apspct")], [("💸 Record payout to partner", "apspay")], [("⬅️ Back", "ag:settings")]]))
@xr.callback_query(F.data.in_({"apsid", "apspct", "apspay"}))
async def aps_ask(c: CallbackQuery, state: FSMContext):
    if not await need(c, "partner.manage"): return
    k = c.data[3:]; await state.set_state({"id": PS.pid, "pct": PS.pct, "pay": PS.pay}[k])
    await c.message.answer({"id": "Send the partner's numeric Telegram ID. They must have started the bot.", "pct": "Partner's share in percent (1 to 99). Example: 40", "pay": "How much (₦) did you pay the partner?"}[k]); await c.answer()
@xr.message(PS.pid, F.text)
async def ps_pid(m: Message, state: FSMContext):
    t = m.text.strip()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "partner.manage"): return await m.answer("Access denied")
        if not t.isdigit() or int(t) == settings.owner_id or not await s.get(User, int(t)): return await m.answer("That ID is not valid, or that person has not started the bot.")
        row = await s.get(Setting, "partner_id")
        if row: row.value = t
        else: s.add(Setting(key="partner_id", value=t))
        pc = await s.get(Setting, "partner_pct")
        if not pc: s.add(Setting(key="partner_pct", value="40"))
        await audit(s, m.from_user.id, "partner.set", t)
    await state.clear(); await safe_send(bot, int(t), text="🤝 You are now set up as a GAMEHUB partner. Open ⚙️ Admin, then 💼 My earnings, to see your share.")
    await m.answer("Partner saved.", reply_markup=kb([[("🤝 Partner split", "apsplit")]]))
@xr.message(PS.pct, F.text)
async def ps_pct(m: Message, state: FSMContext):
    if not m.text.isdigit() or not 1 <= int(m.text) <= 99: return await m.answer("Send a number from 1 to 99.")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "partner.manage"): return await m.answer("Access denied")
        row = await s.get(Setting, "partner_pct")
        if row: row.value = m.text
        else: s.add(Setting(key="partner_pct", value=m.text))
        await audit(s, m.from_user.id, "partner.pct", detail={"pct": m.text})
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("🤝 Partner split", "apsplit")]]))
@xr.message(PS.pay, F.text)
async def ps_pay(m: Message, state: FSMContext):
    if not m.text.isdigit() or int(m.text) <= 0: return await m.answer("Send a whole number above zero.")
    amt = int(m.text)
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "partner.manage"): return await m.answer("Access denied")
        pid, _, _, _, _, bal, _ = await pnums(s)
        if amt > bal: return await m.answer(f"That is more than the partner's balance ({n_(bal)}).")
        s.add(PartnerPayout(amount=amt, by=m.from_user.id)); await audit(s, m.from_user.id, "partner.payout", pid, {"amount": amt})
    await state.clear()
    if pid: await safe_send(bot, pid, text=f"💸 A payout of {n_(amt)} was recorded for you.")
    await m.answer("Recorded. The partner's balance is reduced.", reply_markup=kb([[("🤝 Partner split", "apsplit")]]))

# ================= analytics + every user =================
@xr.callback_query(F.data == "ana")
async def ana(c: CallbackQuery):
    if not await need(c, "analytics.view"): return
    t = now()
    async with Session() as s:
        q = lambda *w: s.scalar(select(func.count()).select_from(User).where(*w))
        total = await q(); a1 = await q(User.last_seen >= t - timedelta(days=1)); a7 = await q(User.last_seen >= t - timedelta(days=7)); a30 = await q(User.last_seen >= t - timedelta(days=30))
        n1 = await q(User.created_at >= t - timedelta(days=1)); n7 = await q(User.created_at >= t - timedelta(days=7)); bad = await q(User.status != "active")
        done = await s.scalar(select(func.count()).select_from(Order).where(Order.status == "COMPLETED"))
        wait = (await s.scalar(select(func.count()).select_from(Order).where(Order.status.in_(["PAYMENT_SUBMITTED", "UNDER_REVIEW"])))) + (await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.status == "submitted"))) + (await s.scalar(select(func.count()).select_from(MPay).where(MPay.status == "submitted")))
        live = await s.scalar(select(func.count()).select_from(Match).where(Match.status.in_(["LIVE", "AWAITING_STAKES", "VERIFYING", "DISPUTED"])))
    await show(c, f"📈 <b>Analytics</b>\n\n👥 Total users: <b>{total}</b>\n🟢 Active today: {a1}\n🟢 Active this week: {a7}\n🟡 Active this month: {a30}\n⚪ Inactive (30+ days): {total - a30}\n"
                  f"🆕 New today: {n1} · this week: {n7}\n🚫 Suspended or blocked: {bad}\n\n📦 Completed orders: {done}\n💳 Payments waiting: {wait}\n⚔️ Matches in progress: {live}",
               kb([[("👥 All users", "usl:0"), ("🔎 Find user", "ausf")], [("💰 Sales & profit", "rpt"), ("📊 Overview", "aover")], [("⬅️ Back", "ag:reports")]]))
@xr.callback_query(F.data.startswith("usl:"))
async def usl(c: CallbackQuery):
    if not await need(c, "analytics.view"): return
    page, PAGE, t = int(c.data[4:]), 10, now()
    async with Session() as s:
        total = await s.scalar(select(func.count()).select_from(User))
        us_ = (await s.scalars(select(User).order_by(User.last_seen.desc().nulls_last(), User.created_at.desc()).offset(page * PAGE).limit(PAGE))).all()
    def icon(u):
        if u.status != "active": return "🚫"
        if not u.last_seen: return "⚪"
        return "🟢" if t - u.last_seen < timedelta(days=7) else "🟡" if t - u.last_seen < timedelta(days=30) else "⚪"
    rows = [[(f"{icon(u)} {u.name or u.tg_id}", f"us:{u.tg_id}:v")] for u in us_]
    nav = ([("⬅️ Prev", f"usl:{page-1}")] if page else []) + ([("Next ➡️", f"usl:{page+1}")] if (page + 1) * PAGE < total else [])
    await show(c, f"👥 <b>Users</b> {page*PAGE+1}–{min((page+1)*PAGE, total)} of {total}\n🟢 this week · 🟡 this month · ⚪ inactive · 🚫 restricted", kb(rows + ([nav] if nav else []) + [[("⬅️ Back", "ana")]]))

# ================= tournament prizes + settlement =================
class TPP(StatesGroup): val = State()
@xr.callback_query(F.data.startswith("tpp:"))
async def tpp(c: CallbackQuery, state: FSMContext):
    if not await need(c, "tournaments.manage"): return
    async with Session() as s: t = await s.get(Tournament, int(c.data[4:]))
    if t.settled: return await c.answer("This tournament is already settled.", show_alert=True)
    await state.update_data(tid=t.id); await state.set_state(TPP.val)
    await c.message.answer("Total prize money you paid out to winners for this tournament, in ₦ (the full total, not just the latest payment)."); await c.answer()
@xr.message(TPP.val, F.text)
async def tpp_val(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Send a whole number.")
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "tournaments.manage"): return await m.answer("Access denied")
        t = await s.get(Tournament, d["tid"])
        if t.settled: return await m.answer("Already settled.")
        t.prize_paid = int(m.text); await audit(s, m.from_user.id, "tournament.prizes", d["tid"], {"paid": int(m.text)})
    await state.clear(); await m.answer("Saved. Tap Settle when everything is paid.", reply_markup=kb([[("🏆 Tournaments", "atour")]]))
@xr.callback_query(F.data.startswith("tse:"))
async def tse(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    tid = int(c.data[4:])
    async with Session() as s:
        t = await s.get(Tournament, tid)
        fees = await s.scalar(select(func.coalesce(func.sum(TEntry.amount), 0)).where(TEntry.tournament_id == tid, TEntry.status == "confirmed"))
        waiting = await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.tournament_id == tid, TEntry.status == "submitted"))
    if t.settled: return await c.answer("Already settled.", show_alert=True)
    if waiting: return await c.answer(f"{waiting} payment(s) still need checking first.", show_alert=True)
    await c.message.answer(f"✅ <b>Settle {esc(t.name)}</b>\nFees collected: {n_(fees)}\nPrizes paid: {n_(t.prize_paid)}\nEvent cost: {n_(t.cost)}\n<b>Profit: {n_(fees - t.prize_paid - t.cost)}</b>\n\nOnly after settling does this count as profit.",
                           reply_markup=kb([[("Yes, settle", f"tse2:{tid}"), ("Cancel", "adm")]])); await c.answer()
@xr.callback_query(F.data.startswith("tse2:"))
async def tse2(c: CallbackQuery):
    if not await need(c, "tournaments.manage"): return
    tid = int(c.data[5:])
    async with Session() as s, s.begin():
        r = await s.execute(update(Tournament).where(Tournament.id == tid, Tournament.settled.is_not(True)).values(settled=True, settled_at=now(), status="closed"))
        if r.rowcount != 1: return await c.answer("Already settled.", show_alert=True)
        await audit(s, c.from_user.id, "tournament.settle", tid)
    await c.message.answer("Settled. Its profit now counts in your reports."); await c.answer()

# ================= broadcast: message, WhatsApp group, tournament =================
async def blast(ids, by, label, send):
    ok = 0
    for u in ids:                       # about 20 messages a second, under Telegram's limit
        try:
            if await send(u): ok += 1
        except Exception: pass
        await asyncio.sleep(0.05)
    await safe_send(bot, by, text=f"📣 {label}: delivered to {ok} of {len(ids)} people.")
async def audience():
    async with Session() as s: return list(await s.scalars(select(User.tg_id).where(User.status == "active", User.alerts_ok.is_not(False))))   # people who turned alerts off are respected
@xr.callback_query(F.data == "abc")
async def abc_menu(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    await show(c, "📣 <b>Broadcast</b>\nSend to every active user who has alerts on.", kb([[("✏️ Message only", "abcm"), ("🔗 Feature or page", "abf")], [("🛍 Product", "abp"), ("🏆 Tournament", "abt")], [("💬 WhatsApp group", "abw")], [("⬅️ Back", "ag:people")]]))
class WA(StatesGroup): link = State()
@xr.callback_query(F.data == "abw")
async def abw(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    async with Session() as s: l = await s.get(Setting, "wa_link")
    await show(c, "💬 <b>WhatsApp group broadcast</b>\nCurrent link: " + (esc(l.value) if l else "not set"), kb(([[("📤 Send to everyone", "abws")]] if l else []) + [[("✏️ Set or change link", "abwl")], [("⬅️ Back", "abc")]]))
@xr.callback_query(F.data == "abwl")
async def abwl(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    await state.set_state(WA.link); await c.message.answer("Send the WhatsApp group invite link (it starts with https://chat.whatsapp.com/)."); await c.answer()
@xr.message(WA.link, F.text)
async def wa_link(m: Message, state: FSMContext):
    t = m.text.strip()
    if not t.startswith(("https://chat.whatsapp.com/", "https://wa.me/", "https://whatsapp.com/")): return await m.answer("That is not a WhatsApp link. It should start with https://chat.whatsapp.com/")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "announcements.send"): return await m.answer("Access denied")
        r = await s.get(Setting, "wa_link")
        if r: r.value = t
        else: s.add(Setting(key="wa_link", value=t))
        await audit(s, m.from_user.id, "broadcast.wa_link")
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("💬 WhatsApp broadcast", "abw")]]))
@xr.callback_query(F.data == "abws")
async def abws(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    n = len(await audience()); await c.message.answer(f"Send the WhatsApp invite to {n} people?", reply_markup=kb([[("Yes, send", "abws2"), ("Cancel", "abc")]])); await c.answer()
@xr.callback_query(F.data == "abws2")
async def abws2(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    async with Session() as s, s.begin(): l = await s.get(Setting, "wa_link"); await audit(s, c.from_user.id, "broadcast.whatsapp")
    ids = await audience(); mk = M(inline_keyboard=[[B(text="💬 Join WhatsApp group", url=l.value)]])
    asyncio.create_task(blast(ids, c.from_user.id, "WhatsApp invite", lambda u: safe_send(bot, u, text="💬 <b>Join the GAMEHUB community on WhatsApp</b>\nNews, tournaments and support in one place.", reply_markup=mk)))
    await c.message.answer(f"Sending to {len(ids)} people. I will tell you when it finishes."); await c.answer()
@xr.callback_query(F.data == "abt")
async def abt(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    async with Session() as s:
        ts = (await s.scalars(select(Tournament).where(Tournament.status == "open").order_by(Tournament.id.desc()))).all()
        cnt = dict((await s.execute(select(TEntry.tournament_id, func.count()).group_by(TEntry.tournament_id))).all())
    ts = [t for t in ts if cnt.get(t.id, 0) < t.slots]
    await show(c, "🏆 <b>Broadcast a tournament</b>\nPick one with open slots." if ts else "No open tournament with free slots.", kb([[(t.name, f"abt1:{t.id}")] for t in ts] + [[("⬅️ Back", "abc")]]))
@xr.callback_query(F.data.startswith("abt1:"))
async def abt1(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    tid = int(c.data[5:]); n = len(await audience())
    await c.message.answer(f"Send this tournament to {n} people? They can join straight from the message.", reply_markup=kb([[("Yes, send", f"abt2:{tid}"), ("Cancel", "abc")]])); await c.answer()
@xr.callback_query(F.data.startswith("abt2:"))
async def abt2(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    tid = int(c.data[5:])
    async with Session() as s, s.begin():
        t = await s.get(Tournament, tid); left = t.slots - await s.scalar(select(func.count()).select_from(TEntry).where(TEntry.tournament_id == tid)); await audit(s, c.from_user.id, "broadcast.tournament", tid)
    cap = (f"🏆 <b>{esc(t.name)}</b>\n{esc((t.description or '')[:300])}\n\n" + (f"🎁 Prizes: {esc(t.prize)}\n" if t.prize else "") + f"💰 Entry: {'₦' + format(t.fee, ',') if t.fee else 'Free'}\n🗓 {esc(t.starts or 'TBA')}\n👥 {left} slots left")
    mk = M(inline_keyboard=[[B(text="✅ Join now", callback_data=f"tj:{tid}")], [B(text="ℹ️ Details", callback_data=f"tv:{tid}")]])
    send = (lambda u: safe_send(bot, u, "send_photo", photo=t.flyer_id, caption=cap[:1024], reply_markup=mk)) if t.flyer_id else (lambda u: safe_send(bot, u, text=cap, reply_markup=mk))
    ids = await audience(); asyncio.create_task(blast(ids, c.from_user.id, "Tournament broadcast", send))
    await c.message.answer(f"Sending to {len(ids)} people. I will tell you when it finishes."); await c.answer()

# ================= shop categories: Prime 0 to 8 =================
@xr.callback_query(F.data == "cprime")
async def cprime(c: CallbackQuery):
    if not await need(c, "categories.manage"): return
    async with Session() as s, s.begin():
        have = set(await s.scalars(select(Category.name))); add = [f"Prime {i}" for i in range(9) if f"Prime {i}" not in have]
        s.add_all([Category(name=n) for n in add]); await audit(s, c.from_user.id, "category.prime", detail={"added": add})
    await acat(c)

# ================= affiliate program: qualified referrals + milestone rewards =================
_UN = []
async def uname():
    if not _UN: _UN.append((await bot.get_me()).username)
    return _UN[0]
DEFAULT_MILES = "50:500,100:1000,250:3000,500:10000"       # qualified referrals : TOTAL reward so far (cumulative, not added together)
async def acfg(s):
    out = {}
    for k, d in (("aff_miles", DEFAULT_MILES), ("aff_hold", "24"), ("aff_reward", "")):
        r = await s.get(Setting, k); out[k] = r.value if r else d
    return out
def parse_miles(txt):
    try: pairs = sorted((int(a), int(b)) for a, b in (x.split(":") for x in txt.replace(" ", "").split(",") if x))
    except ValueError: return None
    if not pairs or any(a <= 0 or b < 0 for a, b in pairs) or len({a for a, _ in pairs}) != len(pairs): return None
    if any(pairs[i][1] < pairs[i - 1][1] for i in range(1, len(pairs))): return None
    return pairs
def miles_of(cf): return parse_miles(cf["aff_miles"]) or parse_miles(DEFAULT_MILES)
def earned_for(pairs, n): return max([rw for ct, rw in pairs if n >= ct], default=0)     # cumulative: 500 qualified = Rs 10,000 total, not 14,500
async def counts(s, aid, hold):
    cut = now() - timedelta(hours=hold)
    total = await s.scalar(select(func.count()).select_from(Referral).where(Referral.affiliate_id == aid))
    paid = await s.scalar(select(func.count()).select_from(Referral).where(Referral.affiliate_id == aid, Referral.valid_at.is_not(None)))
    counted = await s.scalar(select(func.count()).select_from(Referral).where(Referral.affiliate_id == aid, Referral.valid_at <= cut))
    return total, paid, counted
async def paid_out(s, aid): return await s.scalar(select(func.coalesce(func.sum(AffPayout.amount), 0)).where(AffPayout.affiliate_id == aid))
def bar(n, tgt):
    f = min(10, n * 10 // max(tgt, 1)); return "▰" * f + "▱" * (10 - f)
@xr.callback_query(F.data == "aff")
async def aff(c: CallbackQuery):
    async with Session() as s:
        if not await feature_on(s, "affiliate"): return await c.answer("The affiliate program is not open yet.", show_alert=True)
        a = await s.get(Affiliate, c.from_user.id); cf = await acfg(s); pairs = miles_of(cf); tgt = pairs[-1][0]
        st = await counts(s, c.from_user.id, int(cf["aff_hold"])) if a and a.status == "approved" else None
        got = await paid_out(s, c.from_user.id) if st else 0
    if not a:
        ms = "\n".join(f"• {ct:,} qualified → ₦{rw:,} total" for ct, rw in pairs)
        return await show(c, f"🤝 <b>Affiliate program</b>\nShare your link and earn milestone rewards.\n\nA <b>qualified referral</b> is a brand-new person who joins with your link and whose first payment (shop, paid tournament entry or 1v1 stake) is confirmed by our team. Signing up alone does not count.\n\n🏁 Rewards (total, not added together):\n{ms}"
                          + (f"\n\n🎁 {esc(cf['aff_reward'])}" if cf["aff_reward"] else ""), kb([[("✅ Apply to join", "affy")], [("⬅️ Back", "more")]]))
    if a.status == "pending": return await show(c, "🤝 Your application is being reviewed. You will get a message when it is approved.", kb([[("⬅️ Back", "more")]]))
    if a.status == "suspended": return await show(c, "🤝 Your affiliate access is paused. Contact support.", kb([[("⬅️ Back", "more")]]))
    total, paid, counted = st; earned = earned_for(pairs, counted); link = f"https://t.me/{await uname()}?start=ref_{a.code}"
    nxt = next(((ct, rw) for ct, rw in pairs if counted < ct), None)
    nl = f"⬆️ {nxt[0] - counted} more qualified referrals to unlock ₦{nxt[1]:,}" if nxt else "🏆 You have unlocked every milestone!"
    ms = "  ".join(f"{'✅' if counted >= ct else '⬜'} {ct}" for ct, _ in pairs)
    await show(c, f"🤝 <b>Affiliate dashboard</b>\n\n🔗 Your link:\n<code>{link}</code>\n\n📊 <b>Qualified referrals: {counted:,} / {tgt:,}</b> ({counted * 100 / tgt:.1f}%)\n{bar(counted, tgt)}\n{nl}\n\n"
                  f"💰 Earned: ₦{earned:,}\n💸 Paid to you: ₦{got:,}\n<b>Balance: ₦{earned - got:,}</b>\n\n<b>Referral activity</b>\n👤 Joined, no payment yet: {total - paid}\n⏳ Paid, in review ({cf['aff_hold']}h): {paid - counted}\n✅ Qualified: {counted}\n\n🏁 {ms}"
                  + (f"\n\n🎁 {esc(cf['aff_reward'])}" if cf["aff_reward"] else "") + "\n\n<i>Only new people who join through your link and then pay are counted. Your own accounts never count.</i>",
               kb([[("🔄 Refresh", "aff"), ("🏆 Leaderboard", "afl")], [("⬅️ Back", "more")]]))
@xr.callback_query(F.data == "afl")
async def afl(c: CallbackQuery):
    async with Session() as s:
        if not await feature_on(s, "affiliate"): return await c.answer("Not available.", show_alert=True)
        cf = await acfg(s); cut = now() - timedelta(hours=int(cf["aff_hold"]))
        rows = (await s.execute(select(Referral.affiliate_id, func.count().label("n")).join(Affiliate, Affiliate.tg_id == Referral.affiliate_id).where(Referral.valid_at <= cut, Affiliate.status == "approved")
                                .group_by(Referral.affiliate_id).order_by(func.count().desc()).limit(10))).all()
        names = {u: (await s.get(User, u)).name for u, _ in rows}
    medal = ["🥇", "🥈", "🥉"]
    await show(c, "🏆 <b>Top affiliates</b>\n\n" + ("\n".join(f"{medal[i] if i < 3 else str(i + 1) + '.'} {esc(names[u] or str(u))} · {n} qualified" for i, (u, n) in enumerate(rows)) or "No qualified referrals yet. Be the first!"), kb([[("⬅️ Back", "aff")]]))
@xr.callback_query(F.data == "affy")
async def affy(c: CallbackQuery):
    async with Session() as s, s.begin():
        if await s.get(Affiliate, c.from_user.id): return await c.answer("You already applied.", show_alert=True)
        for _ in range(5):
            code = secrets.token_hex(4).upper()
            if not (await s.scalars(select(Affiliate).where(Affiliate.code == code))).first(): break
        s.add(Affiliate(tg_id=c.from_user.id, code=code)); await audit(s, c.from_user.id, "affiliate.apply", c.from_user.id)
    await safe_send(bot, settings.owner_id, text=f"🤝 New affiliate application: {esc(c.from_user.full_name)} (<code>{c.from_user.id}</code>)", reply_markup=kb([[("✅ Approve", f"afa:{c.from_user.id}:1"), ("❌ Reject", f"afa:{c.from_user.id}:0")]]))
    await c.answer("Application sent."); await aff(c)
@xr.callback_query(F.data == "aaf")
async def aaf(c: CallbackQuery):
    if not await need(c, "affiliate.manage"): return
    async with Session() as s:
        cf = await acfg(s); tgt = miles_of(cf)[-1][0]; cut = now() - timedelta(hours=int(cf["aff_hold"]))
        affs = (await s.execute(select(Affiliate, User.name).join(User, User.tg_id == Affiliate.tg_id, isouter=True).where(Affiliate.status != "pending"))).all()
        cnt = dict((await s.execute(select(Referral.affiliate_id, func.count()).where(Referral.valid_at <= cut).group_by(Referral.affiliate_id))).all())
        pend = await s.scalar(select(func.count()).select_from(Affiliate).where(Affiliate.status == "pending"))
    affs = sorted(affs, key=lambda x: -cnt.get(x[0].tg_id, 0))[:20]
    await show(c, "🤝 <b>Affiliates</b>\nQualified referrals shown against the top milestone.", kb([[(f"⏳ Pending ({pend})", "afp"), ("⚙️ Program settings", "afs")]]
               + [[(f"{'⏸ ' if a.status == 'suspended' else ''}{nm or a.tg_id} · {cnt.get(a.tg_id, 0)}/{tgt}", f"afv:{a.tg_id}")] for a, nm in affs] + [[("⬅️ Back", "adm")]]))
@xr.callback_query(F.data == "afp")
async def afp(c: CallbackQuery):
    if not await need(c, "affiliate.manage"): return
    async with Session() as s: ps = (await s.execute(select(Affiliate, User.name).join(User, User.tg_id == Affiliate.tg_id, isouter=True).where(Affiliate.status == "pending"))).all()
    await show(c, "⏳ <b>Pending applications</b>" if ps else "No pending applications.", kb([[(f"{nm or a.tg_id}", f"afv:{a.tg_id}")] for a, nm in ps] + [[("⬅️ Back", "aaf")]]))
@xr.callback_query(F.data.startswith("afv:"))
async def afv(c: CallbackQuery):
    if not await need(c, "affiliate.manage"): return
    aid = int(c.data[4:])
    async with Session() as s:
        a = await s.get(Affiliate, aid); u = await s.get(User, aid); cf = await acfg(s); pairs = miles_of(cf)
        total, paid, counted = await counts(s, aid, int(cf["aff_hold"])); got = await paid_out(s, aid)
    earned = earned_for(pairs, counted); rate = paid * 100 // total if total else 0; flag = ""
    if total >= 20 and rate > 70: flag = "\n⚠️ Unusually high conversion. Check these referrals."
    if total >= 50 and rate < 2: flag = "\n⚠️ Very low conversion. Possibly fake sign-ups."
    cpq = f"\nCost per qualified referral: ₦{earned // counted:,}" if counted else ""
    rows = ([[("✅ Approve", f"afa:{aid}:1"), ("❌ Reject", f"afa:{aid}:0")]] if a.status == "pending" else
            [[("⏸ Pause", f"afx:{aid}:s") if a.status == "approved" else ("▶️ Reactivate", f"afx:{aid}:a")], [("💸 Record payout", f"afpay:{aid}")]])
    await show(c, f"🤝 <b>{esc((u.name if u else '') or aid)}</b> (<code>{aid}</code>)\nStatus: {a.status}\nJoined: {total} · paid: {paid} · qualified: {counted}\nConversion: {rate}%{flag}\n\n💰 Earned ₦{earned:,} · paid ₦{got:,} · <b>balance ₦{earned - got:,}</b>{cpq}", kb(rows + [[("⬅️ Back", "aaf")]]))
class AP(StatesGroup): val = State()
@xr.callback_query(F.data.startswith("afpay:"))
async def afpay(c: CallbackQuery, state: FSMContext):
    if not await need(c, "affiliate.manage"): return
    await state.update_data(aid=int(c.data[6:])); await state.set_state(AP.val); await c.message.answer("How much (₦) did you pay this affiliate? Pay by bank first, then record it here."); await c.answer()
@xr.message(AP.val, F.text)
async def ap_val(m: Message, state: FSMContext):
    if not m.text.isdigit() or int(m.text) <= 0: return await m.answer("Send a whole number above zero.")
    d = await state.get_data(); amt = int(m.text)
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "affiliate.manage"): return await m.answer("Access denied")
        cf = await acfg(s); total, paid, counted = await counts(s, d["aid"], int(cf["aff_hold"])); bal = earned_for(miles_of(cf), counted) - await paid_out(s, d["aid"])
        if amt > bal: return await m.answer(f"That is more than the balance (₦{bal:,}).")
        u = await s.get(User, d["aid"])
        s.add(AffPayout(affiliate_id=d["aid"], amount=amt, by=m.from_user.id))
        s.add(Expense(label=f"Affiliate payout: {(u.name if u else d['aid'])}"[:120], amount=amt, by=m.from_user.id))     # reduces profit before the partner split
        await audit(s, m.from_user.id, "affiliate.payout", d["aid"], {"amount": amt})
    await state.clear(); await safe_send(bot, d["aid"], text=f"💸 A payout of ₦{amt:,} was recorded for you. Thank you!")
    await m.answer("Recorded, and added to your expenses.", reply_markup=kb([[("🤝 Affiliates", "aaf")]]))
@xr.callback_query(F.data.startswith("afa:"))
async def afa(c: CallbackQuery):
    if not await need(c, "affiliate.manage"): return
    _, aid, ok = c.data.split(":"); aid = int(aid)
    async with Session() as s, s.begin():
        a = await s.get(Affiliate, aid)
        if not a or a.status != "pending": return await c.answer("Already handled.", show_alert=True)
        if ok == "1": a.status, a.approved_by = "approved", c.from_user.id
        else: await s.delete(a)
        await audit(s, c.from_user.id, "affiliate.decide", aid, {"approved": ok == "1"})
    await safe_send(bot, aid, text="🎉 You are approved as a GAMEHUB affiliate. Open ➕ More, then 🤝 Affiliate, to get your link." if ok == "1" else "Your affiliate application was not approved.")
    await c.answer("Done"); await aaf(c)
@xr.callback_query(F.data.startswith("afx:"))
async def afx(c: CallbackQuery):
    if not await need(c, "affiliate.manage"): return
    _, aid, w = c.data.split(":")
    async with Session() as s, s.begin():
        a = await s.get(Affiliate, int(aid)); a.status = "suspended" if w == "s" else "approved"; await audit(s, c.from_user.id, "affiliate.status", aid, {"to": a.status})
    await afv(c)
class AF(StatesGroup): val = State()
AFL = {"aff_miles": "milestones as qualified:total reward, like 50:500, 100:1000, 250:3000, 500:10000 (rewards are totals, not added together)", "aff_hold": "review period in hours (0 to 168)", "aff_reward": "extra reward text shown to affiliates"}
@xr.callback_query(F.data == "afs")
async def afs(c: CallbackQuery):
    if not await need(c, "affiliate.manage"): return
    async with Session() as s: cf = await acfg(s)
    ms = "\n".join(f"• {ct:,} qualified → ₦{rw:,} total" for ct, rw in miles_of(cf))
    await show(c, f"⚙️ <b>Affiliate settings</b>\n{ms}\n\nReview period: {cf['aff_hold']} hours\nExtra text: {esc(cf['aff_reward']) or 'none'}", kb([[("🏁 Milestones", "afk:aff_miles"), ("⏳ Review hours", "afk:aff_hold")], [("🎁 Extra text", "afk:aff_reward")], [("⬅️ Back", "aaf")]]))
@xr.callback_query(F.data.startswith("afk:"))
async def afk(c: CallbackQuery, state: FSMContext):
    if not await need(c, "affiliate.manage"): return
    await state.update_data(key=c.data[4:]); await state.set_state(AF.val); await c.message.answer(f"Send the new {AFL[c.data[4:]]}."); await c.answer()
@xr.message(AF.val, F.text)
async def af_val(m: Message, state: FSMContext):
    d = await state.get_data(); k = d["key"]; v = m.text.strip()
    if k == "aff_miles" and not parse_miles(v): return await m.answer("Use the format 50:500, 100:1000, 250:3000 (counts rising, rewards never falling).")
    if k == "aff_hold" and (not v.isdigit() or int(v) > 168): return await m.answer("Send a whole number from 0 to 168.")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "affiliate.manage"): return await m.answer("Access denied")
        r = await s.get(Setting, k)
        if r: r.value = v[:300]
        else: s.add(Setting(key=k, value=v[:300]))
        await audit(s, m.from_user.id, "affiliate.setting", k)
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("⚙️ Affiliate settings", "afs")]]))

async def affiliate_job():
    """Runs every few minutes: congratulates affiliates at each milestone and nudges them when they are close."""
    async with Session() as s:
        cf = await acfg(s); pairs = miles_of(cf); cut = now() - timedelta(hours=int(cf["aff_hold"]))
        cnt = dict((await s.execute(select(Referral.affiliate_id, func.count()).where(Referral.valid_at <= cut).group_by(Referral.affiliate_id))).all())
        affs = (await s.scalars(select(Affiliate).where(Affiliate.status == "approved"))).all()
    for a in affs:
        n = cnt.get(a.tg_id, 0); reached = max([ct for ct, _ in pairs if n >= ct], default=0)
        if reached > a.last_milestone:
            async with Session() as s, s.begin():
                await s.execute(update(Affiliate).where(Affiliate.tg_id == a.tg_id).values(last_milestone=reached)); bal = earned_for(pairs, n) - await paid_out(s, a.tg_id)
            await safe_send(bot, a.tg_id, text=f"🎉 Congratulations! You reached {reached:,} qualified referrals. Your total reward is now ₦{earned_for(pairs, n):,}.")
            await safe_send(bot, settings.owner_id, text=f"💸 Affiliate milestone: {a.tg_id} reached {reached} qualified referrals. Balance due ₦{bal:,}.", reply_markup=kb([[("Open", f"afv:{a.tg_id}")]]))
            continue
        nxt = next((ct for ct, _ in pairs if n < ct), None)
        if nxt and nxt - n <= 10 and a.nudged < nxt:
            async with Session() as s, s.begin(): await s.execute(update(Affiliate).where(Affiliate.tg_id == a.tg_id).values(nudged=nxt))
            await safe_send(bot, a.tg_id, text=f"🔥 You are just {nxt - n} qualified referrals away from your next reward!")

# ================= selling: video submission -> owner review -> one-to-one chat =================
SELL_DEFAULT = ("💼 <b>Sell a product</b>\nYou can sell gaming gear, accessories and services.\n\n"
                "Chat with our team on WhatsApp. They will look at your product and guide you through listing it.")
SELL_FIXED = "✅ We list gaming gear, accessories and services. Anything game publishers or our terms do not allow will be declined."
async def sell_text():
    async with Session() as s: r = await s.get(Setting, "sell_text"); u = await s.get(Setting, "sell_rules")
    return (esc(r.value) if r else SELL_DEFAULT) + "\n\n" + (esc(u.value) if u else SELL_FIXED)
BAD = re.compile(r"\b(accounts?|logins?|passwords?|passcodes?)\b", re.I)      # whole words only, so ordinary words never trigger it
async def blocked(t): return await rule_on("sell_filter") and bool(BAD.search(t))     # off by default: switch it in Admin > Restrictions
SENDER = {"video": "send_video", "photo": "send_photo", "document": "send_document"}
class SL(StatesGroup): title = State(); price = State(); desc = State(); video = State()
class SR(StatesGroup): why = State()
async def staff_ids(s, perm): return {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == perm)))
@xr.callback_query(F.data == "sell")
async def sell(c: CallbackQuery, state: FSMContext):
    await state.clear()
    async with Session() as s:
        if not await feature_on(s, "sell"): return await c.answer("Selling is not open yet.", show_alert=True)
    from shop import contacts_for, wa_url          # late import: shop imports bot, not this module
    cs = await contacts_for("sell")
    rows = [[B(text=f"💬 {x.label}", url=wa_url(x.number, "Hello GAMEHUB, I want to sell a product."))] for x in cs[:6]] or [[B(text="💬 Support", callback_data="sup")]]
    await show(c, await sell_text() + ("\n\nTap a number to chat with us on WhatsApp." if cs else "\n\n<i>No WhatsApp number is set up yet. Tap Support to reach us.</i>"), M(inline_keyboard=rows + [[B(text="⬅️ Back", callback_data="more")]]))
@xr.callback_query(F.data == "sellgo")
async def sellgo(c: CallbackQuery, state: FSMContext):
    async with Session() as s: n = await s.scalar(select(func.count()).select_from(Submission).where(Submission.user_id == c.from_user.id, Submission.status == "pending"))
    if n >= 3 and await rule_on("sell_limit"): return await c.answer("You already have 3 submissions waiting for review.", show_alert=True)
    await state.set_state(SL.title); await c.message.answer("What is the product? Send its name."); await c.answer()
@xr.message(SL.title, F.text)
async def sl1(m: Message, state: FSMContext):
    if await blocked(m.text): await state.clear(); return await m.answer("Game accounts and login details cannot be sold here.", reply_markup=kb([[("⬅️ Back", "more")]]))
    await state.update_data(title=m.text[:120]); await state.set_state(SL.price); await m.answer("Your asking price in ₦ (or type negotiable).")
@xr.message(SL.price, F.text)
async def sl2(m: Message, state: FSMContext): await state.update_data(price=m.text[:40]); await state.set_state(SL.desc); await m.answer("Describe it briefly: condition and what is included.")
@xr.message(SL.desc, F.text)
async def sl3(m: Message, state: FSMContext):
    if await blocked(m.text): await state.clear(); return await m.answer("Game accounts and login details cannot be sold here.", reply_markup=kb([[("⬅️ Back", "more")]]))
    await state.update_data(desc=m.text[:800]); await state.set_state(SL.video)
    await m.answer("Now send a <b>full video</b> of the product, showing it clearly. If it is large, send it as a file." if await rule_on("sell_video") else "Now send a photo or video of the product.")
@xr.message(SL.video, F.video | F.document | F.photo)
async def sl4(m: Message, state: FSMContext):
    strict = await rule_on("sell_video")
    if m.video: vid, kind = m.video.file_id, "video"
    elif m.photo and not strict: vid, kind = m.photo[-1].file_id, "photo"
    elif m.document and (not strict or (m.document.mime_type or "").startswith("video/")): vid, kind = m.document.file_id, "document"
    else: return await m.answer("Please send a video of the product.")
    d = await state.get_data()
    async with Session() as s, s.begin():
        x = Submission(user_id=m.from_user.id, title=d["title"], price=d["price"], description=d["desc"], video_id=vid, vkind=kind); s.add(x); await s.flush()
        await audit(s, m.from_user.id, "seller.submit", x.id); ids = await staff_ids(s, "sellers.review")
    await state.clear(); await m.answer(f"✅ Submitted (#{x.id}). We will review it and message you here.", reply_markup=kb([[("📋 My submissions", "sellmy"), ("⬅️ Back", "more")]]))
    cap = f"💼 <b>Seller submission #{x.id}</b>\n{esc(x.title)} · {esc(x.price)}\nFrom {esc(m.from_user.full_name)} (<code>{m.from_user.id}</code>)"
    for i in ids: await safe_send(bot, i, SENDER[kind], **{kind: vid}, caption=cap, reply_markup=kb([[("Review", f"slv:{x.id}")]]))
@xr.message(SL.video)
async def sl4_other(m: Message, state: FSMContext):
    await m.answer("Please send a video of the product." if await rule_on("sell_video") else "Please send a photo or video of the product.")
@xr.callback_query(F.data == "sellmy")
async def sellmy(c: CallbackQuery):
    async with Session() as s: xs = (await s.scalars(select(Submission).where(Submission.user_id == c.from_user.id).order_by(Submission.id.desc()).limit(10))).all()
    ic = {"pending": "⏳ in review", "approved": "✅ approved", "rejected": "❌ not approved"}
    await show(c, "📋 <b>My submissions</b>\n" + ("\n".join(f"#{x.id} · {esc(x.title)} · {ic.get(x.status, x.status)}" for x in xs) or "None yet."), kb([[("⬅️ Back", "sell")]]))
@xr.callback_query(F.data == "sl")
async def sl(c: CallbackQuery):
    if not await need(c, "sellers.review"): return
    async with Session() as s: xs = (await s.scalars(select(Submission).where(Submission.status == "pending").order_by(Submission.id))).all()
    await show(c, "💼 <b>Seller submissions</b>" if xs else "No submissions waiting.", kb([[(f"#{x.id} · {x.title} · {x.price}", f"slv:{x.id}")] for x in xs] + [[("⬅️ Back", "ag:store")]]))
@xr.callback_query(F.data.startswith("slv:"))
async def slv(c: CallbackQuery):
    if not await need(c, "sellers.review"): return
    async with Session() as s: x = await s.get(Submission, int(c.data[4:])); u = await s.get(User, x.user_id)
    rows = [[("✅ Approve", f"sla:{x.id}"), ("❌ Reject", f"slr:{x.id}")]] if x.status == "pending" else []
    rows.append([("💬 Talk to seller", f"rp:{x.user_id}")])
    await c.message.answer(f"💼 <b>#{x.id}</b> · {x.status}\n{esc(x.title)} · {esc(x.price)}\nSeller: {esc(u.name or '')} (<code>{x.user_id}</code>)\n\n{esc(x.description)}", reply_markup=kb(rows))
    await safe_send(bot, c.from_user.id, SENDER[x.vkind], **{x.vkind: x.video_id}); await c.answer()
@xr.callback_query(F.data.startswith("sla:"))
async def sla(c: CallbackQuery):
    if not await need(c, "sellers.review"): return
    async with Session() as s, s.begin():
        r = await s.execute(update(Submission).where(Submission.id == int(c.data[4:]), Submission.status == "pending").values(status="approved", reviewed_by=c.from_user.id))
        if r.rowcount != 1: return await c.answer("Already handled.", show_alert=True)
        x = await s.get(Submission, int(c.data[4:])); await audit(s, c.from_user.id, "seller.approve", x.id)
    await safe_send(bot, x.user_id, text=f"✅ Your product “{esc(x.title)}” was approved. We will message you here shortly. You can also message us any time.", reply_markup=kb([[("💬 Message us", "sup")]]))
    await c.message.answer("Approved. The seller was told. Tap Talk to seller to start the chat.", reply_markup=kb([[("💬 Talk to seller", f"rp:{x.user_id}")]])); await c.answer()
@xr.callback_query(F.data.startswith("slr:"))
async def slr(c: CallbackQuery, state: FSMContext):
    if not await need(c, "sellers.review"): return
    await state.update_data(sid=int(c.data[4:])); await state.set_state(SR.why); await c.message.answer("Reason for rejecting? Send - for none."); await c.answer()
@xr.message(SR.why, F.text)
async def sr_why(m: Message, state: FSMContext):
    d = await state.get_data()
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "sellers.review"): return await m.answer("Access denied")
        r = await s.execute(update(Submission).where(Submission.id == d["sid"], Submission.status == "pending").values(status="rejected", note=None if m.text == "-" else m.text[:300], reviewed_by=m.from_user.id))
        if r.rowcount != 1: await state.clear(); return await m.answer("Already handled.")
        x = await s.get(Submission, d["sid"]); await audit(s, m.from_user.id, "seller.reject", x.id)
    await state.clear(); await safe_send(bot, x.user_id, text=f"❌ Your product “{esc(x.title)}” was not approved." + (f"\nReason: {esc(m.text[:300])}" if m.text != "-" else ""))
    await m.answer("Rejected. The seller was told.")

# ================= retention: reminders, win-back, alerts on/off =================
NUDGES = ["👋 We saved you a spot! New tournaments and gear are waiting on GAMEHUB.", "🎮 Ready for your next match? Tournaments and the 1v1 Arena are open.", "🔥 Plenty is happening on GAMEHUB. Come and see what is new."]
@xr.callback_query(F.data == "alerts")
async def alerts(c: CallbackQuery):
    async with Session() as s: u = await s.get(User, c.from_user.id)
    on = u.alerts_ok is not False
    await show(c, f"🔔 <b>Alerts</b>\nStatus: <b>{'ON' if on else 'OFF'}</b>\nWe send occasional news about tournaments and new items, and reminders about unfinished payments. Turn it off any time.", kb([[("🔕 Turn off" if on else "🔔 Turn on", "altg")], [("⬅️ Back", "more")]]))
@xr.callback_query(F.data == "altg")
async def altg(c: CallbackQuery):
    async with Session() as s, s.begin(): u = await s.get(User, c.from_user.id); u.alerts_ok = not (u.alerts_ok is not False)
    await alerts(c)
@xr.callback_query(F.data == "alerts0")
async def alerts0(c: CallbackQuery):
    async with Session() as s, s.begin(): u = await s.get(User, c.from_user.id); u.alerts_ok = False
    await c.answer("Reminders are off. You can turn them back on in More, then Alerts.", show_alert=True)
async def retention_job():
    t = now(); hr = datetime.now(LAGOS).hour
    async with Session() as s, s.begin():       # unfinished payments: one gentle reminder each
        orders = (await s.scalars(select(Order).where(Order.status == "AWAITING_PAYMENT", Order.reminded.is_not(True), Order.created_at < t - timedelta(hours=1), Order.created_at > t - timedelta(hours=23)).limit(200))).all()
        for o in orders: o.reminded = True
        ents = (await s.execute(select(TEntry, Tournament.name).join(Tournament, Tournament.id == TEntry.tournament_id).where(TEntry.status == "pending", TEntry.reminded.is_not(True), TEntry.created_at < t - timedelta(minutes=90), TEntry.created_at > t - timedelta(hours=3)).limit(200))).all()
        for e, _ in ents: e.reminded = True
    for o in orders: await safe_send(bot, o.user_id, text=f"🛒 Your order for <b>{esc(o.product_name)}</b> is still waiting. Tap to finish it.", reply_markup=kb([[("Continue", f"buy:{o.product_id}")]]))
    for e, nm in ents: await safe_send(bot, e.user_id, text=f"🏆 Your slot in <b>{esc(nm)}</b> is held for about another hour. Tap to complete your registration.", reply_markup=kb([[("Continue", f"tv:{e.tournament_id}")]]))
    if not 9 <= hr < 20: return                  # win-back messages only in the daytime
    async with Session() as s:
        us_ = (await s.scalars(select(User).where(User.status == "active", User.alerts_ok.is_not(False), User.last_seen.is_not(None), User.last_seen > t - timedelta(days=30),
              or_(and_(User.last_nudge.is_(None), User.last_seen < t - timedelta(days=1)), and_(User.last_nudge < t - timedelta(days=7), User.last_seen < t - timedelta(days=3)))).limit(100))).all()
        if not us_: return
        cnt = dict((await s.execute(select(TEntry.tournament_id, func.count()).group_by(TEntry.tournament_id))).all())
        ts = [x for x in (await s.scalars(select(Tournament).where(Tournament.status == "open").order_by(Tournament.id.desc()))).all() if cnt.get(x.id, 0) < x.slots]
    msg = (f"🏆 <b>{esc(ts[0].name)}</b> has {ts[0].slots - cnt.get(ts[0].id, 0)} slots left. Come and join!" if ts else None)
    mk = kb([[("🛍 Shop", "mk"), ("🏆 Tournaments", "tour")], [("🔕 Stop reminders", "alerts0")]]); sent, gone = [], []
    for u in us_:
        r = await safe_send(bot, u.tg_id, text=msg or random.choice(NUDGES), reply_markup=mk); (sent if r else gone).append(u.tg_id); await asyncio.sleep(0.05)
    async with Session() as s, s.begin():
        if sent: await s.execute(update(User).where(User.tg_id.in_(sent)).values(last_nudge=t))
        if gone: await s.execute(update(User).where(User.tg_id.in_(gone)).values(alerts_ok=False, last_nudge=t))      # they blocked the bot

# ================= broadcast ANY feature, category, product or page =================
class BF(StatesGroup): text = State(); photo = State()
TARGETS = {"shop": ("🛍 Shop", "mk", "🛍 The GAMEHUB shop is open. Take a look!"), "tour": ("🏆 Tournaments", "tour", "🏆 Tournaments are open. Join and play!"),
           "arena": ("⚔️ 1v1 Arena", "v1", "⚔️ Challenge a friend in the 1v1 Arena."), "aff": ("🤝 Affiliate", "aff", "🤝 Earn rewards with the GAMEHUB affiliate program."),
           "sell": ("💼 Sell", "sell", "💼 Got a product to sell? Send us a video."), "sup": ("💬 Support", "sup", "💬 Need help? Our team is here.")}
@xr.callback_query(F.data == "abf")
async def abf(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    items = [(v[0], f"abf1:{k}") for k, v in TARGETS.items()] + [("🗂 A category", "abfc"), ("📄 A page", "abfp")]
    await show(c, "🔗 <b>Broadcast a feature</b>\nWhat should people open?", kb([items[i:i + 2] for i in range(0, len(items), 2)] + [[("⬅️ Back", "abc")]]))
async def bf_start(c, state, target, label, default, photo=None):
    await state.update_data(target=target, label=label, default=default, photo=photo); await state.set_state(BF.text)
    await c.message.answer(f"Type the message people will see.\nSend - to use: <i>{esc(default)}</i>"); await c.answer()
@xr.callback_query(F.data.startswith("abf1:"))
async def abf1(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    l, cb, dflt = TARGETS[c.data[5:]]; await bf_start(c, state, cb, l, dflt)
@xr.callback_query(F.data == "abfc")
async def abfc(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    cats = await cached("cats", 10, _cats_x)
    await show(c, "🗂 Pick a category to promote.", kb([[(x.name, f"abf2:{x.id}")] for x in cats] + [[("⬅️ Back", "abf")]]))
async def _cats_x():
    async with Session() as s: return (await s.scalars(select(Category).where(Category.active).order_by(Category.id))).all()
@xr.callback_query(F.data.startswith("abf2:"))
async def abf2(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    async with Session() as s: x = await s.get(Category, int(c.data[5:]))
    await bf_start(c, state, f"c:{x.id}", f"🛍 View {x.name}", f"🛍 New in {x.name}. Take a look!")
@xr.callback_query(F.data == "abfp")
async def abfp(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    async with Session() as s: ps = (await s.scalars(select(Page).where(Page.active))).all()
    await show(c, "📄 Pick a page to promote." if ps else "You have no custom pages yet.", kb([[(x.title, f"abf3:{x.id}")] for x in ps] + [[("⬅️ Back", "abf")]]))
@xr.callback_query(F.data.startswith("abf3:"))
async def abf3(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    async with Session() as s: x = await s.get(Page, int(c.data[5:]))
    await bf_start(c, state, f"pg:{x.id}", f"📄 {x.title}"[:40], f"📄 {x.title}")
@xr.callback_query(F.data == "abp")
async def abp(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    cats = await cached("cats", 10, _cats_x)
    await show(c, "🛍 <b>Broadcast a product</b>\nPick its category.", kb([[(x.name, f"abpc:{x.id}")] for x in cats] + [[("⬅️ Back", "abc")]]))
@xr.callback_query(F.data.startswith("abpc:"))
async def abpc(c: CallbackQuery):
    if not await need(c, "announcements.send"): return
    async with Session() as s: ps = (await s.scalars(select(Product).where(Product.category_id == int(c.data[5:]), Product.status == "published", Product.stock.is_(None) | (Product.stock > 0)).order_by(Product.id.desc()).limit(20))).all()
    await show(c, "Pick the product." if ps else "No available products in that category.", kb([[(f"{p.name} · {p.price:,}", f"abpp:{p.id}")] for p in ps] + [[("⬅️ Back", "abp")]]))
@xr.callback_query(F.data.startswith("abpp:"))
async def abpp(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    async with Session() as s: p = await s.get(Product, int(c.data[5:]))
    await bf_start(c, state, f"p:{p.id}", "🛍 View product", f"✨ {p.name} · {'₦' + format(p.price, ',') if p.method == 'bank' else str(p.price) + ' ★'}", p.photo_id)
def bf_sender(d):
    mk = M(inline_keyboard=[[B(text=d["label"][:40], callback_data=d["target"])]]); txt = d["text"]
    if d.get("photo"): return (lambda u: safe_send(bot, u, "send_photo", photo=d["photo"], caption=txt[:1024], reply_markup=mk)), mk
    return (lambda u: safe_send(bot, u, text=txt[:4000], reply_markup=mk)), mk
async def bf_preview(m, state):
    d = await state.get_data(); send, mk = bf_sender(d); await send(m.from_user.id); n = len(await audience()); await state.set_state(None)
    await m.answer(f"That is how it looks. Send it to {n} people?", reply_markup=kb([[("Yes, send to everyone", "bfgo"), ("Cancel", "abc")]]))
@xr.message(BF.text, F.text)
async def bf_text(m: Message, state: FSMContext):
    d = await state.get_data(); await state.update_data(text=d["default"] if m.text.strip() == "-" else m.text[:900])
    if d.get("photo") or d["target"].startswith("p:"): return await bf_preview(m, state)
    await state.set_state(BF.photo); await m.answer("Send an image to go with it, or - to skip.")
@xr.message(BF.photo, F.photo | F.text)
async def bf_photo(m: Message, state: FSMContext):
    if m.photo: await state.update_data(photo=m.photo[-1].file_id)
    elif m.text.strip() != "-": return await m.answer("Send a photo, or -")
    await bf_preview(m, state)
@xr.callback_query(F.data == "bfgo")
async def bfgo(c: CallbackQuery, state: FSMContext):
    if not await need(c, "announcements.send"): return
    d = await state.get_data()
    if not d.get("text"): return await c.answer("That broadcast expired. Start again.", show_alert=True)
    send, _ = bf_sender(d); ids = await audience()
    async with Session() as s, s.begin(): await audit(s, c.from_user.id, "broadcast.feature", d["target"])
    await state.clear(); asyncio.create_task(blast(ids, c.from_user.id, "Broadcast", send))
    await c.message.answer(f"Sending to {len(ids)} people. I will tell you when it finishes."); await c.answer()

# ---- owner edits the text people see after tapping Sell ----
class SE(StatesGroup): text = State()
@xr.callback_query(F.data == "asell")
async def asell(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    await show(c, "💼 <b>Sell page</b>\nThis is what people see after tapping Sell. The rules line at the bottom is yours to reword.\n\n" + await sell_text(),
               kb([[("✏️ Edit text", "aselt"), ("✏️ Edit rules line", "aselu")], [("♻️ Reset both", "aselr")], [("⬅️ Back", "ag:settings")]]))
@xr.callback_query(F.data == "aselt")
async def aselt(c: CallbackQuery, state: FSMContext):
    if not await need(c, "settings.edit"): return
    await state.set_state(SE.text); await c.message.answer("Send the new text for the Sell page (up to 700 characters)."); await c.answer()
@xr.message(SE.text, F.text)
async def se_text(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "settings.edit"): return await m.answer("Access denied")
        r = await s.get(Setting, "sell_text")
        if r: r.value = m.text[:700]
        else: s.add(Setting(key="sell_text", value=m.text[:700]))
        await audit(s, m.from_user.id, "sell.text")
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("👀 Preview", "asell")]]))
@xr.callback_query(F.data == "aselr")
async def aselr(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    async with Session() as s, s.begin(): await s.execute(delete(Setting).where(Setting.key.in_(["sell_text", "sell_rules"]))); await audit(s, c.from_user.id, "sell.reset")
    await c.answer("Reset to default", show_alert=True); await asell(c)

class SU(StatesGroup): text = State()
@xr.callback_query(F.data == "aselu")
async def aselu(c: CallbackQuery, state: FSMContext):
    if not await need(c, "settings.edit"): return
    await state.set_state(SU.text); await c.message.answer("Send the new rules line shown at the bottom of the Sell page (20 to 300 characters). It cannot be left empty.\nListings are still reviewed by you, and posts that mention accounts, logins or passwords are blocked automatically."); await c.answer()
@xr.message(SU.text, F.text)
async def su_text(m: Message, state: FSMContext):
    if not 20 <= len(m.text.strip()) <= 300: return await m.answer("Please send between 20 and 300 characters.")
    async with Session() as s, s.begin():
        if not await can(s, m.from_user.id, "settings.edit"): return await m.answer("Access denied")
        r = await s.get(Setting, "sell_rules")
        if r: r.value = m.text.strip()
        else: s.add(Setting(key="sell_rules", value=m.text.strip()))
        await audit(s, m.from_user.id, "sell.rules")
    await state.clear(); await m.answer("Saved.", reply_markup=kb([[("👀 Preview", "asell")]]))

# ================= restrictions: one screen to switch every rule on or off =================
@xr.callback_query(F.data == "ars")
async def ars(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    st = await rules_state()
    await show(c, "🚦 <b>Restrictions</b>\nTap a rule to switch it. 🟢 = active, ⚪ = off.\nWith the Sell rules off, every submission still comes to you for review.", kb([[(("🟢 " if on else "⚪ ") + RULES[k][0], f"art:{k}")] for k, on in st.items()] + [[("⬅️ Back", "ag:settings")]]))
@xr.callback_query(F.data.startswith("art:"))
async def art(c: CallbackQuery):
    if not await need(c, "settings.edit"): return
    k = c.data[4:]
    if k not in RULES: return await c.answer("Unknown rule", show_alert=True)
    new = "0" if (await rules_state())[k] else "1"
    async with Session() as s, s.begin():
        r = await s.get(Setting, "rs_" + k)
        if r: r.value = new
        else: s.add(Setting(key="rs_" + k, value=new))
        await audit(s, c.from_user.id, "rule.toggle", k, {"on": new == "1"})
    bust_rules(); await ars(c)

# ---- last in this file on purpose: a photo or video sent when no form is open ----
@xr.message(StateFilter(None), F.photo | F.video)
async def stray_media(m: Message):
    await m.answer("📸 I got your file, but no form is open. To sell a product, tap below.", reply_markup=kb([[("💼 Sell a product", "sell")]]))
