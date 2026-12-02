from datetime import datetime, timezone
from sqlalchemy import select, BigInteger, ForeignKey, String, Text, Boolean, Integer, DateTime, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from urllib.parse import urlsplit, urlunsplit
from config import settings

def now(): return datetime.now(timezone.utc)

class Base(DeclarativeBase): pass

class User(Base):
    __tablename__ = "users"
    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(200))
    username: Mapped[str | None] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(12), default="customer")   # customer | moderator
    status: Mapped[str] = mapped_column(String(12), default="active")   # active | suspended | blocked
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    alerts_ok: Mapped[bool] = mapped_column(Boolean, default=True)      # false = no reminders or promos
    last_nudge: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class UserPermission(Base):
    __tablename__ = "user_permissions"
    tg_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"), primary_key=True)
    perm: Mapped[str] = mapped_column(String(50), primary_key=True)

class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    ranges: Mapped[str | None] = mapped_column(String(80))      # price steps for this category, e.g. 5000,20000,50000

class Feature(Base):
    __tablename__ = "features"
    key: Mapped[str] = mapped_column(String(30), primary_key=True)
    label: Mapped[str] = mapped_column(String(60))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(Text)

class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    name: Mapped[str] = mapped_column(String(120))
    tier: Mapped[str | None] = mapped_column(String(30))
    price: Mapped[int] = mapped_column(Integer)                  # NGN, or Stars when method = stars
    cost: Mapped[int] = mapped_column(Integer, default=0)        # what it costs the owner (profit tracking)
    stock: Mapped[int | None] = mapped_column(Integer)          # None = unlimited; 0 = sold out
    allow_inst: Mapped[bool] = mapped_column(Boolean, default=False)     # installment plan offered
    inst_days: Mapped[int] = mapped_column(Integer, default=30)          # days allowed to finish an installment plan
    rent_price: Mapped[int | None] = mapped_column(Integer)              # rental price (None or 0 = not for rent)
    rent_days: Mapped[int | None] = mapped_column(Integer)               # days one rental covers
    method: Mapped[str] = mapped_column(String(8))               # bank | stars
    description: Mapped[str | None] = mapped_column(Text)
    photo_id: Mapped[str | None] = mapped_column(String(300))    # Telegram file_id
    video_id: Mapped[str | None] = mapped_column(String(300))
    delivery_kind: Mapped[str | None] = mapped_column(String(10))  # text | photo | document
    delivery_content: Mapped[str | None] = mapped_column(Text)     # text or file_id
    status: Mapped[str] = mapped_column(String(16), default="draft")
    featured: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Fav(Base):
    __tablename__ = "favs"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    product_id: Mapped[int] = mapped_column(primary_key=True)

class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str | None] = mapped_column(String(20), unique=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    product_name: Mapped[str] = mapped_column(String(120))      # snapshot
    amount: Mapped[int] = mapped_column(Integer)                 # locked at creation
    cost: Mapped[int] = mapped_column(Integer, default=0)        # cost snapshot at purchase
    reminded: Mapped[bool] = mapped_column(Boolean, default=False)
    plan: Mapped[str] = mapped_column(String(12), default="full")       # full | installment | rent
    paid_amount: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # installment deadline or rental end
    remind_state: Mapped[int] = mapped_column(Integer, default=0)       # 0 none, 1 three-day reminder sent, 2 one-day reminder sent
    wa_id: Mapped[int | None] = mapped_column(Integer)                  # WhatsApp number assigned to this order
    currency: Mapped[str] = mapped_column(String(4))             # NGN | XTR
    status: Mapped[str] = mapped_column(String(24), default="AWAITING_PAYMENT")
    pay_ref: Mapped[str | None] = mapped_column(String(80), unique=True)  # duplicate protection
    receipt_id: Mapped[str | None] = mapped_column(String(300))
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Tournament(Base):
    __tablename__ = "tournaments"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(Text)
    starts: Mapped[str | None] = mapped_column(String(80))
    slots: Mapped[int] = mapped_column(Integer, default=32)
    status: Mapped[str] = mapped_column(String(10), default="open")   # open | closed
    fee: Mapped[int] = mapped_column(Integer, default=0)               # entry fee in Naira, 0 = free
    cost: Mapped[int] = mapped_column(Integer, default=0)              # event cost to the owner
    prize_paid: Mapped[int] = mapped_column(Integer, default=0)        # prize money actually paid to winners
    settled: Mapped[bool] = mapped_column(Boolean, default=False)      # only settled tournaments count towards profit
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prize: Mapped[str | None] = mapped_column(Text)
    flyer_id: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class TEntry(Base):
    __tablename__ = "tournament_entries"
    tournament_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    charge_id: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(12), default="confirmed")   # pending | submitted | confirmed
    amount: Mapped[int] = mapped_column(Integer, default=0)                # Naira
    pay_ref: Mapped[str | None] = mapped_column(String(80), unique=True)
    receipt_id: Mapped[str | None] = mapped_column(String(300))
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    reminded: Mapped[bool] = mapped_column(Boolean, default=False)

class Page(Base):
    __tablename__ = "pages"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(40))
    body: Mapped[str] = mapped_column(Text)
    photo_id: Mapped[str | None] = mapped_column(String(300))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)

class Player(Base):
    __tablename__ = "players"
    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ff_uid: Mapped[str] = mapped_column(String(20))
    adult_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    bank: Mapped[str | None] = mapped_column(Text)

class Match(Base):
    __tablename__ = "matches"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(8), unique=True)
    a_id: Mapped[int] = mapped_column(BigInteger)
    b_id: Mapped[int | None] = mapped_column(BigInteger)
    a_uid: Mapped[str | None] = mapped_column(String(20))
    b_uid: Mapped[str | None] = mapped_column(String(20))
    rules: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="OPEN")
    stake: Mapped[int] = mapped_column(Integer, default=0)
    fee_pct: Mapped[int] = mapped_column(Integer, default=0)
    fee: Mapped[int] = mapped_column(Integer, default=0)
    payout: Mapped[int] = mapped_column(Integer, default=0)
    payout_status: Mapped[str] = mapped_column(String(8), default="none")
    payout_ref: Mapped[str | None] = mapped_column(String(80))
    payout_receipt: Mapped[str | None] = mapped_column(String(300))     # transfer receipt sent to the winner
    a_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    b_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    a_claim: Mapped[str | None] = mapped_column(String(1))
    b_claim: Mapped[str | None] = mapped_column(String(1))
    winner_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class MPay(Base):
    __tablename__ = "match_payments"
    match_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")   # pending | submitted | confirmed | refund_due | refunded
    ref: Mapped[str | None] = mapped_column(String(80), unique=True)
    receipt_id: Mapped[str | None] = mapped_column(String(300))
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger)
    refund_receipt: Mapped[str | None] = mapped_column(String(300))

class Expense(Base):
    __tablename__ = "expenses"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(120))
    amount: Mapped[int] = mapped_column(Integer)
    by: Mapped[int | None] = mapped_column(BigInteger)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class PartnerPayout(Base):
    __tablename__ = "partner_payouts"
    id: Mapped[int] = mapped_column(primary_key=True)
    amount: Mapped[int] = mapped_column(Integer)
    by: Mapped[int | None] = mapped_column(BigInteger)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class TResult(Base):
    __tablename__ = "tournament_results"
    tournament_id: Mapped[int] = mapped_column(primary_key=True)
    place: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)

class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(BigInteger)
    file_id: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(10))
    uq: Mapped[str | None] = mapped_column(String(80))                # Telegram's unique file id, to catch reused evidence
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Affiliate(Base):
    __tablename__ = "affiliates"
    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)
    status: Mapped[str] = mapped_column(String(10), default="pending")   # pending | approved | suspended
    approved_by: Mapped[int | None] = mapped_column(BigInteger)
    last_milestone: Mapped[int] = mapped_column(Integer, default=0)      # highest milestone already congratulated
    nudged: Mapped[int] = mapped_column(Integer, default=0)              # milestone already nudged about
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class AffPayout(Base):
    __tablename__ = "affiliate_payouts"
    id: Mapped[int] = mapped_column(primary_key=True)
    affiliate_id: Mapped[int] = mapped_column(BigInteger)
    amount: Mapped[int] = mapped_column(Integer)
    by: Mapped[int | None] = mapped_column(BigInteger)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Referral(Base):
    __tablename__ = "referrals"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)    # one referrer per user, ever
    affiliate_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    valid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # first CONFIRMED payment
    valid_via: Mapped[str | None] = mapped_column(String(12))

class Submission(Base):
    __tablename__ = "submissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    title: Mapped[str] = mapped_column(String(120))
    price: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(Text)
    video_id: Mapped[str] = mapped_column(String(300))
    vkind: Mapped[str] = mapped_column(String(8), default="video")
    status: Mapped[str] = mapped_column(String(12), default="pending")   # pending | approved | rejected
    note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class OrderPayment(Base):
    __tablename__ = "order_payments"          # every payment received on WhatsApp, recorded one by one
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(Integer)
    amount: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(12))          # full | down | installment | rent
    by: Mapped[int | None] = mapped_column(BigInteger)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class WaContact(Base):
    __tablename__ = "wa_contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(40))
    number: Mapped[str] = mapped_column(String(20))        # digits with country code, e.g. 2348012345678
    purpose: Mapped[str] = mapped_column(String(6), default="all")      # sell | shop | all
    active: Mapped[bool] = mapped_column(Boolean, default=True)

class Audit(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str | None] = mapped_column(String(80))
    detail: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

_u = urlsplit(settings.database_url)
_ssl = "sslmode=require" in _u.query or any(h in _u.netloc for h in ("neon.tech", "supabase", "aivencloud"))
engine = create_async_engine(urlunsplit(_u._replace(query="")), pool_pre_ping=True, pool_size=10, max_overflow=10, pool_recycle=300,
    connect_args={"ssl": True, "statement_cache_size": 0} if _ssl else {})   # works with Neon/Supabase free databases
Session = async_sessionmaker(engine, expire_on_commit=False)

FEATURES = [("favourites","Favourites"),("featured","Featured products"),("new_arrivals","New arrivals"),
            ("support","Customer support"),("tournaments","Tournaments"),("arena_1v1","1v1 challenges"),("creator_promo","Creator promotions (coming soon)"),("affiliate","Affiliate program"),("sell","Sell products"),("shop_whatsapp","Shop payments on WhatsApp")]

async def init_db():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        for q in ("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS fee INTEGER DEFAULT 0",
                  "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS prize TEXT",
                  "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS flyer_id VARCHAR(300)",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS charge_id VARCHAR(120)",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS status VARCHAR(12) DEFAULT 'confirmed'",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS amount INTEGER DEFAULT 0",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS pay_ref VARCHAR(80)",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS receipt_id VARCHAR(300)",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS reviewed_by BIGINT",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT now()",
                  "CREATE UNIQUE INDEX IF NOT EXISTS ix_tentry_payref ON tournament_entries(pay_ref)",
                  "ALTER TABLE categories ADD COLUMN IF NOT EXISTS ranges VARCHAR(80)",
                  "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen TIMESTAMPTZ",
                  "ALTER TABLE products ADD COLUMN IF NOT EXISTS allow_inst BOOLEAN DEFAULT FALSE",
                  "ALTER TABLE products ADD COLUMN IF NOT EXISTS inst_days INTEGER DEFAULT 30",
                  "ALTER TABLE products ADD COLUMN IF NOT EXISTS rent_price INTEGER",
                  "ALTER TABLE products ADD COLUMN IF NOT EXISTS rent_days INTEGER",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS plan VARCHAR(12) DEFAULT 'full'",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_amount INTEGER DEFAULT 0",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS due_at TIMESTAMPTZ",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS remind_state INTEGER DEFAULT 0",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS wa_id INTEGER",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS payout_receipt VARCHAR(300)",
                  "ALTER TABLE match_payments ADD COLUMN IF NOT EXISTS refund_receipt VARCHAR(300)",
                  "CREATE INDEX IF NOT EXISTS ix_orders_due ON orders(status, due_at)",
                  "CREATE INDEX IF NOT EXISTS ix_orderpay_order ON order_payments(order_id)",
                  "ALTER TABLE users ADD COLUMN IF NOT EXISTS alerts_ok BOOLEAN DEFAULT TRUE",
                  "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_nudge TIMESTAMPTZ",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS reminded BOOLEAN DEFAULT FALSE",
                  "ALTER TABLE tournament_entries ADD COLUMN IF NOT EXISTS reminded BOOLEAN DEFAULT FALSE",
                  "CREATE INDEX IF NOT EXISTS ix_submissions_status ON submissions(status)",
                  "ALTER TABLE affiliates ADD COLUMN IF NOT EXISTS last_milestone INTEGER DEFAULT 0",
                  "ALTER TABLE affiliates ADD COLUMN IF NOT EXISTS nudged INTEGER DEFAULT 0",
                  "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS prize_paid INTEGER DEFAULT 0",
                  "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS settled BOOLEAN DEFAULT FALSE",
                  "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS settled_at TIMESTAMPTZ",
                  "ALTER TABLE evidence ADD COLUMN IF NOT EXISTS uq VARCHAR(80)",
                  "CREATE INDEX IF NOT EXISTS ix_users_seen ON users(last_seen)",
                  "CREATE INDEX IF NOT EXISTS ix_users_created ON users(created_at)",
                  "CREATE INDEX IF NOT EXISTS ix_referrals_aff ON referrals(affiliate_id)",
                  "CREATE INDEX IF NOT EXISTS ix_evidence_uq ON evidence(uq)",
                  "CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status)",
                  "CREATE INDEX IF NOT EXISTS ix_orders_user ON orders(user_id)",
                  "CREATE INDEX IF NOT EXISTS ix_matches_status ON matches(status)",
                  "CREATE INDEX IF NOT EXISTS ix_matches_a ON matches(a_id)",
                  "CREATE INDEX IF NOT EXISTS ix_matches_b ON matches(b_id)",
                  "CREATE INDEX IF NOT EXISTS ix_tentries_t ON tournament_entries(tournament_id)",
                  "CREATE INDEX IF NOT EXISTS ix_products_cat ON products(category_id, status)",
                  "CREATE INDEX IF NOT EXISTS ix_evidence_match ON evidence(match_id)",
                  "ALTER TABLE products ADD COLUMN IF NOT EXISTS cost INTEGER DEFAULT 0",
                  "ALTER TABLE products ADD COLUMN IF NOT EXISTS stock INTEGER",
                  "ALTER TABLE orders ADD COLUMN IF NOT EXISTS cost INTEGER DEFAULT 0",
                  "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS cost INTEGER DEFAULT 0",
                  "ALTER TABLE players ADD COLUMN IF NOT EXISTS adult_ok BOOLEAN DEFAULT FALSE",
                  "ALTER TABLE players ADD COLUMN IF NOT EXISTS bank TEXT",
                  "ALTER TABLE matches ALTER COLUMN status TYPE VARCHAR(20)",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS stake INTEGER DEFAULT 0",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS fee_pct INTEGER DEFAULT 0",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS fee INTEGER DEFAULT 0",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS payout INTEGER DEFAULT 0",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS payout_status VARCHAR(8) DEFAULT 'none'",
                  "ALTER TABLE matches ADD COLUMN IF NOT EXISTS payout_ref VARCHAR(80)"):
            await c.execute(text(q))          # upgrades tables created by an earlier version
        # audit log is append-only at database level
        await c.execute(text("""CREATE OR REPLACE FUNCTION audit_block() RETURNS trigger AS $$
          BEGIN RAISE EXCEPTION 'audit_logs is append-only'; END; $$ LANGUAGE plpgsql"""))
        await c.execute(text("DROP TRIGGER IF EXISTS audit_ro ON audit_logs"))
        await c.execute(text("""CREATE TRIGGER audit_ro BEFORE UPDATE OR DELETE ON audit_logs
          FOR EACH ROW EXECUTE FUNCTION audit_block()"""))
    try:
        async with engine.begin() as c2:
            await c2.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_player_uid ON players(ff_uid)"))   # one Free Fire UID = one account
    except Exception: pass          # old duplicates exist: new ones are still blocked in code
    async with Session() as s, s.begin():
        for k, l in FEATURES:
            if not await s.get(Feature, k):
                s.add(Feature(key=k, label=l, enabled=k not in ("tournaments","arena_1v1","creator_promo")))
        if not (await s.scalars(select(Category).limit(1))).first():
            s.add_all([Category(name="Gaming Gear"), Category(name="Gaming Services")])
        if not await s.get(Setting, "terms"):
            s.add(Setting(key="terms", value="1. Orders are confirmed only after our team verifies your payment in our bank account.\n2. GAMEHUB does not buy, sell or transfer game accounts.\n3. Digital items are delivered here in the bot after confirmation.\n4. Contact Support for any problem with an order."))
