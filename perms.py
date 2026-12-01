import json
from sqlalchemy import select
from config import settings
from db import UserPermission, User, Audit, Setting

# The owner can grant these one by one.
GRANTABLE = ["products.view","products.create","products.edit","products.publish","products.archive",
  "categories.manage","orders.view","orders.manage","payments.review","payments.confirm",
  "tournaments.manage","sellers.review","users.manage","arena.manage","pages.manage","customers.reply","support.reply","announcements.send","audit.view"]
# Owner only. Never grantable, never stored.
OWNER_ONLY = ["analytics.view","affiliate.manage","partner.manage","backup.manage","stakes.settings","moderators.manage","permissions.manage","features.toggle","settings.edit","bank.edit"]

def is_owner(uid: int) -> bool: return uid == settings.owner_id

async def perms_of(s, uid: int) -> set[str]:
    if is_owner(uid): return set(GRANTABLE) | set(OWNER_ONLY)
    u = await s.get(User, uid)
    if not u or u.status != "active": return set()
    out = set()
    if u.role == "moderator":
        out = set(await s.scalars(select(UserPermission.perm).where(UserPermission.tg_id == uid))) & set(GRANTABLE)   # read live: revoking is instant
    pid = await s.get(Setting, "partner_id")
    if pid and pid.value == str(uid): out.add("partner.view")     # the partner sees only their own earnings page
    return out

async def can(s, uid: int, perm: str) -> bool: return perm in await perms_of(s, uid)

async def audit(s, actor: int, action: str, target=None, detail=None):
    s.add(Audit(actor=actor, action=action, target=str(target) if target is not None else None,
                detail=json.dumps(detail) if detail else None))
