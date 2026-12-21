# Frok Trial Bot
# Issues 14-day / 5-video trial codes for Frok via a Discord slash command.
# LOCKED DOWN: works only inside the home guild; /trial is owner-only.
# Runs as a free Render *web service* (tiny HTTP health endpoint + UptimeRobot keep-alive).
# Storage lives on Neon Postgres (same table the website reads).
import os
import re
import sys
import secrets
import hashlib
import asyncio
import logging
from datetime import datetime

import asyncpg
import discord
import aiohttp
from discord import app_commands
from discord.ext import tasks
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("frok-trial-bot")

DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
# The bot stays the only issuer. After INSERT we also mirror the code into the
# website's Neon DB through a signed endpoint, so it works even if the bot and
# the site happen to use different DATABASE_URLs.
FROK_SITE_API = os.environ.get("FROK_SITE_API", "https://frokk.vercel.app").rstrip("/")
FROK_TRIAL_SYNC_SECRET = os.environ.get("FROK_TRIAL_SYNC_SECRET", "").strip()
# How often the bot pings the website reconciler (roles / expiry / trial sync).
FROK_SYNC_INTERVAL_SECONDS = max(60, int(os.environ.get("FROK_SYNC_INTERVAL_SECONDS", "300")))
BOT_VERSION = "2026-12-21-collab"

# ── hard lock-down ─────────────────────────────────────────
# The bot functions ONLY in this server …
HOME_GUILD_ID = int(os.environ.get("GUILD_ID", "1550044448229167136"))
# … and /trial works ONLY for this Discord user.
OWNER_USER_ID = int(os.environ.get("OWNER_USER_ID", "1254554467827847343"))
# ────────────────────────────────────────────────────────────

if not DISCORD_TOKEN:
    log.error("DISCORD_TOKEN is not set — exiting.")
    sys.exit(1)
if not DATABASE_URL:
    log.error("DATABASE_URL (Neon Postgres connection string) is not set — exiting.")
    sys.exit(1)

# Neon's connection URI carries sslmode/channel_binding which asyncpg doesn't understand.
def _clean_dsn(url: str) -> str:
    url = re.sub(r"([?&])sslmode=[^&]*", r"\1", url)
    url = re.sub(r"([?&])channel_binding=[^&]*", r"\1", url)
    url = re.sub(r"\?&", "?", url)
    url = url.replace("?&", "?").rstrip("?&")
    return url

DSN = _clean_dsn(DATABASE_URL)

# No ambiguous glyphs (0/O, 1/I/L) in user-facing codes
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def gen_code() -> str:
    return "FROK-TRIAL-" + "".join(secrets.choice(ALPHABET) for _ in range(10))


# ── automated issue endpoint (signed) ─────────────────────────
# Used only by the separate Gmail delivery site. The bot remains the sole
# issuer: the site sends a signed request and never writes frok_trials itself.
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
REQUEST_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")


def secret_ok(value: str) -> bool:
    if not FROK_TRIAL_SYNC_SECRET:
        return False
    a = str(value or "").encode("utf-8")
    b = FROK_TRIAL_SYNC_SECRET.encode("utf-8")
    return len(a) == len(b) and secrets.compare_digest(a, b)


async def issue_code_for_request(request_id: str, email: str, amount: str, gmail_uid: str) -> dict:
    """Issue (or replay) one code for one Creators.sa paid-message email."""
    ticket = "mail:" + request_id
    pool = await get_pool()
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            """SELECT code, expires_at, max_videos FROM frok_trials
               WHERE ticket = $1 AND source = 'creators-mail' LIMIT 1""",
            ticket,
        )
        if existing:
            code = existing["code"]
            expires_at = existing["expires_at"]
            max_videos = existing["max_videos"]
        else:
            code = gen_code()
            row = await conn.fetchrow(
                """
                INSERT INTO frok_trials (code, expires_at, max_videos, ticket, source)
                VALUES ($1, now() + interval '14 days', 5, $2, 'creators-mail')
                RETURNING expires_at, max_videos
                """,
                code,
                ticket,
            )
            expires_at = row["expires_at"]
            max_videos = row["max_videos"]

    # The code must actually activate on frokk.vercel.app before we email it.
    # Re-syncing an existing code is safe (import uses ON CONFLICT DO NOTHING).
    if not await sync_code_to_site(code, expires_at, ticket):
        raise RuntimeError("site_sync_failed")

    log.info("issued automated trial %s for %s (uid=%s, amount=%s)", code, email, gmail_uid, amount)
    return {
        "ok": True,
        "code": code,
        "expires_at": expires_at.isoformat(),
        "max_videos": int(max_videos or 5),
    }


async def issue_code_endpoint(request: web.Request):
    if not secret_ok(request.headers.get("x-frok-sync-secret", "")):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "bad_json"}, status=400)

    request_id = str(body.get("request_id", "")).strip().lower()
    email = str(body.get("email", "")).strip().lower()
    amount = str(body.get("amount", ""))[:20]
    gmail_uid = str(body.get("gmail_uid", ""))[:40]

    if not REQUEST_ID_RE.fullmatch(request_id):
        return web.json_response({"ok": False, "error": "invalid_request_id"}, status=400)
    if not EMAIL_RE.fullmatch(email) or len(email) > 254:
        return web.json_response({"ok": False, "error": "invalid_email"}, status=400)

    try:
        result = await issue_code_for_request(request_id, email, amount, gmail_uid)
        return web.json_response(result)
    except Exception:
        log.exception("automated code issue failed")
        return web.json_response({"ok": False, "error": "issue_failed"}, status=502)


async def sync_code_to_site(code: str, expires_at, ticket: str) -> bool:
    """Mirror a Discord-issued code into the website's DB (signed request)."""
    if not FROK_TRIAL_SYNC_SECRET:
        log.warning("FROK_TRIAL_SYNC_SECRET not set — code only lives in the bot DB")
        return False
    payload = {
        "code": code,
        "expires_at": expires_at.isoformat(),
        "max_videos": 5,
        "ticket": ticket,
    }
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                FROK_SITE_API + "/api/trial/import",
                json=payload,
                headers={"x-frok-sync-secret": FROK_TRIAL_SYNC_SECRET},
            ) as resp:
                if resp.status != 200:
                    log.warning("site sync failed (%s): %s", resp.status, await resp.text())
                    return False
        log.info("synced trial %s to site", code)
        return True
    except Exception:
        log.exception("site sync failed for %s", code)
        return False


async def site_api_json(method: str, path: str, payload: dict | None = None) -> tuple[int, dict | None]:
    """Call a signed FROK site API (x-frok-sync-secret). Never raises."""
    if not FROK_TRIAL_SYNC_SECRET:
        return 0, None
    headers = {"x-frok-sync-secret": FROK_TRIAL_SYNC_SECRET}
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, FROK_SITE_API + path, json=payload, headers=headers) as resp:
                try:
                    data = await resp.json()
                except Exception:
                    data = None
                return resp.status, data if isinstance(data, dict) else None
    except Exception:
        log.exception("site api request failed: %s %s", method, path)
        return 0, None


def _fmt_num(value) -> str:
    try:
        return f"{int(value or 0):,}"
    except Exception:
        return str(value or 0)


intents = discord.Intents.default()  # slash commands only — no privileged intents
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
HOME_GUILD = discord.Object(id=HOME_GUILD_ID)

_pool: asyncpg.Pool | None = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3, ssl="require")
    return _pool


def _is_home(interaction: discord.Interaction) -> bool:
    return interaction.guild_id == HOME_GUILD_ID


def _is_owner(interaction: discord.Interaction) -> bool:
    return interaction.user.id == OWNER_USER_ID


@tree.command(name="trial", description="إصدار كود تجربة Frok — 5 فيديوهات، 14 يوم")
async def trial_cmd(interaction: discord.Interaction):
    # Hard lock: server first, then owner.
    if not _is_home(interaction):
        await interaction.response.send_message("هذا البوت يعمل داخل سيرفر Frok فقط.", ephemeral=True)
        return
    if not _is_owner(interaction):
        await interaction.response.send_message("هذا الأمر غير متاح لك.", ephemeral=True)
        return

    await interaction.response.defer()
    try:
        code = None
        expires_at = None
        # Primary: ask the website to issue the code straight into the table it
        # reads at activation. No dependency on the bot's own Neon connection.
        if FROK_TRIAL_SYNC_SECRET:
            request_id = hashlib.sha256(f"discord:{interaction.id}".encode()).hexdigest()
            email = f"user{interaction.user.id}@discord.local"
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    FROK_SITE_API + "/api/trial/issue",
                    json={
                        "request_id": request_id,
                        "email": email,
                        "amount": "0",
                        "gmail_uid": str(interaction.user.id),
                    },
                    headers={"x-frok-sync-secret": FROK_TRIAL_SYNC_SECRET},
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        issued = str(data.get("code") or "").strip().upper()
                        if issued.startswith("FROK-TRIAL-"):
                            code = issued
                            expires_at = datetime.fromisoformat(
                                str(data.get("expires_at", "")).replace("Z", "+00:00")
                            )
            if not code:
                log.warning("site issuer refused /trial — falling back to local DB")
        if not code:
            # Legacy fallback: issue locally and mirror to the website.
            pool = await get_pool()
            code = gen_code()
            ticket = f"{getattr(interaction.channel, 'id', 0)}/{interaction.user.id}"
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO frok_trials (code, expires_at, max_videos, ticket, source)
                    VALUES ($1, now() + interval '14 days', 5, $2, 'discord')
                    RETURNING expires_at
                    """,
                    code,
                    ticket,
                )
            expires_at = row["expires_at"]
            await sync_code_to_site(code, expires_at, ticket)
        expires = expires_at.strftime("%Y-%m-%d")
        msg = (
            f"أهلاً {interaction.user.mention} — كود تجربتك جاهز:\n"
            f"**`{code}`**\n\n"
            f"الصقه في موقع Frok تحت خانة «كود التجربة» (frokk.vercel.app)\n"
            f"• 5 فيديوهات كاملة الجودة — نفس نسخة التفعيل\n"
            f"• صالح حتى **{expires}** (14 يوم)\n"
            f"• بدون بطاقة وبدون إنشاء حساب\n\n"
            f"خلصت الـ5 أو انتهى الوقت؟ التفعيل الكامل من https://frokk.vercel.app"
        )
        await interaction.followup.send(msg)
        log.info("issued trial %s for user %s in guild %s", code, interaction.user.id, interaction.guild_id)
    except Exception:
        log.exception("failed to issue trial code")
        await interaction.followup.send("تعذر إصدار الكود — حاول مرة ثانية أو راجع الإدارة.")


@tree.command(name="trial-stats", description="عدد أكواد التجربة الصادرة والنشطة")
async def trial_stats(interaction: discord.Interaction):
    if not _is_home(interaction):
        await interaction.response.send_message("هذا البوت يعمل داخل سيرفر Frok فقط.", ephemeral=True)
        return
    if not _is_owner(interaction):
        await interaction.response.send_message("هذا الأمر غير متاح لك.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE expires_at > now()) AS live,
                       count(*) FILTER (WHERE videos_used >= max_videos) AS exhausted
                FROM frok_trials
                """
            )
        await interaction.followup.send(
            f"الأكواد الصادرة: {row['total']} · النشطة: {row['live']} · المستنفدة: {row['exhausted']}",
            ephemeral=True,
        )
    except Exception:
        log.exception("stats failed")
        await interaction.followup.send("تعذرت قراءة الإحصائيات.", ephemeral=True)


@tree.command(name="collab", description="آخر طلبات التعاون اللي تنتظر المراجعة")
async def collab_cmd(interaction: discord.Interaction):
    if not _is_home(interaction):
        await interaction.response.send_message("هذا البوت يعمل داخل سيرفر Frok فقط.", ephemeral=True)
        return
    if not _is_owner(interaction):
        await interaction.response.send_message("هذا الأمر غير متاح لك.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    status, data = await site_api_json("GET", "/api/collab/list?status=pending&limit=8")
    if status == 401:
        await interaction.followup.send("مفتاح المزامنة غير مطابق — راجع FROK_TRIAL_SYNC_SECRET في Render.", ephemeral=True)
        return
    if status != 200 or not data or not data.get("ok"):
        await interaction.followup.send("تعذر قراءة طلبات التعاون — حاول بعد لحظات.", ephemeral=True)
        return
    apps = data.get("applications") or []
    if not apps:
        await interaction.followup.send("ما فيه طلبات تعاون قيد المراجعة حالياً ✅", ephemeral=True)
        return

    lines = []
    for a in apps[:8]:
        ref = a.get("ref") or "—"
        handle = str(a.get("tiktok_handle") or "")
        tiktok = f"https://www.tiktok.com/@{handle}" if handle else str(a.get("tiktok_url") or "—")
        uname = a.get("discord_username") or a.get("discord_name") or "—"
        lines.append(
            f"**`{ref}`** · {uname} · [@{handle or '—'}]({tiktok})\n"
            f"└ {a.get('content_category_label') or '—'} · متابعين {_fmt_num(a.get('followers'))} · مشاهدات {_fmt_num(a.get('avg_views'))}\n"
            f"└ المشاهدات: {a.get('views_level_label') or '—'} · يسألون عن الجودة: {a.get('quality_questions_label') or '—'}"
        )
    body = "🤝 **طلبات التعاون قيد المراجعة:**\n\n" + "\n\n".join(lines)
    body += "\n\nللقبول: `/collab-review ref:<الرقم> status:accepted` · للرفض: `status:rejected`"
    await interaction.followup.send(body[:1990], ephemeral=True)


@tree.command(name="collab-review", description="قبول أو رفض طلب تعاون")
@app_commands.describe(ref="رقم الطلب مثل CLB-00001", status="القرار")
@app_commands.choices(status=[
    app_commands.Choice(name="قبول", value="accepted"),
    app_commands.Choice(name="رفض", value="rejected"),
    app_commands.Choice(name="إرجاع لقيد المراجعة", value="pending"),
])
async def collab_review_cmd(interaction: discord.Interaction, ref: str, status: app_commands.Choice[str]):
    if not _is_home(interaction):
        await interaction.response.send_message("هذا البوت يعمل داخل سيرفر Frok فقط.", ephemeral=True)
        return
    if not _is_owner(interaction):
        await interaction.response.send_message("هذا الأمر غير متاح لك.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    status_value = str(getattr(status, "value", status) or "").strip().lower()
    code, data = await site_api_json("POST", "/api/collab/review", {"ref": ref, "status": status_value})
    if code == 200 and data and data.get("ok"):
        app = data.get("application") or {}
        labels = {"accepted": "مقبول ✅", "rejected": "مرفوض ❌", "pending": "رجع لقيد المراجعة ⏳"}
        await interaction.followup.send(
            f"تم تحديث الطلب **`{app.get('ref') or ref}`** إلى: {labels.get(status_value, status_value)}\n"
            f"TikTok: @{app.get('tiktok_handle') or '—'} · ديسكورد: {app.get('discord_username') or app.get('discord_name') or '—'}",
            ephemeral=True,
        )
        log.info("collab review %s -> %s by %s", app.get("ref") or ref, status_value, interaction.user.id)
        return
    if code == 404:
        await interaction.followup.send(f"ما لقيت طلب برقم `{ref}` — تأكد من الرقم.", ephemeral=True)
        return
    if code == 401:
        await interaction.followup.send("مفتاح المزامنة غير مطابق — راجع FROK_TRIAL_SYNC_SECRET في Render.", ephemeral=True)
        return
    await interaction.followup.send("تعذر تحديث الطلب — حاول بعد لحظات.", ephemeral=True)


async def leave_foreign_guilds():
    # Defence in depth: even if the invite link is shared accidentally,
    # the bot walks straight out of any server that isn't home.
    for g in list(client.guilds):
        if g.id != HOME_GUILD_ID:
            log.info("leaving foreign guild %s (%s)", g.name, g.id)
            try:
                await g.leave()
            except Exception:
                log.exception("could not leave guild %s", g.id)


async def sync_subscriptions_once():
    """Ask the website to reconcile paid roles, expiries and trial fallback."""
    url = FROK_SITE_API + "/api/cron/subscriptions"
    headers = {}
    if FROK_TRIAL_SYNC_SECRET:
        headers["x-frok-sync-secret"] = FROK_TRIAL_SYNC_SECRET
    try:
        timeout = aiohttp.ClientTimeout(total=75)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    roles = data.get("roles") or {}
                    log.info(
                        "subscription sync: checked=%s expired=%s removed=%s granted=%s failed=%s adopted=%s",
                        data.get("checked"), data.get("expired"), data.get("rolesRemoved"),
                        roles.get("granted"), roles.get("failed"), roles.get("adopted"),
                    )
                    return True
                log.warning("subscription sync failed (%s): %s", resp.status, (await resp.text())[:200])
    except Exception:
        log.exception("subscription sync request failed")
    return False


@tasks.loop(seconds=FROK_SYNC_INTERVAL_SECONDS)
async def subscription_sync_loop():
    await sync_subscriptions_once()


@subscription_sync_loop.before_loop
async def _before_subscription_sync():
    await client.wait_until_ready()


@client.event
async def on_ready():
    await leave_foreign_guilds()
    try:
        # Guild-scoped sync: /trial exists ONLY in the home server, appears instantly.
        tree.copy_global_to(guild=HOME_GUILD)
        await tree.sync(guild=HOME_GUILD)
        log.info("slash commands synced to home guild %s as %s", HOME_GUILD_ID, client.user)
    except Exception:
        log.exception("slash command sync failed")
    try:
        if not subscription_sync_loop.is_running():
            subscription_sync_loop.start()
            log.info("subscription sync loop started (every %ss)", FROK_SYNC_INTERVAL_SECONDS)
    except Exception:
        log.exception("could not start subscription sync loop")


@client.event
async def on_guild_join(guild: discord.Guild):
    if guild.id != HOME_GUILD_ID:
        log.info("joined foreign guild %s (%s) — leaving immediately", guild.name, guild.id)
        try:
            await guild.leave()
        except Exception:
            log.exception("could not leave guild %s", guild.id)


async def health(_):
    return web.Response(text="frok-trial-bot ok")


async def version(_):
    return web.json_response({
        "ok": True,
        "service": "frok-trial-bot",
        "version": BOT_VERSION,
        "commands": ["trial", "trial-stats", "collab", "collab-review"],
        "collab_bridge": bool(FROK_TRIAL_SYNC_SECRET),
    })


async def main():
    # Render free web services need an open port; UptimeRobot pings it every 5 min.
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/version", version)
    app.router.add_post("/api/trial/issue", issue_code_endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("health endpoint on 0.0.0.0:%s", PORT)
    async with client:
        await client.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
