import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import discord

from rosterbot import client, commands, posts, reminders, roles, scheduling, storage, views
from test_bot import sample_raid
from test_interactions import interaction


class RoleRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()
        self.guild = SimpleNamespace(id=1, channels=[], roles=[])
        self.role = self.make_role(10, "Raid")
        self.guild.roles = [self.role]
        self.guild.get_role = lambda role_id: next((r for r in self.guild.roles if r.id == role_id), None)
        self.member = SimpleNamespace(id=42, guild=self.guild, add_roles=AsyncMock(), remove_roles=AsyncMock())
        self.guild.get_member = lambda user_id: self.member if user_id == 42 else None
        self.raid = sample_raid() | {
            "raid_role_id": 10, "raid_role_name": "Raid",
            "signups": {"MT": {"user_id": 42, "mention": "<@42>", "needs_mount": False}},
        }
        await storage.insert_raid(self.raid)

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    def make_role(self, role_id, name, **permissions):
        return discord.Role(guild=self.guild, state=None, data={
            "id": str(role_id), "name": name, "position": 1,
            "permissions": str(discord.Permissions(**permissions).value),
        })

    def http_error(self):
        return discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "Retry later")

    async def pending(self):
        async with aiosqlite.connect(storage.DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM role_retries ORDER BY role_id") as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def retry(self):
        with patch.object(client.bot, "get_guild", return_value=self.guild):
            return await roles.retry_pending_role_updates()

    async def test_failed_assignment_survives_restart_and_retries(self):
        self.member.add_roles.side_effect = self.http_error()
        warning = await roles.add_raid_role(self.member, self.raid)
        self.assertIn("retry", warning)
        self.assertEqual((await self.pending())[0]["action"], "add")
        await storage.init_db()
        self.member.add_roles.side_effect = None
        self.assertEqual(await self.retry(), [])
        self.assertEqual(self.member.add_roles.await_count, 2)
        self.assertEqual(await self.pending(), [])

    async def test_failed_resignation_cleanup_retries_after_saved_membership_is_gone(self):
        self.raid["signups"] = {}
        await storage.save_raid_state(self.raid)
        self.member.remove_roles.side_effect = self.http_error()
        self.assertIn("saved", await roles.remove_raid_role(self.member, self.raid))
        self.member.remove_roles.side_effect = None
        await self.retry()
        self.assertEqual(self.member.remove_roles.await_count, 2)
        self.assertEqual(await self.pending(), [])

    async def test_pending_remove_cannot_strip_a_rejoined_member(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "remove", "Left raid")
        await self.retry()
        self.member.remove_roles.assert_not_awaited()
        self.member.add_roles.assert_awaited_once_with(self.role, reason="Left raid")
        self.assertEqual(await self.pending(), [])

    async def test_retry_rechecks_membership_after_waiting_for_role_lock(self):
        self.raid["signups"] = {}
        await storage.save_raid_state(self.raid)
        await roles.queue_role_update(1, 42, 10, "Raid", "remove", "Left raid")
        lock = client.get_role_lock(42, 10)
        await lock.acquire()
        task = asyncio.create_task(roles.retry_role_update({"guild_id": 1, "user_id": 42, "role_id": 10}))
        try:
            with patch.object(client.bot, "get_guild", return_value=self.guild):
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.raid["signups"] = {"MT": {"user_id": 42}}
                await storage.save_raid_state(self.raid)
                lock.release()
                await task
        finally:
            if lock.locked():
                lock.release()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.member.remove_roles.assert_not_awaited()
        self.member.add_roles.assert_awaited_once()
        self.assertEqual(await self.pending(), [])

    async def test_stale_assignment_reconciles_to_removal_after_raid_is_deleted(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        await storage.delete_raid_row(123)
        await self.retry()
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_awaited_once()
        self.assertEqual(await self.pending(), [])

    async def test_missing_server_keeps_pending_updates(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        with patch.object(client.bot, "get_guild", return_value=None):
            warnings = await roles.retry_pending_role_updates()
        self.assertIn("cannot access", warnings[0])
        self.assertEqual(len(await self.pending()), 1)

    async def test_deleted_role_cannot_redirect_to_same_named_replacement(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        self.guild.roles = [self.make_role(11, "Raid")]
        await self.retry()
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()
        self.assertEqual(await self.pending(), [])

    async def test_pending_privileged_role_requires_manager_review(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "remove", "Left raid")
        self.role._permissions = discord.Permissions(manage_roles=True).value
        warnings = await self.retry()
        self.assertIn("manager", warnings[0])
        self.member.remove_roles.assert_not_awaited()
        self.assertEqual(len(await self.pending()), 1)

    async def test_membership_lookup_failure_is_saved_for_cleanup_retry(self):
        with (
            patch.object(client, "fetch_guild_member", new=AsyncMock(side_effect=self.http_error())),
            self.assertLogs("rosterbot", level="ERROR"),
        ):
            warning = await roles.remove_raid_role_from_player(self.guild, self.raid, {"user_id": 42})
        self.assertIn("saved", warning)
        self.assertEqual((await self.pending())[0]["action"], "remove")

    async def test_member_who_left_server_does_not_keep_queue_entry(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "remove", "Left raid")
        with patch.object(client, "fetch_guild_member", new=AsyncMock(return_value=None)):
            await self.retry()
        self.assertEqual(await self.pending(), [])

    async def test_old_role_waits_until_replacement_assignment_succeeds(self):
        replacement = self.make_role(11, "New Raid")
        self.guild.roles.append(replacement)
        self.raid.update(raid_role_id=11, raid_role_name="New Raid")
        await storage.save_raid_state(self.raid)
        await roles.queue_role_change(self.guild, 42, replacement, self.role, self.raid)
        self.member.add_roles.side_effect = self.http_error()
        await self.retry()
        self.member.remove_roles.assert_not_awaited()
        self.assertEqual(len(await self.pending()), 2)
        self.member.add_roles.side_effect = None
        await self.retry()
        self.member.remove_roles.assert_awaited_once_with(self.role, reason="Left Recollection EX")
        self.assertEqual(await self.pending(), [])

    async def test_role_change_lookup_failure_keeps_both_role_ids(self):
        event, old_role = interaction()
        replacement = discord.Role(guild=event.guild, state=None, data={
            "id": "11", "name": "New Raid", "position": 1, "permissions": "0",
        })
        event.guild.roles.append(replacement)
        with (
            patch.object(client, "fetch_guild_member", new=AsyncMock(side_effect=self.http_error())),
            patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)),
            self.assertLogs("rosterbot", level="ERROR"),
        ):
            await commands.raidrole.callback(event, replacement)
        pending = await self.pending()
        self.assertEqual([(row["role_id"], row["action"]) for row in pending], [(10, "remove"), (11, "add")])
        self.assertEqual(pending[0]["replacement_role_id"], replacement.id)

    async def test_replacement_wait_uses_current_membership_after_another_raid_leaves(self):
        replacement = self.make_role(11, "New Raid")
        self.guild.roles.append(replacement)
        self.raid.update(raid_role_id=11, raid_role_name="New Raid")
        await storage.save_raid_state(self.raid)
        await roles.queue_role_change(self.guild, 42, replacement, self.role, self.raid)
        await roles.queue_role_update(1, 42, 11, "New Raid", "remove", "Another raid ended")
        await self.retry()
        self.member.remove_roles.assert_not_awaited()
        self.member.add_roles.assert_awaited_once_with(replacement, reason="Another raid ended")
        await self.retry()
        self.member.remove_roles.assert_awaited_once_with(self.role, reason="Left Recollection EX")
        self.assertEqual(await self.pending(), [])

    async def retry_due(self, at, *, guild=None, ready=False):
        with (
            patch.object(client.bot, "get_guild", return_value=guild),
            patch.object(client.bot, "is_ready", return_value=ready),
            patch.object(scheduling, "utc_timestamp", return_value=at),
        ):
            return await roles.retry_pending_role_updates(due_at=at)

    def test_retry_delay_doubles_up_to_six_hours(self):
        self.assertEqual([roles.retry_delay(attempts) for attempts in (1, 2, 3)], [60, 120, 240])
        self.assertEqual(roles.retry_delay(50), 6 * 60 * 60)

    async def test_failing_background_retry_waits_for_its_backoff(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        self.member.add_roles.side_effect = self.http_error()
        await self.retry_due(1_000_000, guild=self.guild)
        self.assertEqual((await self.pending())[0]["next_attempt_at"], 1_000_060)
        await self.retry_due(1_000_059, guild=self.guild)
        self.assertEqual(self.member.add_roles.await_count, 1)
        await self.retry_due(1_000_060, guild=self.guild)
        self.assertEqual(self.member.add_roles.await_count, 2)
        saved = (await self.pending())[0]
        self.assertEqual((saved["attempts"], saved["next_attempt_at"], saved["failing_since"]), (2, 1_000_180, 1_000_000))

    async def test_manual_retry_ignores_backoff(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        self.member.add_roles.side_effect = self.http_error()
        await self.retry_due(1_000_000, guild=self.guild)
        self.member.add_roles.side_effect = None
        self.assertEqual(await self.retry(), [])
        self.assertEqual(self.member.add_roles.await_count, 2)
        self.assertEqual(await self.pending(), [])

    async def test_new_failure_restarts_backoff(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        self.member.add_roles.side_effect = self.http_error()
        await self.retry_due(1_000_000, guild=self.guild)
        await roles.queue_role_update(1, 42, 10, "Raid", "remove", "Left raid")
        saved = (await self.pending())[0]
        self.assertEqual((saved["attempts"], saved["next_attempt_at"], saved["failing_since"]), (0, 0, None))

    async def test_departed_server_updates_expire_after_a_week_without_access(self):
        week = 7 * 24 * 60 * 60
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        warnings = await self.retry_due(1_000_000, ready=True)
        self.assertIn("cannot access", warnings[0])
        await self.retry_due(1_000_000 + week - 1000, ready=True)
        self.assertEqual(len(await self.pending()), 1)
        with self.assertLogs("rosterbot", level="INFO") as logs:
            await self.retry_due(1_000_000 + week + 1000, ready=True)
        self.assertEqual(await self.pending(), [])
        self.assertIn("server 1", logs.output[0])

    async def test_existing_queue_gains_backoff_columns_without_losing_updates(self):
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("DROP TABLE role_retries")
            await db.execute(
                """
                CREATE TABLE role_retries (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
                    role_name TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
                    replacement_role_id INTEGER, PRIMARY KEY (guild_id, user_id, role_id)
                )
                """
            )
            await db.execute("INSERT INTO role_retries VALUES (1, 42, 10, 'Raid', 'add', 'Joined raid', NULL)")
            await db.commit()
        await storage.init_db()
        saved = await self.pending()
        self.assertEqual(len(saved), 1)
        self.assertEqual((saved[0]["action"], saved[0]["attempts"], saved[0]["next_attempt_at"]), ("add", 0, 0))

    async def test_background_loop_retries_only_due_updates(self):
        with (
            patch.object(client.bot, "wait_until_ready", new=AsyncMock()),
            patch.object(client.bot, "is_closed", side_effect=[False, True]),
            patch.object(roles, "retry_pending_role_updates", new=AsyncMock(return_value=[])) as retry,
            patch.object(scheduling, "utc_timestamp", return_value=1_000_000),
            patch.object(asyncio, "sleep", new=AsyncMock()),
        ):
            await reminders.role_recovery_loop()
        retry.assert_awaited_once_with(due_at=1_000_000)

    async def test_disconnected_bot_never_expires_saved_updates(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        for at in (1_000_000, 1_000_000 + 30 * 24 * 60 * 60):
            await self.retry_due(at, ready=False)
        self.assertEqual(len(await self.pending()), 1)

    async def test_blocked_assignment_is_saved_and_applied_once_the_role_is_clean(self):
        self.role._permissions = discord.Permissions(manage_roles=True).value
        self.assertIn("cannot grant", await roles.add_raid_role(self.member, self.raid))
        self.assertEqual([(row["role_id"], row["action"]) for row in await self.pending()], [(10, "add")])
        self.assertIn("manager", (await self.retry())[0])
        self.member.add_roles.assert_not_awaited()
        self.role._permissions = 0
        self.assertEqual(await self.retry(), [])
        self.member.add_roles.assert_awaited_once()
        self.assertEqual(await self.pending(), [])

    async def test_unverified_roster_wait_does_not_add_backoff(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "add", "Joined raid")
        with patch.object(roles, "member_needs_raid_role", new=AsyncMock(return_value=None)):
            warnings = await self.retry_due(1_000_000, guild=self.guild)
        self.assertIn("waiting", warnings[0])
        saved = (await self.pending())[0]
        self.assertEqual((saved["attempts"], saved["next_attempt_at"], saved["failing_since"]), (0, 0, None))

    async def test_unverified_replacement_wait_does_not_add_backoff(self):
        await roles.queue_role_update(1, 42, 10, "Raid", "remove", "Left raid", replacement_role_id=11)
        self.guild.roles.append(self.make_role(11, "New Raid"))
        with patch.object(roles, "member_needs_raid_role", new=AsyncMock(side_effect=[False, None])):
            warnings = await self.retry_due(1_000_000, guild=self.guild)
        self.assertIn("waiting", warnings[0])
        saved = (await self.pending())[0]
        self.assertEqual((saved["attempts"], saved["next_attempt_at"]), (0, 0))

    async def test_old_role_wait_follows_the_replacement_retry_time(self):
        replacement = self.make_role(11, "New Raid")
        self.guild.roles.append(replacement)
        self.raid.update(raid_role_id=11, raid_role_name="New Raid")
        await storage.save_raid_state(self.raid)
        await roles.queue_role_change(self.guild, 42, replacement, self.role, self.raid)
        self.member.add_roles.side_effect = self.http_error()
        await self.retry_due(1_000_000, guild=self.guild)
        old, new = await self.pending()
        self.assertEqual((old["attempts"], old["next_attempt_at"]), (0, 1_000_060))
        self.assertEqual((new["attempts"], new["next_attempt_at"]), (1, 1_000_060))
        self.member.add_roles.side_effect = None
        self.assertEqual(await self.retry_due(1_000_060, guild=self.guild), [])
        self.member.remove_roles.assert_awaited_once()
        self.assertEqual(await self.pending(), [])

    async def test_deleted_configured_role_asks_a_manager_to_pick_one(self):
        self.guild.roles = []
        warning = await roles.add_raid_role(self.member, self.raid)
        self.assertIn("was deleted", warning)
        self.assertIn("/raidrole", warning)
        self.assertNotIn("could not find", warning)

    async def test_repair_command_requires_manager_permissions(self):
        event, _ = interaction()
        event.permissions = discord.Permissions.none()
        with patch.object(posts, "repair_raid_messages", new=AsyncMock()) as repair:
            await commands.repairraid.callback(event)
        repair.assert_not_awaited()
        self.assertIn("Manage Messages", event.followup.send.await_args.args[0])
