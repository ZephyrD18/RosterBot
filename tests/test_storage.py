import asyncio
import gc
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import discord

from rosterbot import client as client_module, config, posts as posts_module, reminders, roles, scheduling, storage, views


def make_raid(message_id=123, scheduled_at=1_000_000):
    return {
        "signup_message_id": message_id,
        "roster_message_id": None,
        "channel_id": 789,
        "raid_name": "Test raid",
        "date": "1/1/2030",
        "time": "8PM",
        "signups": {},
        "standby": {},
        "scheduled_at": scheduled_at,
        "timezone": "PT",
        "locked": False,
        "group_name": None,
        "reminders_sent": {},
        "reminder_offset": 86400,
        "raid_role_id": None,
        "raid_role_name": config.DEFAULT_RAID_ROLE_NAME,
        "announcement_message_id": None,
        "setup_message": None,
        "notify_role_id": None,
        "notify_role_name": None,
        "meeting_server": None,
    }


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    async def run_reminders(self, now):
        with patch.object(scheduling, "utc_timestamp", return_value=now):
            await reminders.send_due_reminders()

    async def test_fresh_database_omits_removed_features_and_indexes_channel_lookup(self):
        async with aiosqlite.connect(storage.DB_PATH) as db:
            async with db.execute("PRAGMA table_info(signups)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            async with db.execute(
                "EXPLAIN QUERY PLAN SELECT signup_message_id FROM signups "
                "WHERE channel_id = ? ORDER BY signup_message_id DESC LIMIT 1",
                (789,),
            ) as cursor:
                plan = await cursor.fetchall()
            async with db.execute(
                "EXPLAIN QUERY PLAN SELECT signup_message_id FROM signups WHERE scheduled_at <= ?",
                (1_000_000,),
            ) as cursor:
                scheduler_plan = await cursor.fetchall()

        self.assertTrue({"waitlist", "confirmations", "role_restrictions"}.isdisjoint(columns))
        self.assertTrue(any("signups_channel_latest" in row[3] for row in plan))
        self.assertTrue(any("signups_scheduled" in row[3] for row in scheduler_plan))

    async def test_legacy_migration_preserves_saved_and_retired_data(self):
        storage.DB_PATH = str(Path(self.directory.name) / "legacy.db")
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute(
                "CREATE TABLE signups (message_id INTEGER PRIMARY KEY, raid_name TEXT, "
                "date TEXT, time TEXT, signups TEXT, role_restrictions INTEGER, waitlist TEXT)"
            )
            await db.execute(
                "INSERT INTO signups VALUES (123, 'Old raid', '1/1/2030', '8PM', '{}', 1, 'saved legacy data')"
            )
            await db.commit()

        await storage.init_db()
        await storage.init_db()
        raid = await storage.fetch_signup(123)
        self.assertEqual(raid["raid_name"], "Old raid")
        self.assertEqual(raid["standby"], {})
        async with aiosqlite.connect(storage.DB_PATH) as db:
            async with db.execute("SELECT role_restrictions, waitlist FROM signups") as cursor:
                self.assertEqual(await cursor.fetchone(), (1, "saved legacy data"))

    async def test_every_connection_sets_the_busy_timeout(self):
        with patch.object(aiosqlite, "connect", wraps=aiosqlite.connect) as connect:
            async with storage.connect_db():
                pass
        connect.assert_called_once_with(storage.DB_PATH, timeout=5)

    async def test_latest_signup_is_scoped_to_channel(self):
        for message_id in (123, 124, 125):
            raid = make_raid(message_id)
            if message_id == 125:
                raid["channel_id"] = 999
            await storage.insert_raid(raid)

        self.assertEqual((await storage.fetch_latest_signup_for_channel(789))["signup_message_id"], 124)
        self.assertIsNone(await storage.fetch_latest_signup_for_channel(1000))

    async def test_shared_role_candidates_include_legacy_empty_default_names(self):
        for message_id, name in ((123, None), (124, ""), (125, "Different role")):
            raid = make_raid(message_id)
            raid["raid_role_name"] = name
            await storage.insert_raid(raid)

        candidates = await storage.fetch_raids_for_role(10, config.DEFAULT_RAID_ROLE_NAME)
        self.assertEqual({raid["signup_message_id"] for raid in candidates}, {123, 124})

    async def test_distinct_roles_with_same_name_do_not_retain_the_removed_role(self):
        guild = SimpleNamespace(id=1, channels=[])
        role, other_role = [
            SimpleNamespace(
                id=role_id, name="Raid", guild=guild, is_default=lambda: False,
                managed=False, permissions=discord.Permissions.none(),
            )
            for role_id in (10, 11)
        ]
        guild.roles = [role, other_role]
        guild.get_role = lambda role_id: next((role for role in guild.roles if role.id == role_id), None)
        member = SimpleNamespace(id=42, guild=guild, remove_roles=AsyncMock())
        current = make_raid()
        current.update(raid_role_id=10, raid_role_name="Raid")
        other = make_raid(124)
        other.update(raid_role_id=11, raid_role_name="Raid", signups={"MT": {"user_id": 42}})
        await storage.insert_raid(current)
        await storage.insert_raid(other)

        with patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=SimpleNamespace(guild=guild))):
            self.assertIsNone(await roles.remove_raid_role(member, current))

        member.remove_roles.assert_awaited_once_with(role, reason="Left Test raid")

    async def test_scheduler_excludes_distant_and_unscheduled_raids(self):
        now = 1_000_000
        for message_id, timestamp in ((123, now + 90000), (124, None), (125, now + 86400)):
            await storage.insert_raid(make_raid(message_id, timestamp))

        self.assertEqual([raid["signup_message_id"] for raid in await storage.fetch_scheduled_raids(now)], [125])

    async def test_idle_scheduler_avoids_raid_reload_channel_fetch_and_database_writes(self):
        now = 1_000_000
        raid = make_raid(scheduled_at=now + 3600)
        raid["reminder_offset"] = None
        await storage.insert_raid(raid)

        with (
            patch.object(storage, "fetch_signup", new=AsyncMock()) as fetch,
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock()) as channel,
            patch.object(storage, "save_reminder_state", new=AsyncMock()) as save,
        ):
            await self.run_reminders(now)
            await self.run_reminders(now + 60)

        fetch.assert_not_awaited()
        channel.assert_not_awaited()
        save.assert_not_awaited()

    async def test_final_reminder_suppresses_stale_automatic_reminder(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(scheduled_at=now + 240))
        channel = SimpleNamespace(guild=None, send=AsyncMock(return_value=SimpleNamespace(id=1000, delete=AsyncMock())))
        with patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=channel)):
            await self.run_reminders(now)
            await self.run_reminders(now + 60)

        self.assertEqual(channel.send.await_count, 1)
        self.assertIn("starts in 4 minutes", channel.send.await_args.args[0])
        self.assertNotIn(":R>", channel.send.await_args.args[0])
        self.assertTrue((await storage.fetch_signup(123))["reminders_sent"]["five_minute"])
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [1000])

    async def test_delayed_automatic_reminder_uses_actual_discord_timestamp(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(scheduled_at=now + 3600))
        channel = SimpleNamespace(guild=None, send=AsyncMock(return_value=SimpleNamespace(id=1000, delete=AsyncMock())))
        with patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=channel)):
            await self.run_reminders(now)

        content = channel.send.await_args.args[0]
        self.assertIn(f"starts <t:{now + 3600}:R>", content)
        self.assertNotIn("starts in 24 hours", content)

    async def test_snapshot_delay_does_not_send_a_reminder_after_start(self):
        now = 1_000_000
        raid = make_raid(scheduled_at=now + 240)
        await storage.insert_raid(raid)
        with (
            patch.object(scheduling, "utc_timestamp", side_effect=[now, now + 600]),
            patch.object(storage, "fetch_scheduled_raids", new=AsyncMock(return_value=[raid])),
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock()) as channel,
        ):
            await reminders.send_due_reminders()

        channel.assert_not_awaited()
        self.assertEqual((await storage.fetch_signup(123))["reminders_sent"], {})

    async def test_lock_delay_does_not_send_a_reminder_after_start(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(scheduled_at=now + 240))
        lock = client_module.get_raid_lock(123)
        await lock.acquire()
        with (
            patch.object(scheduling, "utc_timestamp", return_value=now) as clock,
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock()) as channel,
        ):
            task = asyncio.create_task(reminders.process_due_raid(123))
            try:
                await asyncio.sleep(0)
                clock.return_value = now + 600
            finally:
                lock.release()
            await task

        channel.assert_not_awaited()
        self.assertEqual((await storage.fetch_signup(123))["reminders_sent"], {})

    async def test_channel_lookup_delay_rechecks_the_reminder_window(self):
        now = 1_000_000
        cases = (
            (123, 240, 600, 0),
            (124, 3600, 3301, 1),
        )
        for message_id, seconds_until, delay, expected_sends in cases:
            with self.subTest(seconds_until=seconds_until, delay=delay):
                await storage.insert_raid(make_raid(message_id, now + seconds_until))
                channel = SimpleNamespace(guild=None, send=AsyncMock(return_value=SimpleNamespace(id=1000, delete=AsyncMock())))
                with patch.object(scheduling, "utc_timestamp", return_value=now) as clock:
                    async def delayed_channel(raid, delay=delay, channel=channel):
                        clock.return_value = now + delay
                        return channel

                    with patch.object(client_module, "fetch_raid_channel", new=delayed_channel):
                        # Only a reminder that misses the start is reported.
                        expected_log = self.assertNoLogs if expected_sends else self.assertLogs
                        with expected_log("rosterbot", level="WARNING") as captured:
                            await reminders.process_due_raid(message_id)
                        if not expected_sends:
                            self.assertIn(config.MISSED_REMINDER_WARNING % message_id, captured.output[0])

                self.assertEqual(channel.send.await_count, expected_sends)
                saved = await storage.fetch_signup(message_id)
                self.assertFalse(saved["reminders_sent"].get("automatic"))
                self.assertEqual(bool(saved["reminders_sent"].get("five_minute")), bool(expected_sends))

    async def test_one_raid_failure_does_not_block_other_reminders(self):
        now = 1_000_000
        for message_id in (123, 124):
            await storage.insert_raid(make_raid(message_id, now + 240))

        with (
            patch.object(reminders, "process_due_raid", new=AsyncMock(side_effect=[RuntimeError("failed"), None])) as process,
            self.assertLogs("rosterbot", level="ERROR"),
        ):
            await self.run_reminders(now)

        self.assertEqual(process.await_count, 2)

    async def test_finishing_raid_cleanup_stops_its_persistent_view(self):
        raid = make_raid()
        await storage.insert_raid(raid)
        view = views.RaidSignupView(raid)
        client_module.bot.add_view(view, message_id=123)
        try:
            await posts_module.finish_raid_cleanup(None, raid)
            self.assertTrue(view.is_finished())
            self.assertNotIn(view, client_module.bot.persistent_views)
        finally:
            view.stop()

    def register_view(self, raid):
        view = views.RaidSignupView(raid)
        client_module.bot.add_view(view, message_id=raid["signup_message_id"])
        self.addCleanup(view.stop)
        return view

    # Role removal fails in the two tests below, so only the pending mark can have stopped the view.
    async def test_delete_command_stops_the_view_when_role_cleanup_has_to_wait(self):
        raid = make_raid()
        await storage.insert_raid(raid)
        view = self.register_view(raid)
        event = SimpleNamespace(channel=object(), guild=object())
        with (
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)),
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=["Discord unavailable"])),
        ):
            deleted, _ = await posts_module.delete_raid_for_command(event, raid)
        self.assertFalse(deleted)
        self.assertTrue(view.is_finished())

    async def test_expired_raid_stops_the_view_when_role_cleanup_has_to_wait(self):
        now = 1_000_000
        raid = make_raid(scheduled_at=now - 7200)
        await storage.insert_raid(raid)
        view = self.register_view(raid)
        channel = SimpleNamespace(guild=object())
        with (
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=channel)),
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)),
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=["Discord unavailable"])),
            self.assertLogs("rosterbot", level="WARNING"),
        ):
            await self.run_reminders(now)
        self.assertIsNotNone(await storage.fetch_signup(123))
        self.assertTrue(view.is_finished())

    async def test_dropping_a_departed_server_raid_stops_its_view(self):
        now = 10_000_000
        raid = make_raid() | {"guild_id": 1}
        await storage.insert_raid(raid)
        view = self.register_view(raid)
        with (
            patch.object(client_module, "bot_left_guild", return_value=True),
            self.assertLogs("rosterbot", level="INFO"),
        ):
            await reminders.defer_raid_cleanup(raid | {"cleanup_failing_since": now - 7 * 24 * 60 * 60}, now)
        self.assertIsNone(await storage.fetch_signup(123))
        self.assertTrue(view.is_finished())

    async def test_automatic_deletion_marks_members_pending_before_role_removal(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(scheduled_at=now - 7200))
        channel = SimpleNamespace(guild=object())

        async def remove_roles(guild, raid):
            saved = await storage.fetch_signup(raid["signup_message_id"])
            self.assertTrue(saved["cleanup_pending"])
            self.assertIsNone(saved["finished_at"])
            self.assertTrue(saved["locked"])
            posts.assert_awaited_once()
            return []

        with (
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=channel)),
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)) as posts,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(side_effect=remove_roles)) as remove,
        ):
            await self.run_reminders(now)

        remove.assert_awaited_once()
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_failed_post_deletion_keeps_roster_and_assigned_roles_for_retry(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(scheduled_at=now - 7200))
        with (
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=object())),
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=False)),
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock()) as remove,
            self.assertLogs("rosterbot", level="WARNING"),
        ):
            await self.run_reminders(now)

        saved = await storage.fetch_signup(123)
        self.assertIsNone(saved["finished_at"])
        self.assertFalse(saved["cleanup_pending"])
        remove.assert_not_awaited()

    async def test_two_hour_boundary_ignores_retired_duration_and_completed_state(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(scheduled_at=now - 7200))
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("ALTER TABLE signups ADD COLUMN duration_minutes INTEGER")
            await db.execute("UPDATE signups SET duration_minutes = 360, finished_at = ?", (now - 60,))
            await db.commit()
        channel = SimpleNamespace(guild=object())
        with (
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=channel)) as fetch,
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)) as posts,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])) as remove,
        ):
            await self.run_reminders(now - 1)
            fetch.assert_not_awaited()
            self.assertIsNotNone(await storage.fetch_signup(123))
            await self.run_reminders(now)
        posts.assert_awaited_once()
        remove.assert_awaited_once()
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_startup_retires_legacy_finished_rosters_through_the_two_hour_path(self):
        now = 1_000_000
        await storage.insert_raid(make_raid(123, scheduled_at=None))
        await storage.insert_raid(make_raid(124, scheduled_at=now - 3600))
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("UPDATE signups SET finished_at = ?", (now - 60,))
            await db.commit()
        await storage.init_db()
        await storage.init_db()
        async with aiosqlite.connect(storage.DB_PATH) as db:
            async with db.execute("SELECT signup_message_id, locked, finished_at, scheduled_at FROM signups") as cursor:
                rows = {row[0]: row[1:] for row in await cursor.fetchall()}
        self.assertEqual(rows, {123: (1, None, now - 60 - 7200), 124: (1, None, now - 60 - 7200)})

        channel = SimpleNamespace(guild=object())
        with (
            patch.object(client_module, "fetch_raid_channel", new=AsyncMock(return_value=channel)),
            patch.object(posts_module, "delete_raid_messages", new=AsyncMock(return_value=True)) as posts,
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])) as remove,
        ):
            await self.run_reminders(now)
        self.assertEqual(posts.await_count, 2)
        self.assertEqual(remove.await_count, 2)
        self.assertIsNone(await storage.fetch_signup(123))
        self.assertIsNone(await storage.fetch_signup(124))


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_restores_views_and_close_cancels_both_owned_workers(self):
        client = client_module.RosterClient(intents=discord.Intents.none())
        scheduler_started = asyncio.Event()
        recovery_started = asyncio.Event()

        async def scheduler():
            scheduler_started.set()
            await asyncio.Event().wait()

        async def recovery():
            recovery_started.set()
            await asyncio.Event().wait()

        with (
            patch.object(storage, "init_db", new=AsyncMock()) as initialize,
            patch.object(storage, "fetch_all_raids", new=AsyncMock(return_value=[make_raid()])),
            patch.object(client_module.tree, "sync", new=AsyncMock()) as sync,
            patch.object(reminders, "reminder_loop", new=scheduler),
            patch.object(reminders, "role_recovery_loop", new=recovery),
            patch.object(discord.Client, "close", new=AsyncMock()) as close,
        ):
            await client.setup_hook()
            await asyncio.wait_for(asyncio.gather(scheduler_started.wait(), recovery_started.wait()), timeout=2)
            tasks = (client.reminder_task, client.role_recovery_task)
            self.assertEqual(len(client.persistent_views), 1)
            self.assertEqual(client.persistent_views[0].signup_message_id, 123)
            await client.close()

        initialize.assert_awaited_once()
        sync.assert_awaited_once()
        close.assert_awaited_once()
        self.assertTrue(all(task.cancelled() for task in tasks))
        self.assertIsNone(client.reminder_task)
        self.assertIsNone(client.role_recovery_task)
        for view in client.persistent_views:
            view.stop()

    async def test_failed_command_sync_does_not_stop_startup(self):
        client = client_module.RosterClient(intents=discord.Intents.none())
        error = discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "Try later")
        with (
            patch.object(storage, "init_db", new=AsyncMock()),
            patch.object(storage, "fetch_all_raids", new=AsyncMock(return_value=[])),
            patch.object(client_module.tree, "sync", new=AsyncMock(side_effect=error)),
            patch.object(reminders, "reminder_loop", new=AsyncMock()),
            patch.object(reminders, "role_recovery_loop", new=AsyncMock()),
            patch.object(discord.Client, "close", new=AsyncMock()),
            self.assertLogs("rosterbot", level="ERROR") as logs,
        ):
            await client.setup_hook()
            started = (client.reminder_task, client.role_recovery_task)
            await client.close()
        self.assertTrue(all(task is not None for task in started))
        self.assertIn("slash commands", logs.output[0])

    async def test_ready_event_does_not_repeat_setup(self):
        with (
            patch.object(storage, "init_db", new=AsyncMock()) as initialize,
            patch.object(client_module, "backfill_raid_guilds", new=AsyncMock()) as backfill,
        ):
            await client_module.on_ready()
            await client_module.on_ready()
        initialize.assert_not_awaited()
        self.assertEqual(backfill.await_count, 2)

    async def test_discord_connection_closes_even_if_scheduler_failed(self):
        client = client_module.RosterClient(intents=discord.Intents.default())

        async def failed_scheduler():
            raise RuntimeError("scheduler failed")

        client.reminder_task = asyncio.create_task(failed_scheduler())
        recovery = asyncio.create_task(asyncio.Event().wait())
        client.role_recovery_task = recovery
        await asyncio.sleep(0)
        with patch.object(discord.Client, "close", new=AsyncMock()) as close:
            with self.assertRaisesRegex(RuntimeError, "scheduler failed"):
                await client.close()

        close.assert_awaited_once()
        self.assertIsNone(client.reminder_task)
        self.assertIsNone(client.role_recovery_task)
        self.assertTrue(recovery.cancelled())

    async def test_failed_role_worker_does_not_leave_reminder_worker_running_on_close(self):
        client = client_module.RosterClient(intents=discord.Intents.default())

        async def failed_recovery():
            raise RuntimeError("role recovery failed")

        reminders = asyncio.create_task(asyncio.Event().wait())
        client.reminder_task = reminders
        client.role_recovery_task = asyncio.create_task(failed_recovery())
        await asyncio.sleep(0)
        with patch.object(discord.Client, "close", new=AsyncMock()) as close:
            with self.assertRaisesRegex(RuntimeError, "role recovery failed"):
                await client.close()
        close.assert_awaited_once()
        self.assertTrue(reminders.cancelled())
        self.assertIsNone(client.reminder_task)
        self.assertIsNone(client.role_recovery_task)

    async def test_active_raid_lock_is_shared_and_unused_locks_are_reclaimed(self):
        lock = client_module.get_raid_lock(123)
        self.assertIs(lock, client_module.get_raid_lock(123))
        await lock.acquire()
        entered = asyncio.Event()

        async def waiter():
            async with client_module.get_raid_lock(123):
                entered.set()

        task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        self.assertFalse(entered.is_set())
        lock.release()
        await task
        del lock
        gc.collect()
        self.assertNotIn(("raid", 123), client_module.locks)


if __name__ == "__main__":
    unittest.main()
