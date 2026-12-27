import asyncio
import logging

import aiohttp
import aiosqlite
import discord

from . import client, roles, roster, scheduling, storage, views
from .config import DEFAULT_NOTIFY_ROLE_NAME, DEFAULT_RAID_ROLE_NAME, DEFAULT_TIMEZONE_NAME, ROSTER_REFRESH_WARNING


logger = logging.getLogger(__name__)

# What a Discord request raises when it fails; discord.py does not wrap every network error.
REQUEST_ERRORS = (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError)


async def delete_created_messages(messages: list[discord.Message], reason: str) -> list[int]:
    leftover_ids = []
    for message in reversed(messages):
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except REQUEST_ERRORS:
            logger.exception("Could not roll back message %s after %s", message.id, reason)
            leftover_ids.insert(0, message.id)
    return leftover_ids


async def repair_raid_announcement(channel, raid: dict) -> list[str]:
    announcement_id = raid.get("announcement_message_id")
    if not announcement_id:
        return []
    jump_url = roster.raid_link(raid, getattr(getattr(channel, "guild", None), "id", None))
    if not jump_url:
        return ["I could not identify the server to update the announcement link."]
    prefix = f"<@&{raid['notify_role_id']}> " if raid.get("notify_role_id") else ""
    text = raid.get("setup_message") or roster.default_setup_message(raid["raid_name"])
    content = f"{prefix}{text}\n\nRole signup: {jump_url}"
    try:
        await channel.get_partial_message(announcement_id).edit(
            content=content, allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.NotFound:
        try:
            message = await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("Could not recreate announcement for %s", raid["signup_message_id"])
            return ["The roster is saved, but I could not recreate its missing announcement."]
        raid["announcement_message_id"] = message.id
        try:
            await storage.save_raid_state(raid)
        except (aiosqlite.Error, ValueError):
            raid["announcement_message_id"] = announcement_id
            await delete_created_messages([message], "announcement repair save failure")
            logger.exception("Could not save repaired announcement for %s", raid["signup_message_id"])
            return ["The roster is saved, but I could not save its replacement announcement."]
    except discord.HTTPException:
        logger.exception("Could not update announcement for %s", raid["signup_message_id"])
        return ["The roster is saved, but I could not update its announcement link."]
    return []


REPAIR_POST_WARNING = "I could not repair the roster post. Check my channel permissions."


async def repair_raid_messages(channel, raid: dict, *, repost: bool = False) -> list[str]:
    if not repost:
        try:
            refreshed = await views.update_raid_messages(channel, raid, raise_errors=True)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception("Could not update signup message %s", raid["signup_message_id"])
            return [REPAIR_POST_WARNING]
        else:
            warnings = [] if refreshed else [ROSTER_REFRESH_WARNING]
            warnings.extend(await repair_raid_announcement(channel, raid))
            return warnings

    old_id = raid["signup_message_id"]
    try:
        message = await channel.send(embed=roster.roster_embed(raid))
    except discord.HTTPException:
        if repost:
            raise
        logger.exception("Could not recreate signup message %s", old_id)
        return [REPAIR_POST_WARNING]
    async with client.get_raid_lock(message.id):
        try:
            if not await storage.move_raid(old_id, message.id):
                raise ValueError("This roster was deleted or is awaiting cleanup.")
        except (aiosqlite.Error, ValueError):
            await delete_created_messages([message], "roster repair save failure")
            raise
        client.stop_raid_views(old_id)
        raid["signup_message_id"] = message.id
        warnings = [] if await views.update_raid_messages(channel, raid) else [ROSTER_REFRESH_WARNING]
        warnings.extend(await repair_raid_announcement(channel, raid))
        if repost:
            try:
                await channel.get_partial_message(old_id).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                warnings.append(
                    f"The new roster is saved, but I could not delete the old post (message ID `{old_id}`). "
                    "Delete it by hand."
                )
    return warnings


async def delete_raid_messages(channel, raid: dict):
    if channel is None:
        return False

    deleted = True
    for message_id in (
        raid.get("announcement_message_id"),
        raid["signup_message_id"],
        raid.get("roster_message_id"),
        *raid.get("start_reminder_message_ids", []),
    ):
        if not message_id:
            continue
        try:
            message = channel.get_partial_message(message_id)
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception("Could not delete raid message %s", message_id)
            deleted = False

    return deleted


async def delete_start_reminders(channel, raid: dict) -> bool:
    message_ids = raid.get("start_reminder_message_ids", [])
    if not message_ids:
        return True
    if channel is None:
        return False
    remaining = []
    for message_id in message_ids:
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception("Could not delete start reminder %s", message_id)
            remaining.append(message_id)
    if remaining != message_ids:
        raid["start_reminder_message_ids"] = remaining
        await storage.save_reminder_state(raid)
    return not remaining


async def finish_raid_cleanup(guild, raid: dict) -> tuple[bool, list[str]]:
    if guild is None and any(player.get("user_id") for player in raid["signups"].values()):
        return False, ["I could not access the server. Role cleanup remains saved for another attempt."]
    warnings = await roles.remove_all_raid_roles(guild, raid)
    if warnings:
        return False, [*warnings, "The posts were deleted. Role cleanup is saved and will retry automatically."]
    await storage.delete_raid_row(raid["signup_message_id"])
    client.stop_raid_views(raid["signup_message_id"])
    return True, []


async def delete_raid_for_command(interaction: discord.Interaction, raid: dict) -> tuple[bool, list[str]]:
    async with client.get_raid_lock(raid["signup_message_id"]):
        current_raid = await storage.fetch_signup(raid["signup_message_id"])
        if not current_raid:
            return False, ["That roster was deleted or moved; run the command again."]

        if not roster.raid_is_closed(current_raid):
            if not await delete_raid_messages(interaction.channel, current_raid):
                return False, ["I could not delete every bot post, so the saved roster was kept for another attempt."]
            await storage.mark_raid_cleanup_pending(current_raid)
            client.stop_raid_views(current_raid["signup_message_id"])
        return await finish_raid_cleanup(interaction.guild, current_raid)


async def create_raid(
    interaction: discord.Interaction,
    raid_name: str,
    date: str,
    time: str,
    *,
    group_name: str | None = None,
    setup_message: str | None = None,
    notify_role: discord.Role | None = None,
    send_announcement: bool = False,
    meeting_server: str | None = None,
):
    if interaction.channel is None or interaction.guild is None:
        await interaction.followup.send("This command needs to be used in a server channel.", ephemeral=True)
        return

    announcement_role = None
    if send_announcement:
        announcement_role = notify_role or roles.find_role_by_name(interaction.guild, DEFAULT_NOTIFY_ROLE_NAME)
        if announcement_role is not None:
            if announcement_role.is_default():
                await interaction.followup.send("Choose a notification role other than @everyone.", ephemeral=True)
                return
            if not announcement_role.mentionable and not interaction.permissions.mention_everyone:
                await interaction.followup.send(
                    "That notification role is not mentionable. Choose a mentionable role or ask a manager with Mention Everyone permission.",
                    ephemeral=True,
                )
                return

    try:
        raid_name = roster.clean_short_text(raid_name, "Raid name", 100)
        group_name = roster.clean_short_text(group_name, "Group name", 50)
        meeting_server = roster.clean_short_text(meeting_server, "Meeting server", 100)
        if raid_name is None:
            raise ValueError("Raid name cannot be blank.")
        scheduled_at = scheduling.parse_future_raid_time(date, time)
    except ValueError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
        return

    raid = {
        "signup_message_id": 0,
        "roster_message_id": None,
        "channel_id": interaction.channel_id,
        "guild_id": interaction.guild.id,
        "raid_name": raid_name,
        "date": date,
        "time": time,
        "signups": {},
        "standby": {},
        "scheduled_at": scheduled_at,
        "timezone": DEFAULT_TIMEZONE_NAME,
        "locked": False,
        "group_name": group_name,
        "reminders_sent": {},
        "reminder_offset": scheduling.choose_reminder_offset(scheduled_at),
        "raid_role_id": None,
        "raid_role_name": DEFAULT_RAID_ROLE_NAME,
        "announcement_message_id": None,
        "setup_message": roster.clean_setup_message(setup_message),
        "notify_role_id": notify_role.id if notify_role else None,
        "notify_role_name": notify_role.name if notify_role else None,
        "meeting_server": meeting_server,
        "ready_check_started_at": None,
    }

    existing_role = roles.find_role_by_name(interaction.guild, DEFAULT_RAID_ROLE_NAME)
    if existing_role:
        raid["raid_role_id"] = existing_role.id

    setup_warnings = []
    try:
        signup_message = await interaction.channel.send(embed=roster.roster_embed(raid))
        raid["signup_message_id"] = signup_message.id
    except discord.HTTPException as exc:
        logger.error(
            "Could not create signup message",
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        await interaction.followup.send(
            "I could not create the signup post. Check my View Channel, Send Messages, and Embed Links permissions.",
            ephemeral=True,
        )
        return

    # Keep setup saves from overwriting commands or reminders that see the new row.
    async with client.get_raid_lock(signup_message.id):
        try:
            await storage.insert_raid(raid)
        except aiosqlite.Error as exc:
            await delete_created_messages([signup_message], "database failure")
            logger.error(
                "Could not save new raid %s",
                raid["signup_message_id"],
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            await interaction.followup.send("The raid signup could not be saved. Please try again.", ephemeral=True)
            return

        if send_announcement:
            announcement_text = raid.get("setup_message") or roster.default_setup_message(raid["raid_name"])
            announcement_prefix = ""
            allowed_mentions = discord.AllowedMentions.none()

            if announcement_role is not None:
                raid["notify_role_id"] = announcement_role.id
                raid["notify_role_name"] = announcement_role.name
                announcement_prefix = f"{announcement_role.mention} "
                allowed_mentions = discord.AllowedMentions(
                    everyone=False,
                    users=False,
                    roles=[announcement_role],
                    replied_user=False,
                )
                if not announcement_role.mentionable and not interaction.app_permissions.mention_everyone:
                    setup_warnings.append(
                        f"I do not have Mention Everyone in this channel, so `{announcement_role.name}` "
                        "will not be pinged."
                    )
            else:
                setup_warnings.append(f"I could not find a role named `{DEFAULT_NOTIFY_ROLE_NAME}` to ping.")

            try:
                announcement_message = await interaction.channel.send(
                    f"{announcement_prefix}{announcement_text}\n\nRole signup: {signup_message.jump_url}",
                    allowed_mentions=allowed_mentions,
                )
                raid["announcement_message_id"] = announcement_message.id
                await storage.save_raid_state(raid)
            except discord.HTTPException as exc:
                logger.error(
                    "Could not create announcement message for %s",
                    raid["signup_message_id"],
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
                setup_warnings.append("The signup was saved, but I could not send the announcement message.")
            except aiosqlite.Error as exc:
                await delete_created_messages([announcement_message], "announcement database update failed")
                raid["announcement_message_id"] = None
                logger.error(
                    "Could not save announcement message for %s",
                    raid["signup_message_id"],
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
                setup_warnings.append("The signup was saved, but I could not save the announcement message.")

        try:
            await signup_message.edit(embed=roster.roster_embed(raid), view=views.RaidSignupView(raid))
        except discord.HTTPException:
            logger.exception("Could not activate signup buttons for %s", raid["signup_message_id"])
            setup_warnings.append("I created the signup but could not activate its buttons.")

    response = f"Raid signup created. The roster deletes itself two hours after the raid starts. Signup message ID: `{raid['signup_message_id']}`"
    if setup_warnings:
        response += "\n" + "\n".join(f"- {warning}" for warning in setup_warnings)
    await interaction.followup.send(response, ephemeral=True)
