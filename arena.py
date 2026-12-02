"""Private 1v1 Arena with optional manual-escrow stakes.
Money never moves inside the bot: players pay the owner's bank account, staff confirm, staff pay out and mark it paid.
Stakes stay OFF until the owner switches them on (Admin > Settings > 1v1 money)."""
import secrets
from datetime import timedelta
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select, update, func, or_, and_
from sqlalchemy.exc import IntegrityError
from bot import bot, kb, show, esc, safe_send, need, Throttle, mark_valid, notify_valid, rule_on, notify
from config import settings
from db import Session, Player, Match, MPay, Evidence, Feature, Setting, User, UserPermission, Audit, now
from perms import audit

ar = Router()
ar.message.middleware(Throttle()); ar.callback_query.middleware(Throttle())
ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
LABEL = {"OPEN": "⏳ Waiting for opponent", "CONFIRMING": "🤝 Confirming", "AWAITING_STAKES": "💳 Awaiting stakes", "LIVE": "🔥 Live",
         "DISPUTED": "⚖️ Under review", "VERIFYING": "🔎 Verifying result", "COMPLETED": "✅ Completed", "CANCELLED": "🚫 Cancelled"}
ACTIVE = ("OPEN", "CONFIRMING", "AWAITING_STAKES", "LIVE", "DISPUTED", "VERIFYING")
tag = lambda m: f"M-{m.code}"
n_ = lambda v: f"₦{v:,}"

async def cfg(s):
    out = {}
    for k, d in (("stakes_on", "0"), ("stake_min", "500"), ("stake_max", "20000"), ("commission", "10")):
        row = await s.get(Setting, k); out[k] = int(row.value) if row else int(d)
    return out
async def name(s, uid):
    u = await s.get(User, uid); return esc((u.name if u else None) or str(uid))
async def ids_with(s, perm): return {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == perm)))
def side(m, uid): return "A" if uid == m.a_id else "B" if uid == m.b_id else None
def back_btn(mid): return [("🎯 Open match", f"vm:{mid}")]
def money_of(m):
    pot = 2 * m.stake; fee = pot * m.fee_pct // 100; return pot, fee, pot - fee

# ---------------- menu ----------------
@ar.callback_query(F.data == "v1")
async def v1(c: CallbackQuery, state: FSMContext):
    await state.clear()
    async with Session() as s:
        f = await s.get(Feature, "arena_1v1")
        if not (f and f.enabled): return await c.answer("The 1v1 Arena is not open yet.", show_alert=True)
        pl = await s.get(Player, c.from_user.id); cf = await cfg(s)
    ident = f"🆔 Free Fire ID: <code>{pl.ff_uid}</code>" if pl else "🆔 First, set your Free Fire ID."
    money = f"\n💰 Stake matches: {n_(cf['stake_min'])} to {n_(cf['stake_max'])} per player" if cf["stakes_on"] else "\n<i>Friendly matches only for now.</i>"
    await show(c, "⚔️ <b>1v1 Arena</b>\nChallenge someone you know. Play. Prove it. Climb the board." + money + "\n\n" + ident, kb([
        [("➕ Create match", "v1c"), ("🔑 Join with code", "v1j")], [("🎯 Active match", "v1a"), ("📜 History", "v1h")],
        [("🏅 Leaderboard", "v1l"), ("🆔 Free Fire ID", "v1u")], [("🏦 Payout account", "pb"), ("⬅️ Back", "home")]]))

class UID(StatesGroup): val = State()
class PB(StatesGroup): val = State()
@ar.callback_query(F.data == "v1u")
async def v1u(c: CallbackQuery, state: FSMContext):
    await state.set_state(UID.val); await c.message.answer("Send your Free Fire UID (numbers only)."); await c.answer()
@ar.message(UID.val, F.text)
async def uid_val(m: Message, state: FSMContext):
    t = m.text.strip()
    if not (t.isdigit() and 6 <= len(t) <= 14): return await m.answer("That does not look like a Free Fire UID. Send numbers only.")
    async with Session() as s, s.begin():
        clash = await s.scalar(select(func.count()).select_from(Player).where(Player.ff_uid == t, Player.tg_id != m.from_user.id))
        if clash and await rule_on("arena_uid"):    # one Free Fire account can belong to one Telegram account only
            await audit(s, m.from_user.id, "arena.uid_clash", t); ids = await ids_with(s, "arena.manage")
            await notify(ids, "fraud", f"Free Fire ID <code>{t}</code> was submitted by a second Telegram account (<code>{m.from_user.id}</code>).", None, ("📥 Inbox", "vin"))
            return await m.answer("That Free Fire ID is already registered to another account. Contact support if this is your ID.")
        p = await s.get(Player, m.from_user.id)
        if p and p.ff_uid != t and await rule_on("arena_uid"):
            played = await s.scalar(select(func.count()).select_from(Match).where(or_(Match.a_id == m.from_user.id, Match.b_id == m.from_user.id)))
            if played: return await m.answer("Your Free Fire ID is locked after your first match. Contact support to change it.")
        if p: p.ff_uid = t
        else: s.add(Player(tg_id=m.from_user.id, ff_uid=t))
        await audit(s, m.from_user.id, "arena.uid", m.from_user.id)
    await state.clear(); await m.answer("✅ Saved.", reply_markup=kb([[("➕ Create match", "v1c"), ("🔑 Join", "v1j")], [("⬅️ Arena", "v1")]]))
@ar.callback_query(F.data == "pb")
async def pb(c: CallbackQuery, state: FSMContext):
    if not await need_uid(c): return
    await state.set_state(PB.val); await c.message.answer("Send your payout bank details in one message:\nBank, account number, account name."); await c.answer()
@ar.message(PB.val, F.text)
async def pb_val(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        p = await s.get(Player, m.from_user.id); p.bank = m.text[:300]; await audit(s, m.from_user.id, "arena.bank", m.from_user.id)
    await state.clear(); await m.answer("✅ Payout account saved.", reply_markup=kb([[("⬅️ Arena", "v1")]]))
@ar.callback_query(F.data == "v1ok")
async def v1ok(c: CallbackQuery):
    async with Session() as s, s.begin():
        p = await s.get(Player, c.from_user.id)
        if not p: return await c.answer("Set your Free Fire ID first.", show_alert=True)
        p.adult_ok = True; await audit(s, c.from_user.id, "arena.adult_ok", c.from_user.id)
    await c.message.answer("✅ Noted. Now send the amount (or the match code) again."); await c.answer()
ADULT = "Stake matches are for players aged 18 or older who may legally take part where they live. Tap below to confirm."
async def stake_block(uid):
    """The only extra rule for stake matches: a saved payout account, so the winner can be credited. Returns (text, markup) or None."""
    async with Session() as s:
        u = await s.get(User, uid); p = await s.get(Player, uid)
    if (not p or not p.bank) and await rule_on("arena_bank"):
        return "Save your payout account first, so the winner can be credited. Tap below.", kb([[("🏦 Payout account", "pb")]])
    return None
async def reused(uq, mid, uid):
    """Evidence already used in another match is rejected and staff are alerted."""
    if not uq or not await rule_on("arena_evidence"): return False
    async with Session() as s:
        n = await s.scalar(select(func.count()).select_from(Evidence).where(Evidence.uq == uq, Evidence.match_id != mid))
        if n: ids = await ids_with(s, "arena.manage")
    if n:
        async with Session() as s2, s2.begin(): await audit(s2, uid, "arena.evidence_reuse", mid)
        await notify(ids, "fraud", f"User <code>{uid}</code> re-used an evidence file from another match (now in match #{mid}).", None, ("📥 Inbox", "vin"))
    return bool(n)
async def need_uid(c):
    async with Session() as s: p = await s.get(Player, c.from_user.id)
    if not p: await c.answer("Set your Free Fire ID first.", show_alert=True)
    return p

# ---------------- create / join ----------------
class NM(StatesGroup): rules = State(); stake = State()
class JM(StatesGroup): code = State()
@ar.callback_query(F.data == "v1c")
async def v1c(c: CallbackQuery, state: FSMContext):
    if not await need_uid(c): return
    async with Session() as s:
        n = await s.scalar(select(func.count()).select_from(Match).where(Match.status.in_(ACTIVE), or_(Match.a_id == c.from_user.id, Match.b_id == c.from_user.id)))
    if n >= 3 and await rule_on("arena_cap"): return await c.answer("Finish your current matches first (max 3).", show_alert=True)
    await state.set_state(NM.rules)
    await c.message.answer("Describe the match rules.\nExample: <i>Clash Squad 1v1, Bermuda, best of 3, no gloo wall</i>"); await c.answer()
@ar.message(NM.rules, F.text)
async def nm_rules(m: Message, state: FSMContext):
    await state.update_data(rules=m.text[:300])
    async with Session() as s: cf = await cfg(s)
    if not cf["stakes_on"]: return await make_match(m, state, 0)
    await state.set_state(NM.stake)
    await m.answer(f"Stake per player in ₦ ({n_(cf['stake_min'])} to {n_(cf['stake_max'])}), or 0 for a friendly match.\nCommission: {cf['commission']}% of the pot.")
@ar.message(NM.stake, F.text)
async def nm_stake(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Send a whole number, or 0.")
    v = int(m.text)
    async with Session() as s: cf = await cfg(s); p = await s.get(Player, m.from_user.id)
    if v and not (cf["stake_min"] <= v <= cf["stake_max"]): return await m.answer(f"Stake must be {n_(cf['stake_min'])} to {n_(cf['stake_max'])}, or 0.")
    if v:
        why = await stake_block(m.from_user.id)
        if why: return await m.answer(why[0], reply_markup=why[1])
    if v and not p.adult_ok and await rule_on("arena_adult"): return await m.answer(ADULT, reply_markup=kb([[("✅ I am 18+", "v1ok")]]))
    await make_match(m, state, v)
async def make_match(m: Message, state: FSMContext, stake: int):
    d = await state.get_data()
    async with Session() as s, s.begin():
        p = await s.get(Player, m.from_user.id); cf = await cfg(s)
        for _ in range(5):
            code = "".join(secrets.choice(ALPHA) for _ in range(6))
            if not await s.scalar(select(Match.id).where(Match.code == code)): break
        x = Match(code=code, a_id=m.from_user.id, a_uid=p.ff_uid, rules=d["rules"], status="OPEN", stake=stake, fee_pct=cf["commission"] if stake else 0)
        s.add(x); await s.flush(); await audit(s, m.from_user.id, "arena.create", x.id, {"stake": stake})
    await state.clear()
    await m.answer(f"✅ Match created.\n\nSend this code to your opponent:\n<code>{tag(x)}</code>\n\nThey tap <b>Join with code</b> in the 1v1 Arena.", reply_markup=kb([back_btn(x.id)]))
@ar.callback_query(F.data == "v1j")
async def v1j(c: CallbackQuery, state: FSMContext):
    if not await need_uid(c): return
    await state.set_state(JM.code); await c.message.answer("Send the match code your friend gave you (like M-AB12CD)."); await c.answer()
@ar.message(JM.code, F.text)
async def jm_code(m: Message, state: FSMContext):
    code = m.text.strip().upper().replace("M-", "")
    async with Session() as s, s.begin():
        p = await s.get(Player, m.from_user.id)
        x = (await s.scalars(select(Match).where(Match.code == code))).first()
        if not x: return await m.answer("No match with that code. Check it and try again.")
        if x.a_id == m.from_user.id: return await m.answer("That is your own match. Send the code to your opponent.")
        if x.stake:
            why = await stake_block(m.from_user.id)
            if why: return await m.answer(why[0], reply_markup=why[1])
        if x.stake and not p.adult_ok and await rule_on("arena_adult"): return await m.answer(f"This match has a {n_(x.stake)} stake. " + ADULT, reply_markup=kb([[("✅ I am 18+", "v1ok")]]))
        r = await s.execute(update(Match).where(Match.id == x.id, Match.status == "OPEN", Match.b_id.is_(None)).values(b_id=m.from_user.id, b_uid=p.ff_uid, status="CONFIRMING"))
        if r.rowcount != 1: return await m.answer("That match is no longer open.")
        await audit(s, m.from_user.id, "arena.join", x.id); who = await name(s, m.from_user.id)
    await state.clear()
    await m.answer("You joined. Check the details and confirm.", reply_markup=kb([back_btn(x.id)]))
    await safe_send(bot, x.a_id, text=f"🤝 <b>{who}</b> joined your match {tag(x)}. Open it and confirm to lock the details.", reply_markup=kb([back_btn(x.id)]))

# ---------------- match screen ----------------
async def render(mid, uid):
    async with Session() as s:
        m = await s.get(Match, mid)
        if not m or side(m, uid) is None: return None, None
        na = await name(s, m.a_id); nb = await name(s, m.b_id) if m.b_id else "—"
        win = await name(s, m.winner_id) if m.winner_id else None
        pays = {p.user_id: p.status for p in (await s.scalars(select(MPay).where(MPay.match_id == mid))).all()}
    me = side(m, uid); pot, fee, payout = money_of(m)
    stake = f"\n💰 Stake {n_(m.stake)} each · winner gets {n_(payout)} (commission {m.fee_pct}%)" if m.stake else ""
    pi = lambda u: {"confirmed": " 💳✅", "submitted": " 💳⏳", "pending": " 💳🕓"}.get(pays.get(u), "")
    t = (f"⚔️ <b>{tag(m)}</b> · {LABEL[m.status]}\n📋 {esc(m.rules)}{stake}\n\n"
         f"🅰️ {na} · UID <code>{m.a_uid}</code> {'✅' if m.a_ok else '⏳'}{pi(m.a_id)}\n🅱️ {nb} · UID <code>{m.b_uid or '—'}</code> {'✅' if m.b_ok else '⏳'}{pi(m.b_id)}")
    rows = []
    if m.status == "OPEN": t += f"\n\nShare <code>{tag(m)}</code> with your opponent."; rows.append([("🚫 Cancel match", f"vx:{mid}")])
    elif m.status == "CONFIRMING":
        if not (m.a_ok if me == "A" else m.b_ok): rows.append([("✅ Confirm match", f"vy:{mid}")])
        else: t += "\n\nWaiting for your opponent to confirm."
        rows.append([("🚫 Cancel match", f"vx:{mid}")])
    elif m.status == "AWAITING_STAKES":
        st = pays.get(uid)
        if st == "pending": t += f"\n\nPay your {n_(m.stake)} stake to start."; rows.append([("💳 Pay stake", f"sp:{mid}")])
        elif st == "submitted": t += "\n\nYour payment is being checked."
        else: t += "\n\nYour stake is confirmed. Waiting for your opponent's."
    elif m.status == "LIVE":
        mine = m.a_claim if me == "A" else m.b_claim
        if mine is None: t += "\n\nPlay your match, then report the result."; rows.append([("🏆 I won", f"vw:{mid}:W"), ("🏳 I lost", f"vw:{mid}:L")])
        else: t += "\n\n✅ Your result is in. Waiting for your opponent."
        rows.append([("📎 Add proof", f"ve:{mid}"), ("⚠️ Dispute", f"vd:{mid}")])
    elif m.status == "DISPUTED": t += "\n\nAn administrator is reviewing the evidence."; rows.append([("📎 Add proof", f"ve:{mid}")])
    elif m.status == "VERIFYING": t += "\n\nBoth results agree. An administrator is verifying before payout."
    elif m.status == "COMPLETED":
        t += f"\n\n🏆 Winner: <b>{win}</b>"
        if m.stake: t += f"\n💸 Payout: {m.payout_status.replace('none', 'n/a')}"
    rows.append([("⬅️ Arena", "v1")])
    return t, kb(rows)
@ar.callback_query(F.data.startswith("vm:"))
async def vm(c: CallbackQuery):
    t, mk = await render(int(c.data[3:]), c.from_user.id)
    if not t: return await c.answer("Match not found.", show_alert=True)
    await show(c, t, mk)
@ar.callback_query(F.data == "v1a")
async def v1a(c: CallbackQuery):
    async with Session() as s:
        ms = (await s.scalars(select(Match).where(Match.status.in_(ACTIVE), or_(Match.a_id == c.from_user.id, Match.b_id == c.from_user.id)).order_by(Match.id.desc()))).all()
    await show(c, "🎯 <b>Your active matches</b>" if ms else "You have no active matches.", kb([[(f"{tag(m)} · {LABEL[m.status]}", f"vm:{m.id}")] for m in ms] + [[("⬅️ Arena", "v1")]]))
@ar.callback_query(F.data == "v1h")
async def v1h(c: CallbackQuery):
    uid = c.from_user.id
    async with Session() as s:
        ms = (await s.scalars(select(Match).where(Match.status.in_(("COMPLETED", "CANCELLED")), or_(Match.a_id == uid, Match.b_id == uid)).order_by(Match.id.desc()).limit(10))).all()
    lines = [f"{tag(m)} · " + ("Cancelled" if m.status == "CANCELLED" else "Won 🏆" if m.winner_id == uid else "Lost") for m in ms]
    await show(c, "📜 <b>History</b>\n" + ("\n".join(lines) or "No finished matches yet."), kb([[("⬅️ Arena", "v1")]]))
@ar.callback_query(F.data == "v1l")
async def v1l(c: CallbackQuery):
    async with Session() as s:
        rows = (await s.execute(select(Match.winner_id, func.count().label("w")).where(Match.status == "COMPLETED", Match.winner_id.is_not(None))
                                .group_by(Match.winner_id).order_by(func.count().desc()).limit(10))).all()
        lines = [f"{i+1}. {await name(s, uid)} · {w} verified win{'s' if w != 1 else ''}" for i, (uid, w) in enumerate(rows)]
    await show(c, "🏅 <b>1v1 Leaderboard</b>\n" + ("\n".join(lines) or "No results yet. Be the first."), kb([[("⬅️ Arena", "v1")]]))

# ---------------- confirm / cancel ----------------
async def start_stakes(m):
    async with Session() as s:
        b = await s.get(Setting, "bank")
    for u in (m.a_id, m.b_id):
        await safe_send(bot, u, text=f"💳 <b>{tag(m)}</b> is locked. Pay your stake of <b>{n_(m.stake)}</b> to:\n\n{esc(b.value if b else 'Bank details not set. Contact support.')}\n"
                                    f"Narration: <b>{tag(m)}-{'A' if u == m.a_id else 'B'}</b>\n\nThen tap Pay stake and send the reference and receipt.", reply_markup=kb([[("💳 Pay stake", f"sp:{m.id}")]]))
@ar.callback_query(F.data.startswith("vy:"))
async def vy(c: CallbackQuery):
    mid, uid, nxt = int(c.data[3:]), c.from_user.id, None
    async with Session() as s, s.begin():
        m = await s.get(Match, mid); sd = side(m, uid) if m else None
        if not sd: return await c.answer("Not your match.", show_alert=True)
        await s.execute(update(Match).where(Match.id == mid, Match.status == "CONFIRMING").values(**{"a_ok" if sd == "A" else "b_ok": True}))
        await s.refresh(m)
        if m.a_ok and m.b_ok:
            to = "AWAITING_STAKES" if m.stake else "LIVE"
            r = await s.execute(update(Match).where(Match.id == mid, Match.status == "CONFIRMING").values(status=to))
            if r.rowcount == 1:
                nxt = to
                if m.stake: s.add_all([MPay(match_id=mid, user_id=m.a_id), MPay(match_id=mid, user_id=m.b_id)])
        await audit(s, uid, "arena.confirm", mid)
    if nxt == "LIVE":
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"🔥 <b>{tag(m)} is LIVE.</b>\nDetails are locked. Play, then report the result.", reply_markup=kb([back_btn(mid)]))
    elif nxt: await start_stakes(m)
    t, mk = await render(mid, uid); await show(c, t, mk)
@ar.callback_query(F.data.startswith("vx:"))
async def vx(c: CallbackQuery):
    mid, uid = int(c.data[3:]), c.from_user.id
    async with Session() as s, s.begin():
        m = await s.get(Match, mid)
        if not m or side(m, uid) is None: return await c.answer("Not your match.", show_alert=True)
        r = await s.execute(update(Match).where(Match.id == mid, Match.status.in_(("OPEN", "CONFIRMING"))).values(status="CANCELLED"))
        if r.rowcount != 1: return await c.answer("It is locked. Use Dispute or Support if there is a problem.", show_alert=True)
        await audit(s, uid, "arena.cancel", mid)
    other = m.b_id if uid == m.a_id else m.a_id
    if other: await safe_send(bot, other, text=f"🚫 Match {tag(m)} was cancelled.")
    await show(c, "Match cancelled.", kb([[("⬅️ Arena", "v1")]]))

# ---------------- stake payments (manual) ----------------
class SP(StatesGroup): ref = State(); receipt = State()
@ar.callback_query(F.data.startswith("sp:"))
async def sp(c: CallbackQuery, state: FSMContext):
    await state.update_data(mid=int(c.data[3:])); await state.set_state(SP.ref); await c.message.answer("Send your bank transaction reference as text."); await c.answer()
@ar.message(SP.ref, F.text)
async def sp_ref(m: Message, state: FSMContext):
    ref = m.text.strip().upper()
    if len(ref) < 6: return await m.answer("That looks too short. Send the full reference.")
    await state.update_data(ref=ref); await state.set_state(SP.receipt); await m.answer("Now send a photo or file of your receipt.")
@ar.message(SP.receipt, F.photo | F.document)
async def sp_receipt(m: Message, state: FSMContext):
    d = await state.get_data(); fid = m.photo[-1].file_id if m.photo else m.document.file_id
    try:
        async with Session() as s, s.begin():
            p = await s.get(MPay, (d["mid"], m.from_user.id))
            if not p or p.status != "pending": return await m.answer("Nothing to pay for this match.")
            p.status, p.ref, p.receipt_id = "submitted", d["ref"], fid
            await audit(s, m.from_user.id, "arena.stake_submit", d["mid"]); ids = await ids_with(s, "payments.review")
    except IntegrityError: return await m.answer("This reference was already used. Check it and try again.")
    await state.clear(); await m.answer("Submitted. A person will verify it against the bank record.")
    async with Session() as s: x = await s.get(Match, d["mid"])
    await notify(ids, "stake", f"{tag(x)} · {n_(x.stake)} · player <code>{m.from_user.id}</code>", ("Open", f"sq:{d['mid']}:{m.from_user.id}"), ("📥 Stake payments", "vsl"))
@ar.callback_query(F.data.startswith("sq:"))
async def sq(c: CallbackQuery):
    if not await need(c, "payments.review"): return
    _, mid, uid = c.data.split(":")
    async with Session() as s:
        p = await s.get(MPay, (int(mid), int(uid))); x = await s.get(Match, int(mid)); nm = await name(s, int(uid))
    rows = [[("✅ Confirm", f"sc:{mid}:{uid}"), ("❌ Reject", f"sx:{mid}:{uid}")]] if p and p.status == "submitted" else []
    await c.message.answer(f"⚔️ <b>{tag(x)}</b> stake\n{nm} (<code>{uid}</code>)\nAmount: {n_(x.stake)}\nReference: <code>{esc(p.ref or '-')}</code>\nStatus: {p.status}\n\nA receipt is not proof. Check your bank app.", reply_markup=kb(rows))
    if p.receipt_id:
        try: await c.message.answer_photo(p.receipt_id)
        except TelegramBadRequest: await c.message.answer_document(p.receipt_id)
    await c.answer()
@ar.callback_query(F.data.startswith("sc:"))
async def sc(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, mid, uid = c.data.split(":")
    async with Session() as s: x = await s.get(Match, int(mid))
    await c.message.answer(f"Did {n_(x.stake)} for {tag(x)} actually arrive in your bank account?", reply_markup=kb([[("Yes, it arrived", f"sc2:{mid}:{uid}"), ("Cancel", "adm")]])); await c.answer()
@ar.callback_query(F.data.startswith("sc2:"))
async def sc2(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, mid, uid = c.data.split(":"); mid, uid, live = int(mid), int(uid), False
    async with Session() as s, s.begin():
        r = await s.execute(update(MPay).where(MPay.match_id == mid, MPay.user_id == uid, MPay.status == "submitted").values(status="confirmed", reviewed_by=c.from_user.id))
        if r.rowcount != 1: return await c.answer("Already handled", show_alert=True)
        n = await s.scalar(select(func.count()).select_from(MPay).where(MPay.match_id == mid, MPay.status == "confirmed"))
        if n == 2:
            r2 = await s.execute(update(Match).where(Match.id == mid, Match.status == "AWAITING_STAKES").values(status="LIVE")); live = r2.rowcount == 1
        m = await s.get(Match, mid); await audit(s, c.from_user.id, "arena.stake_confirm", mid, {"user": uid})
        aff = await mark_valid(s, uid, "1v1")
    await safe_send(bot, uid, text=f"✅ Your stake for {tag(m)} is confirmed.", reply_markup=kb([back_btn(mid)]))
    if aff: await notify_valid(aff)
    if live:
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"🔥 <b>{tag(m)} is LIVE.</b> Both stakes are in. Play, then report the result.", reply_markup=kb([back_btn(mid)]))
    await c.message.answer("Confirmed."); await c.answer()
@ar.callback_query(F.data.startswith("sx:"))
async def sx(c: CallbackQuery):
    if not await need(c, "payments.confirm"): return
    _, mid, uid = c.data.split(":"); mid, uid = int(mid), int(uid)
    async with Session() as s, s.begin():
        r = await s.execute(update(MPay).where(MPay.match_id == mid, MPay.user_id == uid, MPay.status == "submitted").values(status="pending", ref=None, receipt_id=None))
        if r.rowcount != 1: return await c.answer("Already handled", show_alert=True)
        await audit(s, c.from_user.id, "arena.stake_reject", mid, {"user": uid})
    await safe_send(bot, uid, text="❌ We could not verify your stake payment. You can submit it again or contact support.", reply_markup=kb([[("💳 Pay stake", f"sp:{mid}")]]))
    await c.answer("Rejected")

# ---------------- results + proof ----------------
class EV(StatesGroup): proof = State(); extra = State()
@ar.callback_query(F.data.startswith("vw:"))
async def vw(c: CallbackQuery, state: FSMContext):
    _, mid, res = c.data.split(":"); mid = int(mid)
    async with Session() as s: m = await s.get(Match, mid)
    sd = side(m, c.from_user.id) if m else None
    if not sd or m.status != "LIVE": return await c.answer("You cannot report this match now.", show_alert=True)
    claim = sd if res == "W" else ("B" if sd == "A" else "A")
    if res == "W":
        await state.update_data(mid=mid, claim=claim); await state.set_state(EV.proof)
        await c.message.answer("Send a screenshot or screen recording that shows you won."); return await c.answer()
    await apply_claim(c.from_user.id, mid, claim); await c.answer()
    t, mk = await render(mid, c.from_user.id); await show(c, t, mk)
def media(m: Message):
    if m.photo: return m.photo[-1].file_id, "photo", m.photo[-1].file_unique_id
    if m.video: return m.video.file_id, "video", m.video.file_unique_id
    if m.document: return m.document.file_id, "document", m.document.file_unique_id
    return None, None, None
@ar.message(EV.proof, F.photo | F.video | F.document)
async def ev_proof(m: Message, state: FSMContext):
    d = await state.get_data(); fid, kind, uq = media(m)
    if await reused(uq, d["mid"], m.from_user.id): return await m.answer("This file was already used in another match. Send a fresh screenshot or recording.")
    async with Session() as s, s.begin(): s.add(Evidence(match_id=d["mid"], user_id=m.from_user.id, file_id=fid, kind=kind, uq=uq))
    await state.clear(); await apply_claim(m.from_user.id, d["mid"], d["claim"])
    t, mk = await render(d["mid"], m.from_user.id); await m.answer(t, reply_markup=mk)
@ar.callback_query(F.data.startswith("ve:"))
async def ve(c: CallbackQuery, state: FSMContext):
    await state.update_data(mid=int(c.data[3:])); await state.set_state(EV.extra); await c.message.answer("Send a screenshot or screen recording."); await c.answer()
@ar.message(EV.extra, F.photo | F.video | F.document)
async def ev_extra(m: Message, state: FSMContext):
    d = await state.get_data(); fid, kind, uq = media(m)
    if await reused(uq, d["mid"], m.from_user.id): return await m.answer("This file was already used in another match. Send a fresh screenshot or recording.")
    async with Session() as s, s.begin():
        x = await s.get(Match, d["mid"])
        if not x or side(x, m.from_user.id) is None: return
        s.add(Evidence(match_id=d["mid"], user_id=m.from_user.id, file_id=fid, kind=kind, uq=uq))
    await state.clear(); await m.answer("📎 Proof saved.", reply_markup=kb([back_btn(d["mid"])]))

async def finish(s, m, win_id):
    """Mark a match decided. Stake matches go to payout-due; friendly ones simply complete."""
    pot, fee, payout = money_of(m)
    vals = dict(status="COMPLETED", winner_id=win_id)
    if m.stake: vals.update(fee=fee, payout=payout, payout_status="due")
    return vals
async def apply_claim(uid, mid, claim):
    outcome, ids = "waiting", set()
    async with Session() as s, s.begin():
        m = await s.get(Match, mid); sd = side(m, uid)
        col = Match.a_claim if sd == "A" else Match.b_claim
        r = await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE", col.is_(None)).values({("a_claim" if sd == "A" else "b_claim"): claim}))
        if r.rowcount != 1: return
        await s.refresh(m); await audit(s, uid, "arena.report", mid, {"claim": claim})
        if m.a_claim and m.b_claim:
            if m.a_claim == m.b_claim:
                win = m.a_id if claim == "A" else m.b_id; wn = await name(s, win)
                if m.stake:     # agreed, but money moves only after a person verifies
                    pot, fee, payout = money_of(m)
                    await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE").values(status="VERIFYING", winner_id=win, fee=fee, payout=payout)); outcome = "verifying"
                    ids = await ids_with(s, "arena.manage")
                else:
                    await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE").values(status="COMPLETED", winner_id=win)); outcome = "done"
            else:
                await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE").values(status="DISPUTED")); outcome = "disputed"; ids = await ids_with(s, "arena.manage")
    if outcome == "done":
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"🏆 <b>{tag(m)}</b> confirmed. Winner: <b>{wn}</b>", reply_markup=kb([back_btn(mid)]))
    elif outcome == "verifying":
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"🔎 {tag(m)}: both results agree. An administrator will verify before payout.")
        await notify(ids, "verify", f"{tag(m)} · {n_(m.stake)} stake · both results agree", ("Review", f"vv:{mid}"), ("📥 To verify", "vvl"))
    elif outcome == "disputed":
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"⚖️ {tag(m)}: your results do not match. An administrator will review the evidence.")
        await notify(ids, "dispute", f"{tag(m)} · results do not match", ("Review", f"vz:{mid}"), ("📥 Disputes", "vq"))
    else:
        o = m.b_id if uid == m.a_id else m.a_id
        await safe_send(bot, o, text=f"📣 Your opponent reported the result of {tag(m)}. Please report yours.", reply_markup=kb([back_btn(mid)]))
@ar.callback_query(F.data.startswith("vd:"))
async def vd(c: CallbackQuery):
    mid = int(c.data[3:])
    async with Session() as s, s.begin():
        m = await s.get(Match, mid)
        if not m or side(m, c.from_user.id) is None: return await c.answer("Not your match.", show_alert=True)
        r = await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE").values(status="DISPUTED"))
        if r.rowcount != 1: return await c.answer("This match cannot be disputed now.", show_alert=True)
        await audit(s, c.from_user.id, "arena.dispute", mid); ids = await ids_with(s, "arena.manage")
    await notify(ids, "dispute", f"{tag(m)} · raised by a player", ("Review", f"vz:{mid}"), ("📥 Disputes", "vq"))
    await c.answer("Sent to the administrators."); t, mk = await render(mid, c.from_user.id); await show(c, t, mk)

# ---------------- admin: verification, evidence, disputes, history, payouts ----------------
async def send_evidence(chat, mid):
    async with Session() as s:
        m = await s.get(Match, mid); ev = (await s.scalars(select(Evidence).where(Evidence.match_id == mid).order_by(Evidence.id).limit(10))).all()
    for e in ev:
        who = "🅰️" if e.user_id == m.a_id else "🅱️"
        try: await {"photo": bot.send_photo, "video": bot.send_video}.get(e.kind, bot.send_document)(chat, e.file_id, caption=f"Evidence from {who}")
        except TelegramBadRequest: pass
    return len(ev)
async def summary(mid):
    async with Session() as s:
        m = await s.get(Match, mid); na, nb = await name(s, m.a_id), await name(s, m.b_id); win = await name(s, m.winner_id) if m.winner_id else "—"
    cl = lambda x: "—" if x is None else f"{'🅰️' if x == 'A' else '🅱️'} wins"
    pot, fee, payout = money_of(m)
    money = f"\n💰 Stake {n_(m.stake)} each · pot {n_(pot)} · commission {n_(fee)} · payout {n_(payout)}" if m.stake else ""
    return m, (f"⚔️ <b>{tag(m)}</b> · {LABEL[m.status]}\n📋 {esc(m.rules)}{money}\n\n🅰️ {na} · <code>{m.a_uid}</code> says: {cl(m.a_claim)}\n🅱️ {nb} · <code>{m.b_uid}</code> says: {cl(m.b_claim)}\nWinner: {win}")
async def listing(c, perm, title, q, cb, empty):
    if not await need(c, perm): return
    async with Session() as s: ms = (await s.scalars(q)).all()
    await show(c, title if ms else empty, kb([[(f"{tag(m)} · {n_(m.stake) if m.stake else 'friendly'}", f"{cb}:{m.id}")] for m in ms] + [[("⬅️ Back", "ag:arena")]]))
@ar.callback_query(F.data == "vvl")
async def vvl(c: CallbackQuery): await listing(c, "arena.manage", "🔎 <b>Match verification</b>", select(Match).where(Match.status == "VERIFYING").order_by(Match.id), "vv", "Nothing to verify. 🎉")
@ar.callback_query(F.data == "vq")
async def vq(c: CallbackQuery): await listing(c, "arena.manage", "⚖️ <b>Disputes</b>", select(Match).where(Match.status == "DISPUTED").order_by(Match.id), "vz", "No disputes. 🎉")
@ar.callback_query(F.data == "vhl")
async def vhl(c: CallbackQuery): await listing(c, "arena.manage", "📜 <b>Match history</b>", select(Match).order_by(Match.id.desc()).limit(20), "vhm", "No matches yet.")
@ar.callback_query(F.data == "veq")
async def veq(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    async with Session() as s:
        ids = (await s.scalars(select(Evidence.match_id).group_by(Evidence.match_id).order_by(func.max(Evidence.id).desc()).limit(15))).all()
        ms = [await s.get(Match, i) for i in ids]
    await show(c, "📎 <b>Evidence review</b>" if ms else "No evidence uploaded yet.", kb([[(tag(m), f"vev:{m.id}")] for m in ms] + [[("⬅️ Back", "ag:arena")]]))
@ar.callback_query(F.data.startswith("vev:"))
async def vev(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    mid = int(c.data[4:]); _, t = await summary(mid); await c.message.answer(t); n = await send_evidence(c.from_user.id, mid)
    await c.message.answer(f"{n} evidence file(s)." if n else "No evidence files."); await c.answer()
@ar.callback_query(F.data.startswith("vhm:"))
async def vhm(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    _, t = await summary(int(c.data[4:])); await c.message.answer(t); await c.answer()
@ar.callback_query(F.data.startswith("vv:"))
async def vv(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    mid = int(c.data[3:]); m_, t = await summary(mid)
    async with Session() as s:
        pair = await s.scalar(select(func.count()).select_from(Match).where(Match.status == "COMPLETED", Match.created_at > now() - timedelta(days=7),
            or_(and_(Match.a_id == m_.a_id, Match.b_id == m_.b_id), and_(Match.a_id == m_.b_id, Match.b_id == m_.a_id))))
    if pair >= 2: t += f"\n\n⚠️ These two players already have {pair} verified matches together this week. Check for collusion."
    await c.message.answer(t + "\n\nVerify only if the evidence supports the agreed result.", reply_markup=kb([[("✅ Verify winner", f"vk:{mid}")], [("⚖️ Send to dispute", f"vs:{mid}")]]))
    await send_evidence(c.from_user.id, mid); await c.answer()
@ar.callback_query(F.data.startswith("vk:"))
async def vk(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    mid = int(c.data[3:])
    async with Session() as s, s.begin():
        r = await s.execute(update(Match).where(Match.id == mid, Match.status == "VERIFYING").values(status="COMPLETED", payout_status="due"))
        if r.rowcount != 1: return await c.answer("Already handled", show_alert=True)
        m = await s.get(Match, mid); await s.refresh(m); await audit(s, c.from_user.id, "arena.verify", mid)
        w = await s.get(Player, m.winner_id); ids = await ids_with(s, "arena.manage")
    lose = m.b_id if m.winner_id == m.a_id else m.a_id
    await safe_send(bot, lose, text=f"✅ {tag(m)} verified. Better luck next time.")
    await safe_send(bot, m.winner_id, text=f"🏆 {tag(m)} verified. You won! Your payout is {n_(m.payout)}." + ("" if w.bank else "\nSend your payout account so we can pay you."),
                    reply_markup=kb([[("🏦 Payout account", "pb")]]) if not w.bank else None)
    await notify(ids, "payout", f"{tag(m)} · pay the winner {n_(m.payout)}", ("Open", f"po:{mid}"), ("📥 Payouts", "pol"))
    await c.answer("Verified. Payout is now due."); await vvl(c)
@ar.callback_query(F.data.startswith("vs:"))
async def vs(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    async with Session() as s, s.begin():
        await s.execute(update(Match).where(Match.id == int(c.data[3:]), Match.status == "VERIFYING").values(status="DISPUTED")); await audit(s, c.from_user.id, "arena.to_dispute", c.data[3:])
    await c.answer("Moved to disputes."); await vvl(c)
@ar.callback_query(F.data.startswith("vz:"))
async def vz(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    mid = int(c.data[3:]); _, t = await summary(mid)
    await c.message.answer(t, reply_markup=kb([[("🅰️ A wins", f"vr:{mid}:A"), ("🅱️ B wins", f"vr:{mid}:B")], [("❎ Void match", f"vr:{mid}:V")]]))
    await send_evidence(c.from_user.id, mid); await c.answer()
async def mark_refunds(s, mid):
    await s.execute(update(MPay).where(MPay.match_id == mid, MPay.status == "confirmed").values(status="refund_due"))
@ar.callback_query(F.data.startswith("vr:"))
async def vr(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    _, mid, res = c.data.split(":"); mid = int(mid)
    async with Session() as s, s.begin():
        m = await s.get(Match, mid)
        if res == "V": vals = dict(status="CANCELLED", winner_id=None)
        else:
            win = m.a_id if res == "A" else m.b_id; pot, fee, payout = money_of(m)
            vals = dict(status="COMPLETED", winner_id=win); vals.update(fee=fee, payout=payout, payout_status="due") if m.stake else None
        r = await s.execute(update(Match).where(Match.id == mid, Match.status == "DISPUTED").values(**vals))
        if r.rowcount != 1: return await c.answer("Already resolved.", show_alert=True)
        if res == "V": await mark_refunds(s, mid)
        await audit(s, c.from_user.id, "arena.resolve", mid, {"result": res}); ids = await ids_with(s, "arena.manage")
        wn = await name(s, vals["winner_id"]) if vals.get("winner_id") else None
    msg = f"⚖️ {tag(m)} decided by an administrator. Winner: <b>{wn}</b>" if wn else f"⚖️ {tag(m)} was voided by an administrator." + (" Your stake will be refunded." if m.stake else "")
    for u in (m.a_id, m.b_id): await safe_send(bot, u, text=msg)
    if m.stake:
        await notify(ids, "payout" if wn else "refund", f"{tag(m)} · {n_(m.stake)} stake", ("Open", "pol"), ("📥 Payouts and refunds", "pol"))
    await c.answer("Done"); await vq(c)

# ---------------- payouts and refunds (staff pay by bank, then mark done) ----------------
class PO(StatesGroup): ref = State(); receipt = State()
@ar.callback_query(F.data == "pol")
async def pol(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    async with Session() as s:
        ms = (await s.scalars(select(Match).where(Match.payout_status == "due").order_by(Match.id))).all()
        rf = (await s.execute(select(MPay, Match.code, Match.stake).join(Match, Match.id == MPay.match_id).where(MPay.status == "refund_due"))).all()
    rows = [[(f"💸 {tag(m)} · {n_(m.payout)}", f"po:{m.id}")] for m in ms] + [[(f"↩️ M-{cd} · {n_(sk)}", f"rf:{p.match_id}:{p.user_id}")] for p, cd, sk in rf]
    await show(c, "💸 <b>Payouts and refunds due</b>" if rows else "Nothing due. 🎉", kb(rows + [[("⬅️ Back", "ag:arena")]]))
@ar.callback_query(F.data.startswith("po:"))
async def po(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    mid = int(c.data[3:])
    async with Session() as s: m = await s.get(Match, mid); w = await s.get(Player, m.winner_id); nm = await name(s, m.winner_id)
    await c.message.answer(f"💸 <b>{tag(m)}</b>\nWinner: {nm} (<code>{m.winner_id}</code>)\nPay: <b>{n_(m.payout)}</b>\nPayout account: {esc(w.bank) if w and w.bank else 'not provided yet'}\n\nPay by bank transfer first, then mark it paid.",
                           reply_markup=kb([[("✅ Mark paid", f"po2:{mid}")]])); await c.answer()
@ar.callback_query(F.data.startswith("po2:"))
async def po2(c: CallbackQuery, state: FSMContext):
    if not await need(c, "arena.manage"): return
    await state.update_data(kind="po", mid=int(c.data[4:]), uid=0); await state.set_state(PO.ref); await c.message.answer("Send the bank transfer reference for this payout."); await c.answer()
@ar.callback_query(F.data.startswith("rf:"))
async def rf(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    _, mid, uid = c.data.split(":")
    async with Session() as s: m = await s.get(Match, int(mid)); p = await s.get(Player, int(uid)); nm = await name(s, int(uid))
    await c.message.answer(f"↩️ <b>Refund {tag(m)}</b>\nPlayer: {nm} (<code>{uid}</code>)\nRefund: <b>{n_(m.stake)}</b>\nAccount: {esc(p.bank) if p and p.bank else 'not provided yet'}",
                           reply_markup=kb([[("✅ Mark refunded", f"rf2:{mid}:{uid}")]])); await c.answer()
@ar.callback_query(F.data.startswith("rf2:"))
async def rf2(c: CallbackQuery, state: FSMContext):
    if not await need(c, "arena.manage"): return
    _, mid, uid = c.data.split(":"); await state.update_data(kind="rf", mid=int(mid), uid=int(uid)); await state.set_state(PO.ref)
    await c.message.answer("Send the bank transfer reference for this refund."); await c.answer()
@ar.message(PO.ref, F.text)
async def po_ref(m: Message, state: FSMContext):
    await state.update_data(ref=m.text[:80]); await state.set_state(PO.receipt)
    await m.answer("Now send the transfer receipt (photo or file) so the player can see it, or - to skip.")
@ar.message(PO.receipt, F.photo | F.document | F.text)
async def po_receipt(m: Message, state: FSMContext):
    d = await state.get_data(); fid = kind = None
    if m.photo: fid, kind = m.photo[-1].file_id, "photo"
    elif m.document: fid, kind = m.document.file_id, "document"
    elif not (m.text and m.text.strip() == "-"): return await m.answer("Send a photo or file of the receipt, or -")
    ref = d["ref"]
    async with Session() as s, s.begin():
        if not await can_arena(s, m.from_user.id): return await m.answer("Access denied")
        x = await s.get(Match, d["mid"])
        if d["kind"] == "po":
            r = await s.execute(update(Match).where(Match.id == d["mid"], Match.payout_status == "due").values(payout_status="paid", payout_ref=ref, payout_receipt=fid)); who = x.winner_id
            txt = f"💸 Your payout of {n_(x.payout)} for {tag(x)} has been sent. Ref: {esc(ref)}"
        else:
            r = await s.execute(update(MPay).where(MPay.match_id == d["mid"], MPay.user_id == d["uid"], MPay.status == "refund_due").values(status="refunded", refund_receipt=fid)); who = d["uid"]
            txt = f"↩️ Your stake of {n_(x.stake)} for {tag(x)} has been refunded. Ref: {esc(ref)}"
        if r.rowcount != 1: await state.clear(); return await m.answer("Already marked.")
        await audit(s, m.from_user.id, f"arena.{d['kind']}_done", d["mid"], {"ref": ref, "receipt": bool(fid)})
    await state.clear(); await safe_send(bot, who, text=txt)
    if fid: await safe_send(bot, who, {"photo": "send_photo", "document": "send_document"}[kind], **{kind: fid}, caption="🧾 Transfer receipt")
    await m.answer("Recorded. The player received the receipt." if fid else "Recorded.", reply_markup=kb([[("💸 Payouts", "pol")]]))
async def can_arena(s, uid):
    from perms import can
    return await can(s, uid, "arena.manage")


# ---------------- admin inbox: every 1v1 task in one place, grouped by category ----------------
@ar.callback_query(F.data == "vin")
async def vin(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    async with Session() as s:
        cnt = lambda q: s.scalar(q)
        st = await cnt(select(func.count()).select_from(MPay).where(MPay.status == "submitted"))
        ver = await cnt(select(func.count()).select_from(Match).where(Match.status == "VERIFYING"))
        dis = await cnt(select(func.count()).select_from(Match).where(Match.status == "DISPUTED"))
        pay = await cnt(select(func.count()).select_from(Match).where(Match.payout_status == "due"))
        ref = await cnt(select(func.count()).select_from(MPay).where(MPay.status == "refund_due"))
        fr = await cnt(select(func.count()).select_from(Audit).where(Audit.action.in_(["arena.uid_clash", "arena.evidence_reuse"]), Audit.at > now() - timedelta(days=7)))
    b = lambda n: f" ({n})" if n else ""
    await show(c, "📥 <b>1v1 inbox</b>\nEvery task, grouped. Open one group at a time.", kb([[(f"💳 Stake payments{b(st)}", "vsl"), (f"🔎 To verify{b(ver)}", "vvl")], [(f"⚖️ Disputes{b(dis)}", "vq"), (f"💸 Payouts{b(pay)}", "pol")],
               [(f"↩️ Refunds{b(ref)}", "pol"), (f"⚠️ Fraud alerts{b(fr)}", "vfl")], [("📎 Evidence", "veq"), ("📜 Match history", "vhl")], [("⬅️ Back", "adm")]]))
@ar.callback_query(F.data == "vsl")
async def vsl(c: CallbackQuery):
    if not await need(c, "payments.review"): return
    async with Session() as s: rows = (await s.execute(select(MPay, Match.code, Match.stake).join(Match, Match.id == MPay.match_id).where(MPay.status == "submitted").order_by(MPay.match_id).limit(30))).all()
    await show(c, "💳 <b>Stake payments to check</b>" if rows else "No stake payments waiting. 🎉", kb([[(f"M-{cd} · {n_(sk)} · player {p.user_id}", f"sq:{p.match_id}:{p.user_id}")] for p, cd, sk in rows] + [[("⬅️ Back", "vin")]]))
@ar.callback_query(F.data == "vfl")
async def vfl(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    async with Session() as s: rows = (await s.scalars(select(Audit).where(Audit.action.in_(["arena.uid_clash", "arena.evidence_reuse"])).order_by(Audit.id.desc()).limit(15))).all()
    lab = {"arena.uid_clash": "Free Fire ID used by a second account", "arena.evidence_reuse": "Evidence file reused"}
    await show(c, "⚠️ <b>Fraud alerts</b>\n" + ("\n".join(f"{a.at:%d %b %H:%M} · {lab[a.action]} · user <code>{a.actor}</code> · {esc(a.target or '')}" for a in rows) or "None. 🎉"), kb([[("⬅️ Back", "vin")]]))

# ---------------- housekeeping (called by the background loop) ----------------
async def sweep():
    async with Session() as s, s.begin():
        old = (await s.scalars(select(Match).where(Match.status.in_(("OPEN", "CONFIRMING")), Match.created_at < now() - timedelta(hours=48)))).all()
        for m in old: await s.execute(update(Match).where(Match.id == m.id, Match.status.in_(("OPEN", "CONFIRMING"))).values(status="CANCELLED"))
        stale = (await s.scalars(select(Match).where(Match.status == "AWAITING_STAKES", Match.created_at < now() - timedelta(hours=48)))).all()
        for m in stale:
            r = await s.execute(update(Match).where(Match.id == m.id, Match.status == "AWAITING_STAKES").values(status="CANCELLED"))
            if r.rowcount == 1: await mark_refunds(s, m.id)
