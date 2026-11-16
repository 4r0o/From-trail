# Frok Trial Bot
# Issues 14-day / 5-video trial codes for Frok via a Discord slash command.
# LOCKED DOWN: works only inside the home guild; /trial is owner-only.
# Runs as a free Render *web service* (tiny HTTP health endpoint + UptimeRobot keep-alive).
# Storage lives on Neon Postgres (same table the website reads).
import os
import re
import sys
import secrets
import asyncio
import logging

import asyncpg
import discord
from discord import app_commands
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("frok-trial-bot")

DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PORT = int(os.environ.get("PORT", "8080"))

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
        pool = await get_pool()
        code = gen_code()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO frok_trials (code, expires_at, max_videos, ticket, source)
                VALUES ($1, now() + interval '14 days', 5, $2, 'discord')
                RETURNING expires_at
                """,
                code,
                f"{getattr(interaction.channel, 'id', 0)}/{interaction.user.id}",
            )
        expires = row["expires_at"].strftime("%Y-%m-%d")
        msg = (
            f"أهلاً {interaction.user.mention} — كود تجربتك جاهز:\n"
            f"**`{code}`**\n\n"
            f"الصقه في موقع Frok تحت خانة «كود التجربة» (frok.dev)\n"
            f"• 5 فيديوهات كاملة الجودة — نفس نسخة التفعيل\n"
            f"• صالح حتى **{expires}** (14 يوم)\n"
            f"• بدون بطاقة وبدون إنشاء حساب\n\n"
            f"خلصت الـ5 أو انتهى الوقت؟ التفعيل الكامل من https://buyfrok.vercel.app"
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


async def main():
    # Render free web services need an open port; UptimeRobot pings it every 5 min.
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("health endpoint on 0.0.0.0:%s", PORT)
    async with client:
        await client.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
