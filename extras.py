"""Finance and safety tools: users (suspend/block), sales + profit reports, expenses, backup/restore,
1v1 money settings, tournament results + leaderboard + registrations."""
import io, json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, BufferedInputFile
from sqlalchemy import select, func, text, DateTime
from sqlalchemy.dialects.postgresql import insert as pg_insert
from bot import bot, kb, show, esc, safe_send, need, Throttle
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
        async def one(q): return (await s.execute(q)).one()
        shop = {}
        for cur in ("NGN", "XTR"):
            shop[cur] = await one(select(func.count(), func.coalesce(func.sum(Order.amount), 0), func.coalesce(func.sum(Order.cost), 0)).where(Order.status == "COMPLETED", Order.currency == cur, Order.updated_at >= start))
        tr = await one(select(func.count(), func.coalesce(func.sum(TEntry.amount), 0)).where(TEntry.status == "confirmed", TEntry.amount > 0, TEntry.created_at >= start))
        tcost = await s.scalar(select(func.coalesce(func.sum(Tournament.cost), 0)).where(Tournament.created_at >= start))
        ar_ = await one(select(func.count(), func.coalesce(func.sum(Match.fee), 0)).where(Match.status == "COMPLETED", Match.stake > 0, Match.created_at >= start))
        exp = await s.scalar(select(func.coalesce(func.sum(Expense.amount), 0)).where(Expense.at >= start))
    (sn, sr, sc_), (xn, xr_, xc) = shop["NGN"], shop["XTR"]
    rev = sr + tr[1] + ar_[1]; cost = sc_ + tcost + exp; profit = rev - cost
    label = {1: "Today", 7: "Last 7 days", 30: "Last 30 days"}[d]
    t = (f"💰 <b>{label}</b>\n\n🛍 Shop (₦): {sn} sales · revenue {n_(sr)} · cost {n_(sc_)} · profit {n_(sr - sc_)}\n"
         f"🏆 Tournaments: {tr[0]} entries · revenue {n_(tr[1])} · event cost {n_(tcost)}\n⚔️ 1v1 commission: {ar_[0]} matches · {n_(ar_[1])}\n🧾 Other expenses: {n_(exp)}\n\n"
         f"<b>Revenue {n_(rev)}\nCosts {n_(cost)}\nNet profit {n_(profit)}</b>")
    if xn: t += f"\n\n⭐ Stars shop: {xn} sales · {xr_} ★ revenue · {xc} ★ cost · {xr_ - xc} ★ profit"
    t += "\n\n<i>1v1 stakes are held for players, so only the commission counts as income.</i>"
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
    tr = await one(select(func.count(), func.coalesce(func.sum(TEntry.amount), 0)).where(TEntry.status == "confirmed", TEntry.amount > 0, TEntry.created_at >= start))
    tcost = await s.scalar(select(func.coalesce(func.sum(Tournament.cost), 0)).where(Tournament.created_at >= start))
    fee = await s.scalar(select(func.coalesce(func.sum(Match.fee), 0)).where(Match.status == "COMPLETED", Match.stake > 0, Match.created_at >= start))
    exp = await s.scalar(select(func.coalesce(func.sum(Expense.amount), 0)).where(Expense.at >= start))
    rev = sr + tr[1] + fee; cost = sc_ + tcost + exp
    return {"rev": rev, "cost": cost, "profit": rev - cost}
async def pnums(s):
    pid = await s.get(Setting, "partner_id"); pc = await s.get(Setting, "partner_pct")
    pid = int(pid.value) if pid else None; pct = int(pc.value) if pc else 40
    profit = (await calc(s, EPOCH))["profit"]; pool = max(profit, 0)       # a loss is not shared out as a debt
    earned = pool * pct // 100
    paid = await s.scalar(select(func.coalesce(func.sum(PartnerPayout.amount), 0)))
    return pid, pct, profit, earned, paid, earned - paid, pool - earned
@xr.callback_query(F.data == "myearn")
async def myearn(c: CallbackQuery):
    if not await need(c, "partner.view"): return
    async with Session() as s:
        pid, pct, profit, earned, paid, bal, _ = await pnums(s)
        today = await calc(s, datetime.now(LAGOS).replace(hour=0, minute=0, second=0, microsecond=0)); m30 = await calc(s, datetime.now(LAGOS) - timedelta(days=30))
    sh = lambda p: n_(max(p, 0) * pct // 100)
    await show(c, f"💼 <b>My earnings</b>\nYour share: <b>{pct}%</b> of net profit\n\n💰 <b>Balance: {n_(bal)}</b>\nEarned so far: {n_(earned)}\nPaid to you: {n_(paid)}\n\n"
                  f"Today: profit {n_(today['profit'])} → your share {sh(today['profit'])}\nLast 30 days: profit {n_(m30['profit'])} → your share {sh(m30['profit'])}\nAll time: profit {n_(profit)}"
                  + ("\n\n<i>No profit to share yet.</i>" if profit <= 0 else "") + "\n\n<i>Profit = sales and fees minus costs and expenses recorded by the owner.</i>", kb([[("🔄 Refresh", "myearn")], [("⬅️ Back", "adm")]]))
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
