# GAMEHUB bot (Python)

Stack: aiogram 3, FastAPI webhook, PostgreSQL, Redis, Docker.

## Run (tomorrow)
1. Create the bot in @BotFather, copy the token.
2. Get your numeric Telegram ID (@userinfobot).
3. `cp .env.example .env` and fill every value. BASE_URL must be public HTTPS.
4. `docker compose up -d --build`
5. In Telegram: /start, then /admin.

## First setup in /admin
Categories -> add one. Bank details -> set. Terms -> set. New product -> follow prompts.

## Safety rules built in
- Owner = OWNER_ID env value only. Never stored, never editable.
- Moderator permissions are read from the database on every tap.
- Payment: receipt never confirms anything. A person must press Confirm, then confirm again.
- Atomic status changes: no double approval, no double delivery, duplicate bank refs rejected.
- Audit log is append-only at database level.
- Webhook checks Telegram's secret header.

## Before real customers
- Back up Postgres daily (pg_dump to storage you control).
- Put it behind HTTPS (Caddy or Nginx).
- Do NOT list Free Fire accounts. Garena bans account transfers.
- Add Alembic migrations before changing tables in production.

## Deploy on Render
1. New > PostgreSQL (paid plan; free databases expire). Copy the Internal Database URL into DATABASE_URL.
2. New > Key Value (Redis). Copy its Internal URL into REDIS_URL.
3. New > Web Service > this repo > Runtime: Docker. Use a paid instance (free ones sleep and delay payments/notifications).
4. Add env vars: BOT_TOKEN, OWNER_ID, WEBHOOK_SECRET, BASE_URL (your https://xxx.onrender.com), DATABASE_URL, REDIS_URL.
5. Health check path: /health

## Free launch (v1)
Database: Neon free Postgres (does not expire). Hosting: Render free web service. REDIS_URL: leave empty.
Keep awake: UptimeRobot free monitor on https://YOUR-APP.onrender.com/health every 5 minutes.
