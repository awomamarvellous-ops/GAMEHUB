"""Private 1v1 Arena. Friends register a match, confirm it, report results with proof.
Both agree -> result stands. They disagree -> an administrator decides. No money is handled here."""
import secrets
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select, update, func, or_
from bot import bot, kb, show, esc, safe_send, need, Throttle
from config import settings
from db import Session, Player, Match, Evidence, Feature, User, UserPermission
from perms import audit

ar = Router()
ar.message.middleware(Throttle()); ar.callback_query.middleware(Throttle())
ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
LABEL = {"OPEN": "⏳ Waiting for opponent", "CONFIRMING": "🤝 Confirming", "LIVE": "🔥 Live", "DISPUTED": "⚖️ Under review",
         "COMPLETED": "✅ Completed", "CANCELLED": "🚫 Cancelled"}
ACTIVE = ("OPEN", "CONFIRMING", "LIVE", "DISPUTED")
tag = lambda m: f"M-{m.code}"

async def name(s, uid):
    u = await s.get(User, uid); return esc((u.name if u else None) or str(uid))
async def staff(s):
    return {settings.owner_id} | set(await s.scalars(select(UserPermission.tg_id).where(UserPermission.perm == "arena.manage")))
def side(m, uid): return "A" if uid == m.a_id else "B" if uid == m.b_id else None
def back_btn(mid): return [("🎯 Open match", f"vm:{mid}")]

# ---------------- menu ----------------
@ar.callback_query(F.data == "v1")
async def v1(c: CallbackQuery, state: FSMContext):
    await state.clear()
    async with Session() as s:
        f = await s.get(Feature, "arena_1v1")
        if not (f and f.enabled): return await c.answer("The 1v1 Arena is not open yet.", show_alert=True)
        pl = await s.get(Player, c.from_user.id)
    ident = f"🆔 Your Free Fire ID: <code>{pl.ff_uid}</code>" if pl else "🆔 First, set your Free Fire ID (button below)."
    await show(c, "⚔️ <b>1v1 Arena</b>\nChallenge someone you know. Play. Prove it. Climb the board.\n<i>No money is handled here.</i>\n\n" + ident, kb([
        [("➕ Create match", "v1c"), ("🔑 Join with code", "v1j")], [("🎯 Active match", "v1a"), ("📜 History", "v1h")],
        [("🏅 Leaderboard", "v1l"), ("🆔 My Free Fire ID", "v1u")], [("⬅️ Back", "home")]]))

class UID(StatesGroup): val = State()
@ar.callback_query(F.data == "v1u")
async def v1u(c: CallbackQuery, state: FSMContext):
    await state.set_state(UID.val); await c.message.answer("Send your Free Fire UID (numbers only)."); await c.answer()
@ar.message(UID.val, F.text)
async def uid_val(m: Message, state: FSMContext):
    t = m.text.strip()
    if not (t.isdigit() and 6 <= len(t) <= 14): return await m.answer("That does not look like a Free Fire UID. Send numbers only.")
    async with Session() as s, s.begin():
        p = await s.get(Player, m.from_user.id)
        if p: p.ff_uid = t
        else: s.add(Player(tg_id=m.from_user.id, ff_uid=t))
        await audit(s, m.from_user.id, "arena.uid", m.from_user.id)
    await state.clear(); await m.answer("✅ Saved.", reply_markup=kb([[("➕ Create match", "v1c"), ("🔑 Join", "v1j")], [("⬅️ Arena", "v1")]]))

async def need_uid(c):
    async with Session() as s: p = await s.get(Player, c.from_user.id)
    if not p: await c.answer("Set your Free Fire ID first.", show_alert=True)
    return p

# ---------------- create / join ----------------
class NM(StatesGroup): rules = State()
class JM(StatesGroup): code = State()
@ar.callback_query(F.data == "v1c")
async def v1c(c: CallbackQuery, state: FSMContext):
    if not await need_uid(c): return
    async with Session() as s:
        n = await s.scalar(select(func.count()).select_from(Match).where(Match.status.in_(ACTIVE), or_(Match.a_id == c.from_user.id, Match.b_id == c.from_user.id)))
    if n >= 3: return await c.answer("Finish your current matches first (max 3).", show_alert=True)
    await state.set_state(NM.rules)
    await c.message.answer("Describe the match rules.\nExample: <i>Clash Squad 1v1, Bermuda, best of 3, no gloo wall</i>"); await c.answer()
@ar.message(NM.rules, F.text)
async def nm_rules(m: Message, state: FSMContext):
    async with Session() as s, s.begin():
        p = await s.get(Player, m.from_user.id)
        for _ in range(5):
            code = "".join(secrets.choice(ALPHA) for _ in range(6))
            if not await s.scalar(select(Match.id).where(Match.code == code)): break
        x = Match(code=code, a_id=m.from_user.id, a_uid=p.ff_uid, rules=m.text[:300], status="OPEN"); s.add(x); await s.flush()
        await audit(s, m.from_user.id, "arena.create", x.id)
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
        r = await s.execute(update(Match).where(Match.id == x.id, Match.status == "OPEN", Match.b_id.is_(None))
                            .values(b_id=m.from_user.id, b_uid=p.ff_uid, status="CONFIRMING"))
        if r.rowcount != 1: return await m.answer("That match is no longer open.")
        await audit(s, m.from_user.id, "arena.join", x.id)
        who = await name(s, m.from_user.id)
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
    me = side(m, uid)
    t = (f"⚔️ <b>{tag(m)}</b> · {LABEL[m.status]}\n📋 {esc(m.rules)}\n\n"
         f"🅰️ {na} · UID <code>{m.a_uid}</code> {'✅' if m.a_ok else '⏳'}\n🅱️ {nb} · UID <code>{m.b_uid or '—'}</code> {'✅' if m.b_ok else '⏳'}")
    rows = []
    if m.status == "OPEN": t += f"\n\nShare <code>{tag(m)}</code> with your opponent."; rows.append([("🚫 Cancel match", f"vx:{mid}")])
    elif m.status == "CONFIRMING":
        if not (m.a_ok if me == "A" else m.b_ok): rows.append([("✅ Confirm match", f"vy:{mid}")])
        else: t += "\n\nWaiting for your opponent to confirm."
        rows.append([("🚫 Cancel match", f"vx:{mid}")])
    elif m.status == "LIVE":
        mine = m.a_claim if me == "A" else m.b_claim
        if mine is None: t += "\n\nPlay your match, then report the result."; rows.append([("🏆 I won", f"vw:{mid}:W"), ("🏳 I lost", f"vw:{mid}:L")])
        else: t += "\n\n✅ Your result is in. Waiting for your opponent."
        rows.append([("📎 Add proof", f"ve:{mid}"), ("⚠️ Dispute", f"vd:{mid}")])
    elif m.status == "DISPUTED": t += "\n\nAn administrator is reviewing the evidence."; rows.append([("📎 Add proof", f"ve:{mid}")])
    elif m.status == "COMPLETED": t += f"\n\n🏆 Winner: <b>{win}</b>"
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
    await show(c, "🎯 <b>Your active matches</b>" if ms else "You have no active matches.",
               kb([[(f"{tag(m)} · {LABEL[m.status]}", f"vm:{m.id}")] for m in ms] + [[("⬅️ Arena", "v1")]]))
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
        lines = [f"{i+1}. {await name(s, uid)} · {w} win{'s' if w != 1 else ''}" for i, (uid, w) in enumerate(rows)]
    await show(c, "🏅 <b>Leaderboard</b>\n" + ("\n".join(lines) or "No results yet. Be the first."), kb([[("⬅️ Arena", "v1")]]))

# ---------------- confirm / cancel ----------------
@ar.callback_query(F.data.startswith("vy:"))
async def vy(c: CallbackQuery):
    mid, uid, live = int(c.data[3:]), c.from_user.id, False
    async with Session() as s, s.begin():
        m = await s.get(Match, mid); sd = side(m, uid) if m else None
        if not sd: return await c.answer("Not your match.", show_alert=True)
        await s.execute(update(Match).where(Match.id == mid, Match.status == "CONFIRMING").values(**{"a_ok" if sd == "A" else "b_ok": True}))
        await s.refresh(m)
        if m.a_ok and m.b_ok:
            r = await s.execute(update(Match).where(Match.id == mid, Match.status == "CONFIRMING").values(status="LIVE")); live = r.rowcount == 1
        await audit(s, uid, "arena.confirm", mid)
    if live:
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"🔥 <b>{tag(m)} is LIVE.</b>\nDetails are locked. Play your match, then report the result.", reply_markup=kb([back_btn(mid)]))
    t, mk = await render(mid, uid); await show(c, t, mk)
@ar.callback_query(F.data.startswith("vx:"))
async def vx(c: CallbackQuery):
    mid, uid = int(c.data[3:]), c.from_user.id
    async with Session() as s, s.begin():
        m = await s.get(Match, mid)
        if not m or side(m, uid) is None: return await c.answer("Not your match.", show_alert=True)
        r = await s.execute(update(Match).where(Match.id == mid, Match.status.in_(("OPEN", "CONFIRMING"))).values(status="CANCELLED"))
        if r.rowcount != 1: return await c.answer("It is already live. Use Dispute if there is a problem.", show_alert=True)
        await audit(s, uid, "arena.cancel", mid)
    other = m.b_id if uid == m.a_id else m.a_id
    if other: await safe_send(bot, other, text=f"🚫 Match {tag(m)} was cancelled.")
    await show(c, "Match cancelled.", kb([[("⬅️ Arena", "v1")]]))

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
    if m.photo: return m.photo[-1].file_id, "photo"
    if m.video: return m.video.file_id, "video"
    if m.document: return m.document.file_id, "document"
    return None, None
@ar.message(EV.proof, F.photo | F.video | F.document)
async def ev_proof(m: Message, state: FSMContext):
    d = await state.get_data(); fid, kind = media(m)
    async with Session() as s, s.begin(): s.add(Evidence(match_id=d["mid"], user_id=m.from_user.id, file_id=fid, kind=kind))
    await state.clear(); await apply_claim(m.from_user.id, d["mid"], d["claim"])
    t, mk = await render(d["mid"], m.from_user.id); await m.answer(t, reply_markup=mk)
@ar.callback_query(F.data.startswith("ve:"))
async def ve(c: CallbackQuery, state: FSMContext):
    await state.update_data(mid=int(c.data[3:])); await state.set_state(EV.extra)
    await c.message.answer("Send a screenshot or screen recording."); await c.answer()
@ar.message(EV.extra, F.photo | F.video | F.document)
async def ev_extra(m: Message, state: FSMContext):
    d = await state.get_data(); fid, kind = media(m)
    async with Session() as s, s.begin():
        x = await s.get(Match, d["mid"])
        if not x or side(x, m.from_user.id) is None: return
        s.add(Evidence(match_id=d["mid"], user_id=m.from_user.id, file_id=fid, kind=kind))
    await state.clear(); await m.answer("📎 Proof saved.", reply_markup=kb([back_btn(d["mid"])]))

async def apply_claim(uid, mid, claim):
    outcome = "waiting"
    async with Session() as s, s.begin():
        m = await s.get(Match, mid); sd = side(m, uid)
        col = Match.a_claim if sd == "A" else Match.b_claim
        r = await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE", col.is_(None)).values({("a_claim" if sd == "A" else "b_claim"): claim}))
        if r.rowcount != 1: return
        await s.refresh(m); await audit(s, uid, "arena.report", mid, {"claim": claim})
        if m.a_claim and m.b_claim:
            if m.a_claim == m.b_claim:
                win = m.a_id if claim == "A" else m.b_id
                await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE").values(status="COMPLETED", winner_id=win))
                outcome, wn = "done", await name(s, win)
            else:
                await s.execute(update(Match).where(Match.id == mid, Match.status == "LIVE").values(status="DISPUTED")); outcome = "disputed"
                ids = await staff(s)
    if outcome == "done":
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"🏆 <b>{tag(m)}</b> confirmed. Winner: <b>{wn}</b>", reply_markup=kb([back_btn(mid)]))
    elif outcome == "disputed":
        for u in (m.a_id, m.b_id): await safe_send(bot, u, text=f"⚖️ {tag(m)}: your results do not match. An administrator will review the evidence.")
        for u in ids: await safe_send(bot, u, text=f"⚖️ Dispute on {tag(m)}", reply_markup=kb([[("Review", f"vz:{mid}")]]))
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
        await audit(s, c.from_user.id, "arena.dispute", mid); ids = await staff(s)
    for u in ids: await safe_send(bot, u, text=f"⚖️ Dispute raised on {tag(m)}", reply_markup=kb([[("Review", f"vz:{mid}")]]))
    await c.answer("Sent to the administrators."); t, mk = await render(mid, c.from_user.id); await show(c, t, mk)

# ---------------- admin: resolve disputes ----------------
@ar.callback_query(F.data == "vq")
async def vq(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    async with Session() as s: ms = (await s.scalars(select(Match).where(Match.status == "DISPUTED").order_by(Match.id))).all()
    await show(c, "⚖️ <b>Disputed matches</b>" if ms else "No disputes. 🎉", kb([[(tag(m), f"vz:{m.id}")] for m in ms] + [[("⬅️ Back", "adm")]]))
@ar.callback_query(F.data.startswith("vz:"))
async def vz(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    mid = int(c.data[3:])
    async with Session() as s:
        m = await s.get(Match, mid); na, nb = await name(s, m.a_id), await name(s, m.b_id)
        ev = (await s.scalars(select(Evidence).where(Evidence.match_id == mid).order_by(Evidence.id).limit(10))).all()
    cl = lambda x: "—" if x is None else f"{'🅰️' if x == 'A' else '🅱️'} wins"
    await c.message.answer(f"⚖️ <b>{tag(m)}</b>\n📋 {esc(m.rules)}\n\n🅰️ {na} · <code>{m.a_uid}</code> says: {cl(m.a_claim)}\n🅱️ {nb} · <code>{m.b_uid}</code> says: {cl(m.b_claim)}\n\nEvidence files: {len(ev)}",
        reply_markup=kb([[("🅰️ A wins", f"vr:{mid}:A"), ("🅱️ B wins", f"vr:{mid}:B")], [("❎ Void match", f"vr:{mid}:V")]]))
    for e in ev:
        who = "🅰️" if e.user_id == m.a_id else "🅱️"
        try:
            await {"photo": bot.send_photo, "video": bot.send_video}.get(e.kind, bot.send_document)(c.from_user.id, e.file_id, caption=f"Evidence from {who}")
        except TelegramBadRequest: pass
    await c.answer()
@ar.callback_query(F.data.startswith("vr:"))
async def vr(c: CallbackQuery):
    if not await need(c, "arena.manage"): return
    _, mid, res = c.data.split(":"); mid = int(mid)
    async with Session() as s, s.begin():
        m = await s.get(Match, mid)
        win = m.a_id if res == "A" else m.b_id if res == "B" else None
        r = await s.execute(update(Match).where(Match.id == mid, Match.status == "DISPUTED").values(status="CANCELLED" if res == "V" else "COMPLETED", winner_id=win))
        if r.rowcount != 1: return await c.answer("Already resolved.", show_alert=True)
        await audit(s, c.from_user.id, "arena.resolve", mid, {"result": res})
        wn = await name(s, win) if win else None
    msg = f"⚖️ {tag(m)} decided by an administrator. Winner: <b>{wn}</b>" if win else f"⚖️ {tag(m)} was voided by an administrator."
    for u in (m.a_id, m.b_id): await safe_send(bot, u, text=msg)
    await c.answer("Done"); await vq(c)
