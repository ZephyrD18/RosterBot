import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from rosterbot import client, config, posts as posts_module, reminders, roles, scheduling, storage
from test_bot import sample_raid


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()
        self.raid = sample_raid()
        self.raid["raid_role_id"] = 10
        self.raid["signups"] = {"MT": {"user_id": 42, "needs_mount": True}}
        await storage.insert_raid(self.raid)
        self.event = SimpleNamespace(channel=object(), guild=object())

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    async def test_failed_role_cleanup_survives_restart_and_retries_without_redeleting_posts(self):
        with (
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)) as posts,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=["Discord unavailable"])),
        ):
            deleted, warnings = await posts_module.delete_raid_for_command(self.event, self.raid)
        self.assertFalse(deleted)
        self.assertIn("retry automatically", warnings[-1])
        posts.assert_awaited_once()
        saved = await storage.fetch_signup(123)
        self.assertTrue(saved["cleanup_pending"])
        self.assertTrue(saved["locked"])
        self.assertEqual(saved["signups"]["MT"]["user_id"], 42)

        await storage.init_db()
        channel = SimpleNamespace(guild=object())
        with (
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=channel)),
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock()) as posts,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])),
            patch.object(scheduling, "utc_timestamp", return_value=1_000_000),
        ):
            await reminders.send_due_reminders()
        posts.assert_not_awaited()
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_missing_server_does_not_discard_pending_role_cleanup(self):
        await storage.mark_raid_cleanup_pending(self.raid)
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock()) as remove:
            deleted, warnings = await posts_module.finish_raid_cleanup(None, self.raid)
        self.assertFalse(deleted)
        self.assertIn("remains saved", warnings[0])
        self.assertIsNotNone(await storage.fetch_signup(123))
        remove.assert_not_awaited()

    async def test_pending_cleanup_uses_saved_server_when_channel_is_inaccessible(self):
        await storage.mark_raid_cleanup_pending(self.raid)
        with (
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=None)),
            patch.object(client.bot, "get_guild", return_value=self.event.guild) as get_guild,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])) as remove,
            patch.object(scheduling, "utc_timestamp", return_value=1_000_000),
        ):
            await reminders.process_due_raid(123)
        get_guild.assert_called_once_with(1)
        remove.assert_awaited_once()
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_deleted_channel_does_not_prevent_expired_raid_role_cleanup(self):
        response = SimpleNamespace(status=404, reason="Not Found")
        with (
            patch.object(client.bot, "get_channel", return_value=None),
            patch.object(client.bot, "fetch_channel", new=AsyncMock(side_effect=discord.NotFound(response, "Deleted"))),
            patch.object(client.bot, "get_guild", return_value=self.event.guild),
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock()) as posts,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])) as remove,
            patch.object(scheduling, "utc_timestamp", return_value=self.raid["scheduled_at"] + 7200),
        ):
            await reminders.process_due_raid(123)
        posts.assert_not_awaited()
        remove.assert_awaited_once()
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_forbidden_channel_keeps_active_roster_and_roles_for_retry(self):
        response = SimpleNamespace(status=403, reason="Forbidden")
        with (
            patch.object(client.bot, "get_channel", return_value=None),
            patch.object(client.bot, "fetch_channel", new=AsyncMock(side_effect=discord.Forbidden(response, "Cannot access"))),
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock()) as remove,
            patch.object(scheduling, "utc_timestamp", return_value=self.raid["scheduled_at"] + 7200),
            self.assertLogs("rosterbot", level="WARNING"),
        ):
            await reminders.process_due_raid(123)
        remove.assert_not_awaited()
        saved = await storage.fetch_signup(123)
        self.assertFalse(saved["cleanup_pending"])
        self.assertIsNone(saved["finished_at"])
        self.assertEqual(saved["signups"]["MT"]["user_id"], 42)

    async def test_inaccessible_expired_raid_waits_for_its_backoff(self):
        response = SimpleNamespace(status=403, reason="Forbidden")
        fetch = AsyncMock(side_effect=discord.Forbidden(response, "Cannot access"))
        expired = self.raid["scheduled_at"] + 7200
        with (
            patch.object(client.bot, "get_channel", return_value=None),
            patch.object(client.bot, "fetch_channel", new=fetch),
            patch.object(scheduling, "utc_timestamp") as clock,
            self.assertLogs("rosterbot", level="WARNING"),
        ):
            for at in (expired, expired + 59, expired + 60):
                clock.return_value = at
                await reminders.send_due_reminders()
        self.assertEqual(fetch.await_count, 2)
        saved = await storage.fetch_signup(123)
        self.assertEqual(
            (saved["cleanup_attempts"], saved["cleanup_retry_at"], saved["cleanup_failing_since"]),
            (2, expired + 180, expired),
        )

    async def test_failed_pending_cleanup_waits_but_deletion_command_retries_now(self):
        await storage.mark_raid_cleanup_pending(self.raid)
        with (
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=None)),
            patch.object(client.bot, "get_guild", return_value=self.event.guild),
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=["Discord unavailable"])) as remove,
            patch.object(scheduling, "utc_timestamp") as clock,
            self.assertLogs("rosterbot", level="WARNING"),
        ):
            for at in (1_000_000, 1_000_030):
                clock.return_value = at
                await reminders.send_due_reminders()
        remove.assert_awaited_once()
        self.assertEqual((await storage.fetch_signup(123))["cleanup_retry_at"], 1_000_060)
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])):
            deleted, _ = await posts_module.delete_raid_for_command(self.event, self.raid)
        self.assertTrue(deleted)
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_departed_server_raid_skips_discord_and_retires_after_a_week(self):
        week = 7 * 24 * 60 * 60
        expired = self.raid["scheduled_at"] + 7200
        fetch = AsyncMock()
        with (
            patch.object(client.bot, "is_ready", return_value=True),
            patch.object(client.bot, "get_guild", return_value=None),
            patch.object(client.bot, "get_channel", return_value=None),
            patch.object(client.bot, "fetch_channel", new=fetch),
            patch.object(scheduling, "utc_timestamp") as clock,
            self.assertLogs("rosterbot", level="INFO") as logs,
        ):
            for at in (expired, expired + week - 1000):
                clock.return_value = at
                await reminders.send_due_reminders()
            self.assertIsNotNone(await storage.fetch_signup(123))
            clock.return_value = expired + week + 1000
            await reminders.send_due_reminders()
        fetch.assert_not_awaited()
        self.assertIsNone(await storage.fetch_signup(123))
        self.assertTrue(any("server 1" in line for line in logs.output))

    async def test_legacy_server_backfill_preserves_saved_server_ids(self):
        legacy = self.raid | {"signup_message_id": 124, "guild_id": None}
        await storage.insert_raid(legacy)
        channel = SimpleNamespace(guild=SimpleNamespace(id=2))
        with patch.object(client.bot, "get_channel", return_value=channel):
            await client.backfill_raid_guilds()
            await client.backfill_raid_guilds()
        self.assertEqual((await storage.fetch_signup(123))["guild_id"], 1)
        self.assertEqual((await storage.fetch_signup(124))["guild_id"], 2)

    async def test_fetching_uncached_legacy_channel_saves_server_for_later_cleanup(self):
        legacy = self.raid | {"signup_message_id": 124, "guild_id": None}
        await storage.insert_raid(legacy)
        channel = SimpleNamespace(guild=SimpleNamespace(id=2))
        with (
            patch.object(client.bot, "get_channel", return_value=None),
            patch.object(client.bot, "fetch_channel", new=AsyncMock(return_value=channel)),
        ):
            self.assertIs(await client.fetch_raid_channel(legacy), channel)
        self.assertEqual((await storage.fetch_signup(124))["guild_id"], 2)
        self.assertEqual(legacy["guild_id"], 2)

    async def test_pending_rows_are_hidden_from_active_rosters_but_due_even_without_schedule(self):
        await storage.mark_raid_cleanup_pending(self.raid)
        other = sample_raid() | {"signup_message_id": 124, "scheduled_at": None, "raid_role_id": 10}
        await storage.insert_raid(other)
        await storage.mark_raid_cleanup_pending(other)

        self.assertIsNone(await storage.fetch_latest_signup_for_channel(789))
        self.assertEqual(await storage.fetch_all_raids(), [])
        self.assertEqual(await storage.fetch_raids_for_role(10, config.DEFAULT_RAID_ROLE_NAME), [])
        self.assertEqual({raid["signup_message_id"] for raid in await storage.fetch_scheduled_raids(0)}, {123, 124})
        self.assertTrue(reminders.reminder_work_due(await storage.fetch_signup(124), 0))

    async def test_stale_roster_save_cannot_erase_pending_cleanup_members(self):
        stale = await storage.fetch_signup(123)
        await storage.mark_raid_cleanup_pending(self.raid)
        stale["signups"] = {}
        stale["locked"] = False
        with self.assertRaisesRegex(ValueError, "awaiting role cleanup"):
            await storage.save_raid_state(stale)
        saved = await storage.fetch_signup(123)
        self.assertTrue(saved["cleanup_pending"])
        self.assertTrue(saved["locked"])
        self.assertEqual(saved["signups"]["MT"]["user_id"], 42)

    async def test_concurrent_deletions_release_last_shared_role(self):
        other = sample_raid() | {"signup_message_id": 124, "raid_role_id": 10, "signups": self.raid["signups"]}
        await storage.insert_raid(other)
        role = SimpleNamespace(
            id=10, name=config.DEFAULT_RAID_ROLE_NAME, is_default=lambda: False,
            managed=False, permissions=discord.Permissions.none(),
        )
        member = SimpleNamespace(id=42, remove_roles=AsyncMock())
        guild = SimpleNamespace(id=1, get_role=lambda _: role, get_member=lambda _: member)
        role.guild = guild
        member.guild = guild
        event = SimpleNamespace(guild=guild, channel=object())
        with patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)):
            results = await asyncio.gather(
                posts_module.delete_raid_for_command(event, self.raid),
                posts_module.delete_raid_for_command(event, other),
            )

        self.assertEqual(results, [(True, []), (True, [])])
        self.assertGreaterEqual(member.remove_roles.await_count, 1)
        self.assertIs(member.remove_roles.await_args.args[0], role)
        self.assertIsNone(await storage.fetch_signup(123))
        self.assertIsNone(await storage.fetch_signup(124))
