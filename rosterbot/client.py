import asyncio
import logging
from weakref import WeakValueDictionary

import discord
from discord import app_commands

from . import storage


logger = logging.getLogger(__name__)


class RosterClient(discord.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.reminder_task: asyncio.Task | None = None
        self.role_recovery_task: asyncio.Task | None = None

    async def setup_hook(self):
        # Startup needs the higher layers, so it imports them here instead of at module level.
        from . import reminders, views

        await storage.init_db()
        for raid in await storage.fetch_all_raids():
            self.add_view(views.RaidSignupView(raid), message_id=raid["signup_message_id"])
        try:
            await tree.sync()
        except discord.HTTPException:
            logger.exception("Could not sync slash commands; previously registered commands remain available")
        self.reminder_task = asyncio.create_task(reminders.reminder_loop(), name="raid-reminders")
        self.role_recovery_task = asyncio.create_task(reminders.role_recovery_loop(), name="raid-role-recovery")

    async def close(self):
        tasks = [task for task in (self.reminder_task, self.role_recovery_task) if task is not None]
        try:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    raise result
        finally:
            self.reminder_task = None
            self.role_recovery_task = None
            await super().close()


intents = discord.Intents(guilds=True)
bot = RosterClient(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(bot)
locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()


def get_lock(key: tuple) -> asyncio.Lock:
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock


def get_raid_lock(signup_message_id: int) -> asyncio.Lock:
    return get_lock(("raid", signup_message_id))


def get_role_lock(user_id: int, role_id: int) -> asyncio.Lock:
    return get_lock(("role", user_id, role_id))


def bot_left_guild(guild_id: int | None) -> bool:
    # The guild cache only proves membership while the Gateway session is ready.
    return bool(guild_id) and bot.is_ready() and bot.get_guild(guild_id) is None


async def fetch_raid_channel(raid: dict, *, raise_not_found: bool = False):
    if not raid.get("channel_id"):
        return None
    channel = bot.get_channel(raid["channel_id"])
    if channel is None:
        if bot_left_guild(raid.get("guild_id")):
            return None
        try:
            channel = await bot.fetch_channel(raid["channel_id"])
        except discord.NotFound:
            if raise_not_found:
                raise
            return None
        except discord.HTTPException:
            return None

    guild = getattr(channel, "guild", None)
    if guild is not None and not raid.get("guild_id"):
        await storage.save_raid_guild(raid["signup_message_id"], guild.id)
        raid["guild_id"] = guild.id
    return channel


async def fetch_guild_member(guild: discord.Guild | None, user_id: int | None) -> discord.Member | None:
    if guild is None or not user_id:
        return None

    member = guild.get_member(int(user_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(user_id))
        except discord.NotFound:
            return None

    return member


def stop_raid_views(signup_message_id: int):
    # Only the roster's signup view is persistent.
    for view in bot.persistent_views:
        if getattr(view, "signup_message_id", None) == signup_message_id:
            view.stop()


async def backfill_raid_guilds():
    updates = []
    for message_id, channel_id in await storage.raids_missing_guild():
        channel = bot.get_channel(channel_id)
        guild = getattr(channel, "guild", None)
        if guild is not None:
            updates.append((message_id, guild.id))
    if updates:
        await storage.save_raid_guilds(updates)


@bot.event
async def on_ready():
    await backfill_raid_guilds()
    logger.info("Bot ready! Logged in as %s", bot.user)
