import asyncio
import logging

import aiosqlite
import discord

from . import client, posts, roles, roster, scheduling, storage
from .config import (
    DEPARTED_SERVER_RETENTION_SECONDS,
    FIVE_MINUTE_REMINDER_SECONDS,
    MISSED_REMINDER_WARNING,
    RAID_CLEANUP_SECONDS,
)


logger = logging.getLogger(__name__)


class ReminderDeliveryError(Exception):
    def __init__(self, leftover_ids: list[int]):
        super().__init__("The reminder could not be delivered")
        self.leftover_ids = leftover_ids


async def send_reminder(channel, raid: dict, kind: str, *, deadline: int | None = None) -> list[discord.Message]:
    signed = list(raid["signups"].values())
    batches = roster.reminder_batches(raid, kind, scheduling.now())
    sent = []
    for index, standby_players in enumerate(batches):
        current_time = scheduling.now()
        if deadline is not None and current_time >= deadline:
            logger.warning(MISSED_REMINDER_WARNING, raid["signup_message_id"])
            raise ReminderDeliveryError(await posts.delete_created_messages(sent, f"missed {kind} reminder"))
        first = index == 0
        try:
            sent.append(await channel.send(
                roster.reminder_text(raid, kind, current_time, standby_players=standby_players, include_signed_players=first),
                allowed_mentions=roster.mentions_for([*signed, *standby_players] if first else standby_players),
            ))
        except posts.REQUEST_ERRORS as error:
            logger.exception("Could not send %s reminder for %s", kind, raid["signup_message_id"])
            raise ReminderDeliveryError(await posts.delete_created_messages(sent, f"failed {kind} reminder")) from error
    return sent


def reminder_work_due(raid: dict, now: int) -> bool:
    scheduled_at = raid.get("scheduled_at")
    if roster.raid_is_closed(raid) or (scheduled_at is not None and now >= scheduled_at + RAID_CLEANUP_SECONDS):
        return now >= (raid.get("cleanup_retry_at") or 0)
    if scheduled_at is None:
        return False
    if now >= scheduled_at:
        return bool(raid.get("start_reminder_message_ids"))
    if now >= scheduled_at - FIVE_MINUTE_REMINDER_SECONDS:
        return not raid["reminders_sent"].get("five_minute")

    offset = raid.get("reminder_offset")
    if offset is None:
        return scheduling.choose_reminder_offset(scheduled_at, current_time=now) is not None
    return not raid["reminders_sent"].get("automatic") and now >= scheduled_at - offset


async def send_due_reminders():
    current_time = scheduling.now()
    snapshots = await storage.fetch_scheduled_raids(current_time)
    future_starts = [raid["scheduled_at"] for raid in snapshots
                     if raid.get("scheduled_at") is not None and raid["scheduled_at"] > current_time]
    # Reminders have deadlines; cleanup and start-time deletions can wait behind them.
    snapshots.sort(key=lambda raid: (
        roster.raid_is_closed(raid) or (raid.get("scheduled_at") or 0) <= current_time,
        raid.get("scheduled_at") or 0,
    ))
    for snapshot in snapshots:
        try:
            current_time = scheduling.now()
            if reminder_work_due(snapshot, current_time):
                await process_due_raid(snapshot["signup_message_id"])
        except Exception:
            logger.exception("Reminder processing failed for %s", snapshot["signup_message_id"])
    return min(future_starts, default=None)


async def process_due_raid(signup_message_id: int):
    async with client.get_raid_lock(signup_message_id):
        raid = await storage.fetch_signup(signup_message_id)
        if not raid:
            return

        current_time = scheduling.now()
        if roster.raid_is_closed(raid):
            channel = await client.fetch_raid_channel(raid)
            guild = getattr(channel, "guild", None)
            if guild is None and raid.get("guild_id"):
                guild = client.bot.get_guild(raid["guild_id"])
            deleted, warnings = await posts.finish_raid_cleanup(guild, raid)
            for warning in warnings:
                logger.warning("Post-raid cleanup for %s: %s", signup_message_id, warning)
            if deleted:
                logger.info("Completed post-raid cleanup for %s", signup_message_id)
            else:
                await defer_raid_cleanup(raid, current_time)
            return

        scheduled_at = raid.get("scheduled_at")
        if scheduled_at is None:
            return
        if current_time >= scheduled_at + RAID_CLEANUP_SECONDS:
            try:
                channel = await client.fetch_raid_channel(raid, raise_not_found=True)
            except discord.NotFound:
                channel = None
            else:
                if channel is None or not await posts.delete_raid_messages(channel, raid):
                    logger.warning("Could not delete all posts for expired raid %s; cleanup will retry", signup_message_id)
                    await defer_raid_cleanup(raid, current_time)
                    return
            await storage.mark_raid_cleanup_pending(raid)
            client.stop_raid_views(raid["signup_message_id"])
            guild = getattr(channel, "guild", None)
            if guild is None and raid.get("guild_id"):
                guild = client.bot.get_guild(raid["guild_id"])
            deleted, warnings = await posts.finish_raid_cleanup(guild, raid)
            for warning in warnings:
                logger.warning("Post-raid cleanup for %s: %s", signup_message_id, warning)
            if deleted:
                logger.info("Deleted expired raid %s", signup_message_id)
            else:
                await defer_raid_cleanup(raid, current_time)
            return

        if current_time >= scheduled_at:
            if raid.get("start_reminder_message_ids"):
                channel = await client.fetch_raid_channel(raid)
                await posts.delete_start_reminders(channel, raid)
            return

        reminder_offset = raid.get("reminder_offset")
        if reminder_offset is None:
            reminder_offset = scheduling.choose_reminder_offset(scheduled_at, current_time=current_time)
        if raid.get("reminder_offset") != reminder_offset:
            raid["reminder_offset"] = reminder_offset
            await storage.save_reminder_state(raid)

        if not reminder_work_due(raid, current_time):
            return

        channel = await client.fetch_raid_channel(raid)
        if channel is None:
            logger.warning("Reminder cannot access channel for %s", signup_message_id)
            return

        # Lock contention and Discord requests can cross a reminder deadline.
        current_time = scheduling.now()
        if current_time >= scheduled_at:
            logger.warning(MISSED_REMINDER_WARNING, signup_message_id)
            return

        five_minute_due = (
            not raid["reminders_sent"].get("five_minute")
            and current_time >= scheduled_at - FIVE_MINUTE_REMINDER_SECONDS
        )
        if five_minute_due:
            if raid.get("start_reminder_message_ids") and not await posts.delete_start_reminders(channel, raid):
                return
            try:
                created_messages = await send_reminder(channel, raid, "start", deadline=scheduled_at)
            except ReminderDeliveryError as error:
                raid["start_reminder_message_ids"] = error.leftover_ids
                raid["reminders_sent"]["five_minute"] = False
                await storage.save_reminder_state(raid)
                return
            raid.setdefault("start_reminder_message_ids", []).extend(message.id for message in created_messages)
            raid["reminders_sent"]["five_minute"] = True
            try:
                await storage.save_reminder_state(raid)
            except aiosqlite.Error:
                await posts.delete_created_messages(created_messages, "start reminder save failure")
                raise
            if scheduling.now() >= scheduled_at:
                await posts.delete_start_reminders(channel, raid)
            return

        if current_time >= scheduled_at - FIVE_MINUTE_REMINDER_SECONDS:
            return

        if not reminder_offset or raid["reminders_sent"].get("automatic"):
            return

        if current_time < scheduled_at - reminder_offset:
            return

        try:
            created_messages = await send_reminder(channel, raid, "early")
        except ReminderDeliveryError as error:
            if error.leftover_ids:
                logger.warning(
                    "Could not remove partial reminder messages %s in channel %s for raid %s; delete them by hand",
                    error.leftover_ids, raid["channel_id"], signup_message_id,
                )
            return

        raid["reminders_sent"]["automatic"] = True
        try:
            await storage.save_reminder_state(raid)
        except aiosqlite.Error:
            await posts.delete_created_messages(created_messages, "early reminder save failure")
            raise


async def defer_raid_cleanup(raid: dict, now: int) -> None:
    failing_since = raid.get("cleanup_failing_since") or now
    if client.bot_left_guild(raid.get("guild_id")) and now - failing_since >= DEPARTED_SERVER_RETENTION_SECONDS:
        await storage.delete_raid_row(raid["signup_message_id"])
        client.stop_raid_views(raid["signup_message_id"])
        logger.info("Removed raid %s after a week without access to server %s", raid["signup_message_id"], raid["guild_id"])
        return
    attempts = raid.get("cleanup_attempts", 0) + 1
    retry_at = now + roles.retry_delay(attempts)
    await storage.save_cleanup_retry(raid["signup_message_id"], attempts, retry_at, failing_since)
    raid.update(cleanup_attempts=attempts, cleanup_retry_at=retry_at, cleanup_failing_since=failing_since)
    logger.info("Cleanup attempt %s for raid %s failed; retrying in %s minutes", attempts, raid["signup_message_id"],
                roles.retry_delay(attempts) // 60)


async def role_recovery_loop():
    await client.bot.wait_until_ready()
    while not client.bot.is_closed():
        try:
            for warning in await roles.retry_pending_role_updates(due_at=scheduling.now()):
                logger.warning("Role recovery: %s", warning)
        except Exception:
            logger.exception("Role recovery check failed")
        await asyncio.sleep(60)


async def reminder_loop():
    await client.bot.wait_until_ready()
    while not client.bot.is_closed():
        delay = 60
        try:
            next_start = await send_due_reminders()
            if next_start is not None:
                delay = max(0.05, min(60, next_start - scheduling.utc_timestamp()))
        except Exception:
            logger.exception("Reminder check failed")
        await asyncio.sleep(delay)
