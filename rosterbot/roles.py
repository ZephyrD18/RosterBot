import logging

import discord

from . import client, roster, scheduling, storage
from .config import (
    DEFAULT_RAID_ROLE_NAME,
    DEPARTED_SERVER_RETENTION_SECONDS,
    RETRY_BACKOFF_MAX_SECONDS,
    UNSAFE_RAID_ROLE_PERMISSIONS,
)


logger = logging.getLogger(__name__)


def find_role_by_name(guild: discord.Guild | None, role_name: str | None):
    if guild is None or not role_name:
        return None

    return discord.utils.get(guild.roles, name=role_name)


def raid_role_for_guild(guild: discord.Guild | None, raid: dict):
    if guild is None:
        return None

    role_id = raid.get("raid_role_id")
    if role_id is not None:
        return guild.get_role(int(role_id))

    return find_role_by_name(guild, raid.get("raid_role_name") or DEFAULT_RAID_ROLE_NAME)


async def add_raid_role(member: discord.Member, raid: dict) -> str | None:
    role = raid_role_for_guild(member.guild, raid)
    if role is None:
        if raid.get("raid_role_id") is not None:
            return "The configured raid role was deleted. A manager must pick a new one with `/raidrole`."
        return f"I could not find a Discord role named `{raid.get('raid_role_name') or DEFAULT_RAID_ROLE_NAME}`."

    async with client.get_role_lock(member.id, role.id):
        warning = raid_role_safety_error(role)
        if warning:
            # The retry re-checks safety, so this stays blocked until the role is clean.
            await save_role_update(member.guild.id, member.id, role.id, role.name, "add", f"Signed up for {roster.raid_title(raid)}")
            return warning
        try:
            # Atomic role endpoints are idempotent; cached member roles can be stale.
            await member.add_roles(role, reason=f"Signed up for {roster.raid_title(raid)}")
        except discord.Forbidden:
            await save_role_update(member.guild.id, member.id, role.id, role.name, "add", f"Signed up for {roster.raid_title(raid)}")
            return "I could not assign the raid role. Make sure I have Manage Roles and my bot role is above that role. The update is saved and will retry."
        except discord.HTTPException:
            await save_role_update(member.guild.id, member.id, role.id, role.name, "add", f"Signed up for {roster.raid_title(raid)}")
            return "Discord could not assign the raid role right now. Your signup was saved. The role update will retry automatically."

    return None


async def remove_raid_role(member: discord.Member, raid: dict) -> str | None:
    role = raid_role_for_guild(member.guild, raid)
    if role is None:
        return None

    async with client.get_role_lock(member.id, role.id):
        warning = raid_role_safety_error(role)
        if warning:
            await save_role_update(member.guild.id, member.id, role.id, role.name, "remove", f"Left {roster.raid_title(raid)}")
            return f"I did not remove the raid role. {warning} A server manager must review it manually."
        needed = await member_needs_raid_role(member.guild, member.id, role, excluding=raid["signup_message_id"])
        if needed is True:
            return None
        if needed is None:
            await save_role_update(member.guild.id, member.id, role.id, role.name, "remove", f"Left {roster.raid_title(raid)}")
            return "I kept the raid role because I could not verify another saved roster using that role. Cleanup is saved for retry."

        try:
            await member.remove_roles(role, reason=f"Left {roster.raid_title(raid)}")
        except discord.Forbidden:
            await save_role_update(member.guild.id, member.id, role.id, role.name, "remove", f"Left {roster.raid_title(raid)}")
            return "I could not remove the raid role. Make sure I have Manage Roles and my bot role is above that role. Cleanup is saved and will retry."
        except discord.HTTPException:
            await save_role_update(member.guild.id, member.id, role.id, role.name, "remove", f"Left {roster.raid_title(raid)}")
            return "Discord could not remove the raid role right now. Cleanup is saved and will retry automatically."

    return None


def retry_delay(attempts: int) -> int:
    return min(60 * 2 ** (max(attempts, 1) - 1), RETRY_BACKOFF_MAX_SECONDS)


async def member_needs_raid_role(guild, user_id: int, role, *, excluding: int | None = None) -> bool | None:
    for raid in await storage.fetch_raids_for_role(role.id, role.name):
        if raid["signup_message_id"] == excluding or roster.raid_is_closed(raid):
            continue
        if not roster.user_is_signed_up(raid, user_id):
            continue
        if raid.get("raid_role_id") == role.id:
            return True
        guild_id = raid.get("guild_id")
        if guild_id is None:
            channel = await client.fetch_raid_channel(raid)
            if channel is None:
                return None
            guild_id = getattr(getattr(channel, "guild", None), "id", None)
        if guild_id == guild.id:
            other_role = raid_role_for_guild(guild, raid)
            if other_role is not None and other_role.id == role.id:
                return True
    return False


async def save_role_update(guild_id: int, user_id: int, role_id: int, role_name: str, action: str, reason: str, *, replacement_role_id=None):
    # Callers hold the member/role lock; one durable intent survives roster deletion.
    async with storage.connect_db() as db:
        await db.execute(
            """
            INSERT INTO role_retries (guild_id, user_id, role_id, role_name, action, reason, replacement_role_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (guild_id, user_id, role_id) DO UPDATE SET
                role_name = excluded.role_name, action = excluded.action, reason = excluded.reason,
                replacement_role_id = excluded.replacement_role_id,
                attempts = 0, next_attempt_at = 0, failing_since = NULL
            """,
            (guild_id, user_id, role_id, role_name, action, reason[:512], replacement_role_id),
        )
        await db.commit()


async def queue_role_update(guild_id: int, user_id: int, role_id: int, role_name: str, action: str, reason: str, *, replacement_role_id=None):
    async with client.get_role_lock(user_id, role_id):
        await save_role_update(
            guild_id, user_id, role_id, role_name, action, reason, replacement_role_id=replacement_role_id,
        )


async def queue_role_change(guild, user_id: int, role, old_role, raid: dict):
    await queue_role_update(guild.id, user_id, role.id, role.name, "add", f"Signed up for {roster.raid_title(raid)}")
    if old_role is not None and old_role.id != role.id:
        await queue_role_update(
            guild.id, user_id, old_role.id, old_role.name, "remove", f"Left {roster.raid_title(raid)}",
            replacement_role_id=role.id,
        )


async def retry_pending_role_updates(guild_id: int | None = None, *, due_at: int | None = None) -> list[str]:
    async with storage.connect_db() as db:
        async with db.execute(
            """
            SELECT * FROM role_retries
            WHERE (? IS NULL OR guild_id = ?) AND (? IS NULL OR next_attempt_at <= ?)
            ORDER BY action, role_id
            """,
            (guild_id, guild_id, due_at, due_at),
        ) as cursor:
            pending = [dict(row) for row in await cursor.fetchall()]
    warnings = []
    for update in pending:
        try:
            warning = await retry_role_update(update)
            if warning and warning not in warnings:
                warnings.append(warning)
        except Exception:
            logger.exception("Role retry failed for member %s role %s", update["user_id"], update["role_id"])
            async with client.get_role_lock(update["user_id"], update["role_id"]):
                await defer_role_update(update)
            warning = "One or more role updates remain saved for another attempt."
            if warning not in warnings:
                warnings.append(warning)
    return warnings


async def retry_role_update(update: dict) -> str | None:
    async with client.get_role_lock(update["user_id"], update["role_id"]):
        warning, failed = await apply_role_update(update)
        if failed:
            await defer_role_update(update)
    return warning


async def defer_role_update(update: dict) -> None:
    # Callers hold the member/role lock.
    current_time = scheduling.now()
    key = (update["guild_id"], update["user_id"], update["role_id"])
    async with storage.connect_db() as db:
        async with db.execute(
            "SELECT attempts, failing_since FROM role_retries WHERE guild_id = ? AND user_id = ? AND role_id = ?", key,
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return
        failing_since = row[1] or current_time
        if client.bot_left_guild(update["guild_id"]) and current_time - failing_since >= DEPARTED_SERVER_RETENTION_SECONDS:
            await db.execute("DELETE FROM role_retries WHERE guild_id = ? AND user_id = ? AND role_id = ?", key)
            logger.info("Dropped a saved role update for server %s after a week without access", update["guild_id"])
        else:
            attempts = row[0] + 1
            await db.execute(
                """
                UPDATE role_retries SET attempts = ?, next_attempt_at = ?, failing_since = ?
                WHERE guild_id = ? AND user_id = ? AND role_id = ?
                """,
                (attempts, current_time + retry_delay(attempts), failing_since, *key),
            )
        await db.commit()


async def apply_role_update(update: dict) -> tuple[str | None, bool]:
    """Apply one saved update; return its warning and whether it failed and should back off."""
    guild = client.bot.get_guild(update["guild_id"])
    if guild is None:
        return "Role updates remain saved because I cannot access the server.", True
    async with storage.connect_db() as db:
        key = (update["guild_id"], update["user_id"], update["role_id"])
        async with db.execute(
            "SELECT * FROM role_retries WHERE guild_id = ? AND user_id = ? AND role_id = ?", key,
        ) as cursor:
            current = await cursor.fetchone()
        if current is None:
            return None, False
        update = dict(current)
        role = guild.get_role(update["role_id"])
        if role is not None:
            warning = raid_role_safety_error(role)
            if warning:
                return f"A server manager must review a pending role update. {warning}", True
            needed = await member_needs_raid_role(guild, update["user_id"], role)
            if needed is None:
                return "A role update is waiting until another saved roster can be verified.", False
            replacement_id = update["replacement_role_id"]
            if not needed and replacement_id:
                replacement = guild.get_role(replacement_id)
                replacement_needed = await member_needs_raid_role(guild, update["user_id"], replacement) if replacement else False
                if replacement_needed is None:
                    return "Old role cleanup is waiting until the replacement roster can be verified.", False
                if replacement_needed:
                    async with db.execute(
                        "SELECT next_attempt_at FROM role_retries WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                        (guild.id, update["user_id"], replacement_id),
                    ) as cursor:
                        assignment = await cursor.fetchone()
                    if assignment:
                        # Wait with the assignment instead of building up this update's own backoff.
                        await db.execute(
                            "UPDATE role_retries SET next_attempt_at = ? WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                            (assignment["next_attempt_at"], *key),
                        )
                        await db.commit()
                        return "Old role cleanup is waiting for the replacement role assignment.", False
            try:
                member = await client.fetch_guild_member(guild, update["user_id"])
                if member is not None:
                    action = member.add_roles if needed else member.remove_roles
                    await action(role, reason=update["reason"])
            except discord.HTTPException:
                return "Discord could not complete a saved role update; it will retry automatically.", True
        await db.execute(
            "DELETE FROM role_retries WHERE guild_id = ? AND user_id = ? AND role_id = ?", key,
        )
        await db.commit()
    return None, False


def raid_role_safety_error(role: discord.Role) -> str | None:
    if role.is_default() or role.managed:
        return "Choose a regular server role for raid signups."
    if role.permissions.value & UNSAFE_RAID_ROLE_PERMISSIONS.value:
        return "Raid signup roles cannot grant moderation, administration, or server management permissions."
    for channel in getattr(role.guild, "channels", ()):
        allowed, _ = channel.overwrites_for(role).pair()
        if allowed.value & UNSAFE_RAID_ROLE_PERMISSIONS.value:
            return "Raid signup roles cannot grant channel-specific moderation or management permissions."
    return None


async def remove_raid_role_from_player(
    guild: discord.Guild | None,
    raid: dict,
    player: dict,
) -> str | None:
    try:
        member = await client.fetch_guild_member(guild, player.get("user_id"))
    except discord.HTTPException:
        logger.exception("Could not fetch guild member %s for raid role removal", player.get("user_id"))
        role = raid_role_for_guild(guild, raid)
        if role is not None and player.get("user_id"):
            await queue_role_update(guild.id, player["user_id"], role.id, role.name, "remove", f"Left {roster.raid_title(raid)}")
        return "I could not check a saved player's server membership, so their raid role may still need removal. Cleanup is saved and will retry."
    if member is None:
        return None

    return await remove_raid_role(member, raid)


async def remove_all_raid_roles(guild: discord.Guild | None, raid: dict) -> list[str]:
    warnings = []
    for player in raid["signups"].values():
        warning = await remove_raid_role_from_player(guild, raid, player)
        if warning and warning not in warnings:
            warnings.append(warning)
    return warnings
