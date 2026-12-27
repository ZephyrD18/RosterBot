import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import aiosqlite
import discord

from rosterbot import client, commands, config, posts, reminders, roles, roster, scheduling, storage
from test_interactions import interaction
from test_storage import make_raid


def player(user_id, roles=None):
    result = {
        "user_id": user_id, "display_name": "Player", "mention": f"<@{user_id}>",
        "job": None, "needs_mount": None, "ready_status": None,
    }
    if roles is not None:
        result["roles"] = roles
    return result


KINDS = ("early", "start", "manual")


class ReminderMessage:
    def __init__(self, message_id, *, error=None):
        self.id = message_id
        self.error = error
        self.deleted = False
        self.delete_attempts = 0

    async def delete(self):
        self.delete_attempts += 1
        if self.error:
            raise self.error
        self.deleted = True


class ReminderChannel:
    def __init__(self):
        self.guild = SimpleNamespace(id=1)
        self.messages = {}
        self.sent = []

    def get_partial_message(self, message_id):
        return self.messages.setdefault(message_id, ReminderMessage(message_id))

    async def send(self, content=None, **kwargs):
        message = ReminderMessage(1000 + len(self.sent))
        self.messages[message.id] = message
        self.sent.append((content, kwargs, message))
        return message


class StartReminderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()
        self.channel = ReminderChannel()
        self.now = 1_000_000

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    def raid(self, *, scheduled_at=None):
        return make_raid(scheduled_at=self.now + 300 if scheduled_at is None else scheduled_at) | {
            "guild_id": 1, "start_reminder_message_ids": [],
        }

    def fill_except(self, raid, open_slots):
        raid["signups"] = {
            role_key: player(101 + index)
            for index, (role_key, *_) in enumerate(config.ROLES)
            if role_key not in open_slots
        }

    async def process(self, at):
        with (
            patch.object(scheduling, "utc_timestamp", return_value=at),
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=self.channel)),
        ):
            await reminders.process_due_raid(123)

    def test_open_slot_pings_every_standby_player_once_whatever_their_roles(self):
        raid = self.raid()
        self.fill_except(raid, {"MT"})
        raid["standby"] = {"42": player(42, ["Tank", "Melee DPS"]), "43": player(43, ["Healer"]),
                           "44": player(44, ["Range DPS"]), "102": player(102, ["Tank"])}  # 102 is signed (OT)
        standby = roster.standby_to_ping(raid)
        self.assertEqual([p["user_id"] for p in standby], [42, 43, 44])
        for kind in KINDS:
            with self.subTest(kind=kind):
                text = roster.reminder_text(raid, kind, self.now, standby_players=standby, include_signed_players=True)
                for user_id in (42, 43, 44, 102):
                    self.assertEqual(text.count(f"<@{user_id}>"), 1)
                self.assertIn("Open: Main Tank", text)
        ids = [u.id for u in roster.mentions_for([*raid["signups"].values(), *standby]).users]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue({42, 43, 44, 102} <= set(ids))

    async def test_full_or_locked_roster_sends_only_signed_pings(self):
        for state in ("full", "locked"):
            raid = self.raid()
            self.fill_except(raid, set() if state == "full" else {"MT"})
            raid["locked"] = state == "locked"
            raid["standby"] = {"42": player(42, ["Tank"])}
            signed = [p["user_id"] for p in raid["signups"].values()]
            for kind in KINDS:
                with self.subTest(state=state, kind=kind):
                    channel = ReminderChannel()
                    with patch.object(scheduling, "utc_timestamp", return_value=self.now):
                        await reminders.send_reminder(channel, raid, kind)
                    [(content, kwargs, _)] = channel.sent
                    self.assertNotIn("<@42>", content)
                    self.assertNotIn("Choose a role and job", content)
                    for user_id in signed:
                        self.assertIn(f"<@{user_id}>", content)
                    self.assertEqual([u.id for u in kwargs["allowed_mentions"].users], signed)

    async def test_early_reminder_pings_standby_and_shows_countdown_once(self):
        raid = self.raid(scheduled_at=self.now + 86400)
        self.fill_except(raid, {"R2"})
        raid["standby"] = {"42": player(42, ["Tank"])}
        await storage.insert_raid(raid)
        await self.process(self.now)
        [(content, kwargs, _)] = self.channel.sent
        self.assertEqual(content.count("<@42>"), 1)
        self.assertIn("Open: Ranged 2", content)
        self.assertIn("https://discord.com/channels/1/789/123", content)
        self.assertEqual(content.count(":R>"), 1)
        self.assertIn(42, [u.id for u in kwargs["allowed_mentions"].users])
        self.assertTrue((await storage.fetch_signup(123))["reminders_sent"]["automatic"])

    async def test_early_reminder_for_empty_roster_lists_open_slots(self):
        await storage.insert_raid(self.raid(scheduled_at=self.now + 86400))
        await self.process(self.now)
        [(content, _, _)] = self.channel.sent
        self.assertIn("Ping: No one is signed up yet.", content)
        self.assertIn("Open: Main Tank, Off Tank", content)

    async def test_early_reminder_send_failure_is_retried_without_marking_sent(self):
        raid = self.raid(scheduled_at=self.now + 86400)
        self.fill_except(raid, {"MT"})
        raid["standby"] = {"42": player(42, ["Tank"])}
        await storage.insert_raid(raid)
        denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
        with (
            patch.object(self.channel, "send", new=AsyncMock(side_effect=denied)),
            self.assertLogs("rosterbot", level="ERROR"),
        ):
            await self.process(self.now)
        self.assertFalse((await storage.fetch_signup(123))["reminders_sent"].get("automatic"))

        await self.process(self.now)
        [(content, _, _)] = self.channel.sent
        self.assertEqual(content.count("<@42>"), 1)
        self.assertTrue((await storage.fetch_signup(123))["reminders_sent"]["automatic"])

    async def test_five_minute_send_saves_message_ids_for_start_cleanup(self):
        raid = self.raid()
        raid["standby"] = {"42": player(42, ["Tank", "Melee DPS"])}
        await storage.insert_raid(raid)
        await self.process(self.now)
        saved = await storage.fetch_signup(123)
        self.assertEqual(saved["start_reminder_message_ids"], [1000])
        self.assertTrue(saved["reminders_sent"]["five_minute"])
        self.assertEqual(self.channel.sent[0][0].count("<@42>"), 1)
        self.assertNotIn("No one is signed up yet", self.channel.sent[0][0])

    async def test_start_deletes_saved_final_reminder_without_reposting_or_removing_roles(self):
        raid = self.raid(scheduled_at=self.now)
        raid["start_reminder_message_ids"] = [1000]
        raid["reminders_sent"] = {"five_minute": True}
        await storage.insert_raid(raid)
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock()) as remove:
            await self.process(self.now)
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertEqual(self.channel.sent, [])
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [])
        remove.assert_not_awaited()

    async def test_start_reminder_cleanup_treats_404_as_done_but_retries_403(self):
        raid = self.raid()
        raid["start_reminder_message_ids"] = [1000, 1001]
        await storage.insert_raid(raid)
        self.channel.messages[1000] = ReminderMessage(
            1000, error=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Gone"),
        )
        self.channel.messages[1001] = ReminderMessage(
            1001, error=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied"),
        )
        with self.assertLogs("rosterbot", level="ERROR"):
            self.assertFalse(await posts.delete_start_reminders(self.channel, raid))
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [1001])
        self.channel.messages[1001].error = None
        self.assertTrue(await posts.delete_start_reminders(self.channel, raid))
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [])

    async def test_network_error_during_post_deletion_is_handled_like_an_http_error(self):
        raid = self.raid()
        raid["start_reminder_message_ids"] = [1000]
        await storage.insert_raid(raid)
        self.channel.messages[1000] = ReminderMessage(1000, error=aiohttp.ServerDisconnectedError())
        for delete in (posts.delete_start_reminders, posts.delete_raid_messages):
            with self.subTest(delete=delete.__name__), self.assertLogs("rosterbot", level="ERROR"):
                self.assertFalse(await delete(self.channel, raid))
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [1000])

    async def test_restart_after_start_removes_old_message_without_a_duplicate_ping(self):
        raid = self.raid(scheduled_at=self.now - 90)
        raid["start_reminder_message_ids"] = [1000]
        raid["reminders_sent"] = {"five_minute": True}
        await storage.insert_raid(raid)
        await storage.init_db()
        await self.process(self.now)
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertEqual(self.channel.sent, [])
        self.assertIsNotNone(await storage.fetch_signup(123))

    async def test_legacy_offer_posts_migrate_to_valid_deduplicated_start_cleanup_ids(self):
        raid = self.raid(scheduled_at=self.now)
        raid["start_reminder_message_ids"] = [1000, 1000, False, "1001", -1]
        await storage.insert_raid(raid)
        async with aiosqlite.connect(storage.DB_PATH) as db:
            async with db.execute("PRAGMA table_info(signups)") as cursor:
                self.assertNotIn("standby_offers", {row[1] for row in await cursor.fetchall()})
            await db.execute("ALTER TABLE signups ADD COLUMN standby_offers TEXT NOT NULL DEFAULT '{}'")
            await db.execute(
                "UPDATE signups SET standby_offers = ? WHERE signup_message_id = 123",
                ('{"MT":{"message_id":1000},"OT":{"message_id":1001},'
                 '"H1":{"message_id":true},"H2":{"message_id":-2},'
                 '"M1":{"message_id":"1002"},"M2":[],"R1":7,'
                 '"R2":{"message_id":9223372036854775808}}',),
            )
            await db.commit()
        await storage.init_db()
        await storage.init_db()
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [1000, 1001])
        async with aiosqlite.connect(storage.DB_PATH) as db:
            async with db.execute("SELECT standby_offers FROM signups WHERE signup_message_id = 123") as cursor:
                self.assertEqual((await cursor.fetchone())[0], "{}")
        await self.process(self.now)
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertTrue(self.channel.messages[1001].deleted)

    async def test_two_hour_boundary_deletes_posts_then_cleans_roles(self):
        raid = self.raid(scheduled_at=self.now)
        raid["signups"] = {"MT": player(42)}
        raid["announcement_message_id"] = 456
        await storage.insert_raid(raid)
        await self.process(self.now + 7199)
        self.assertEqual(self.channel.messages, {})
        self.assertIsNotNone(await storage.fetch_signup(123))

        async def clean_roles(guild, snapshot):
            saved = await storage.fetch_signup(123)
            self.assertTrue(saved["cleanup_pending"])
            self.assertEqual(saved["signups"]["MT"]["user_id"], 42)
            self.assertTrue(self.channel.messages[123].deleted)
            self.assertTrue(self.channel.messages[456].deleted)
            return []

        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock(side_effect=clean_roles)):
            await self.process(self.now + 7200)
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_failed_roles_after_two_hour_post_deletion_remain_durable(self):
        raid = self.raid(scheduled_at=self.now)
        raid["signups"] = {"MT": player(42)}
        await storage.insert_raid(raid)
        with (
            patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=["Saved role failure"])),
            self.assertLogs("rosterbot", level="WARNING"),
        ):
            await self.process(self.now + 7200)
        saved = await storage.fetch_signup(123)
        self.assertTrue(saved["cleanup_pending"])
        self.assertEqual(saved["signups"]["MT"]["user_id"], 42)
        self.assertTrue(self.channel.messages[123].deleted)
        await storage.init_db()
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])):
            await self.process(self.now + 7260)
        self.assertIsNone(await storage.fetch_signup(123))

    async def test_explicit_deletion_also_removes_tracked_final_reminder(self):
        raid = self.raid()
        raid["start_reminder_message_ids"] = [1000]
        await storage.insert_raid(raid)
        event = SimpleNamespace(channel=self.channel, guild=self.channel.guild)
        deleted, warnings = await posts.delete_raid_for_command(event, raid)
        self.assertTrue(deleted)
        self.assertEqual(warnings, [])
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertTrue(self.channel.messages[123].deleted)
        self.assertIsNone(await storage.fetch_signup(123))

    async def send_large_standby_list(self, scheduled_at):
        raid = self.raid(scheduled_at=scheduled_at)
        self.fill_except(raid, {"MT"})
        ids = list(range(10000, 10125))
        raid["standby"] = {str(user_id): player(user_id, ["Tank"]) for user_id in ids}
        await storage.insert_raid(raid)
        await self.process(self.now)
        self.assertGreater(len(self.channel.sent), 1)
        text = "\n".join(content for content, _, _ in self.channel.sent)
        for user_id in ids:
            self.assertEqual(text.count(f"<@{user_id}>"), 1)
        for signed in raid["signups"].values():
            self.assertEqual(text.count(f"<@{signed['user_id']}>"), 1)
        for content, kwargs, _ in self.channel.sent:
            self.assertLessEqual(len(content), 2000)
            self.assertLessEqual(len(kwargs["allowed_mentions"].users), 100)
            self.assertFalse(kwargs["allowed_mentions"].everyone)
            self.assertFalse(kwargs["allowed_mentions"].roles)
        return await storage.fetch_signup(123)

    async def test_large_standby_list_is_split_without_dropped_pings(self):
        saved = await self.send_large_standby_list(self.now + 300)
        self.assertEqual(saved["start_reminder_message_ids"], [message.id for _, _, message in self.channel.sent])

    async def test_large_standby_list_splits_early_reminder_without_dropped_pings(self):
        saved = await self.send_large_standby_list(self.now + 86400)
        self.assertEqual(saved["start_reminder_message_ids"], [])
        self.assertTrue(saved["reminders_sent"]["automatic"])

    async def test_partial_batch_failure_rolls_back_posts_and_retries_all_players(self):
        raid = self.raid()
        ids = list(range(10000, 10125))
        raid["standby"] = {str(user_id): player(user_id, ["Tank"]) for user_id in ids}
        await storage.insert_raid(raid)
        original_send = self.channel.send
        attempts = 0

        async def fail_second_send(content=None, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise discord.HTTPException(SimpleNamespace(status=500, reason="Unavailable"), "Retry")
            return await original_send(content, **kwargs)

        with (
            patch.object(self.channel, "send", new=fail_second_send),
            self.assertLogs("rosterbot", level="ERROR"),
        ):
            await self.process(self.now)
        saved = await storage.fetch_signup(123)
        self.assertFalse(saved["reminders_sent"].get("five_minute"))
        self.assertEqual(saved["start_reminder_message_ids"], [])
        self.assertTrue(self.channel.messages[1000].deleted)

        await self.process(self.now + 60)
        saved = await storage.fetch_signup(123)
        self.assertTrue(saved["reminders_sent"]["five_minute"])
        self.assertEqual(saved["start_reminder_message_ids"], [1001, 1002])
        delivered = "\n".join(content for content, _, _ in self.channel.sent[1:])
        for user_id in ids:
            self.assertEqual(delivered.count(f"<@{user_id}>"), 1)

    async def test_failed_partial_rollback_is_saved_and_blocks_reposting_until_removed(self):
        raid = self.raid()
        raid["standby"] = {str(user_id): player(user_id, ["Tank"]) for user_id in range(10000, 10125)}
        await storage.insert_raid(raid)
        original_send = self.channel.send
        attempts = 0

        async def fail_second_send_and_rollback(content=None, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise discord.HTTPException(SimpleNamespace(status=500, reason="Unavailable"), "Retry")
            message = await original_send(content, **kwargs)
            message.error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
            return message

        with (
            patch.object(self.channel, "send", new=fail_second_send_and_rollback),
            self.assertLogs("rosterbot", level="ERROR"),
        ):
            await self.process(self.now)
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [1000])
        with self.assertLogs("rosterbot", level="ERROR"):
            await self.process(self.now + 60)
        self.assertEqual(len(self.channel.sent), 1)
        self.assertFalse((await storage.fetch_signup(123))["reminders_sent"].get("five_minute"))

        self.channel.messages[1000].error = None
        await self.process(self.now + 120)
        saved = await storage.fetch_signup(123)
        self.assertTrue(saved["reminders_sent"]["five_minute"])
        self.assertEqual(saved["start_reminder_message_ids"], [1001, 1002])
        self.assertTrue(self.channel.messages[1000].deleted)

    async def test_slow_send_crossing_start_is_deleted_immediately_after_save(self):
        raid = self.raid(scheduled_at=self.now + 1)
        await storage.insert_raid(raid)
        original_send = self.channel.send
        with (
            patch.object(scheduling, "utc_timestamp", return_value=self.now) as clock,
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=self.channel)),
        ):
            async def delayed_send(content=None, **kwargs):
                message = await original_send(content, **kwargs)
                clock.return_value = self.now + 2
                return message

            with patch.object(self.channel, "send", new=delayed_send):
                await reminders.process_due_raid(123)
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [])

    async def test_upcoming_reminders_run_before_cleanup_work(self):
        await storage.insert_raid(self.raid(scheduled_at=self.now - 3 * 60 * 60) | {"signup_message_id": 111})
        await storage.insert_raid(self.raid(scheduled_at=self.now + 200) | {"signup_message_id": 222})
        order = []
        with (
            patch.object(scheduling, "utc_timestamp", return_value=self.now),
            patch.object(reminders, "process_due_raid", new=AsyncMock(side_effect=order.append)),
        ):
            await reminders.send_due_reminders()
        self.assertEqual(order, [222, 111])

    async def test_reminder_delayed_past_the_start_is_logged(self):
        await storage.insert_raid(self.raid(scheduled_at=self.now + 100))
        current = [self.now]

        async def slow_channel(*args, **kwargs):
            current[0] = self.now + 101
            return self.channel

        with (
            patch.object(scheduling, "utc_timestamp", side_effect=lambda: current[0]),
            patch.object(client, "fetch_raid_channel", new=AsyncMock(side_effect=slow_channel)),
            self.assertLogs("rosterbot", level="WARNING") as logs,
        ):
            await reminders.process_due_raid(123)
        self.assertEqual(self.channel.sent, [])
        self.assertIn("started before it could be sent", logs.output[0])

    async def test_start_reminder_batches_that_cross_the_start_are_logged(self):
        raid = self.raid(scheduled_at=self.now + 100)
        self.fill_except(raid, {"MT"})
        raid["standby"] = {str(500 + index): player(500 + index, ["Tank"]) for index in range(100)}
        await storage.insert_raid(raid)
        current = [self.now]
        original_send = self.channel.send

        async def send(content=None, **kwargs):
            message = await original_send(content, **kwargs)
            current[0] = self.now + 101
            return message

        with (
            patch.object(scheduling, "utc_timestamp", side_effect=lambda: current[0]),
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=self.channel)),
            patch.object(self.channel, "send", new=send),
            self.assertLogs("rosterbot", level="WARNING") as logs,
        ):
            await reminders.process_due_raid(123)
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertIn("started before it could be sent", "\n".join(logs.output))

    async def test_scheduler_returns_the_upcoming_start_for_precise_cleanup_wakeup(self):
        raid = self.raid(scheduled_at=self.now + 12)
        await storage.insert_raid(raid)
        with (
            patch.object(scheduling, "utc_timestamp", return_value=self.now),
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=self.channel)),
        ):
            next_start = await reminders.send_due_reminders()
        self.assertEqual(next_start, self.now + 12)

    async def test_loop_wakes_at_start_instead_of_waiting_a_full_poll_interval(self):
        with (
            patch.object(client.bot, "wait_until_ready", new=AsyncMock()),
            patch.object(client.bot, "is_closed", side_effect=[False, True]),
            patch.object(reminders, "send_due_reminders", new=AsyncMock(return_value=self.now + 10)),
            patch.object(scheduling, "utc_timestamp", return_value=self.now + 0.25),
            patch.object(asyncio, "sleep", new=AsyncMock()) as sleep,
        ):
            await reminders.reminder_loop()
        sleep.assert_awaited_once_with(9.75)

    async def test_blocked_role_recovery_worker_does_not_delay_start_message_deletion(self):
        raid = self.raid(scheduled_at=self.now)
        raid["start_reminder_message_ids"] = [1000]
        raid["reminders_sent"] = {"five_minute": True}
        await storage.insert_raid(raid)
        recovery_started = asyncio.Event()
        release_recovery = asyncio.Event()

        async def blocked_recovery(**_):
            recovery_started.set()
            await release_recovery.wait()
            return []

        with (
            patch.object(client.bot, "wait_until_ready", new=AsyncMock()),
            patch.object(client.bot, "is_closed", return_value=False),
            patch.object(roles, "retry_pending_role_updates", new=blocked_recovery),
            patch.object(scheduling, "utc_timestamp", return_value=self.now),
            patch.object(client, "fetch_raid_channel", new=AsyncMock(return_value=self.channel)),
        ):
            task = asyncio.create_task(reminders.role_recovery_loop())
            try:
                await asyncio.wait_for(recovery_started.wait(), timeout=1)
                await asyncio.wait_for(reminders.send_due_reminders(), timeout=1)
                self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(self.channel.messages[1000].deleted)
        self.assertEqual((await storage.fetch_signup(123))["start_reminder_message_ids"], [])

class ReminderFailureTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = StartReminderTests.asyncSetUp
    asyncTearDown = StartReminderTests.asyncTearDown
    raid = StartReminderTests.raid
    process = StartReminderTests.process

    async def test_unsaved_early_reminder_is_deleted(self):
        await storage.insert_raid(self.raid(scheduled_at=self.now + 86400) | {"reminder_offset": 86400})
        failure = AsyncMock(side_effect=aiosqlite.OperationalError("database is locked"))
        with patch.object(storage, "save_reminder_state", new=failure), \
             self.assertRaises(aiosqlite.OperationalError):
            await self.process(self.now)
        [(_, _, message)] = self.channel.sent
        self.assertTrue(message.deleted)

    def two_batch_raid(self, **changes):
        return self.raid(**changes) | {"standby": {str(n): player(n, ["Tank"]) for n in range(1000, 1100)}}

    def fail_second_send(self, error, *, delete_error=None):
        send = self.channel.send

        async def flaky_send(content=None, **kwargs):
            if self.channel.sent:
                raise error
            message = await send(content, **kwargs)
            message.error = delete_error
            return message

        self.channel.send = flaky_send

    async def test_network_errors_roll_back_sent_batches(self):
        for error in (aiohttp.ServerDisconnectedError(), asyncio.TimeoutError()):
            with self.subTest(error=type(error).__name__):
                self.channel = ReminderChannel()
                self.fail_second_send(error)
                with self.assertLogs("rosterbot", level="ERROR"), \
                     self.assertRaises(reminders.ReminderDeliveryError) as caught:
                    await reminders.send_reminder(self.channel, self.two_batch_raid(), "manual")
                self.assertEqual(caught.exception.leftover_ids, [])
                self.assertTrue(self.channel.sent[0][2].deleted)

    async def test_network_error_during_rollback_counts_as_leftover(self):
        self.fail_second_send(aiohttp.ServerDisconnectedError(), delete_error=aiohttp.ServerDisconnectedError())
        with self.assertLogs("rosterbot", level="ERROR"), \
             self.assertRaises(reminders.ReminderDeliveryError) as caught:
            await reminders.send_reminder(self.channel, self.two_batch_raid(), "manual")
        self.assertEqual(caught.exception.leftover_ids, [1000])

    async def test_early_reminder_logs_messages_it_could_not_remove(self):
        await storage.insert_raid(self.two_batch_raid(scheduled_at=self.now + 86400))
        failure = discord.HTTPException(SimpleNamespace(status=500, reason="Test"), "Unavailable")
        self.fail_second_send(failure, delete_error=failure)
        with self.assertLogs("rosterbot", level="WARNING") as logs:
            await self.process(self.now)
        warnings = [record.getMessage() for record in logs.records if record.levelname == "WARNING"]
        self.assertTrue(any("1000" in line and "789" in line for line in warnings), warnings)

    async def test_manual_reminder_reports_messages_it_could_not_remove(self):
        await storage.insert_raid(self.two_batch_raid(scheduled_at=self.now + 86400))
        failure = discord.HTTPException(SimpleNamespace(status=500, reason="Test"), "Unavailable")
        self.fail_second_send(failure, delete_error=failure)
        event, _ = interaction()
        event.channel = self.channel
        with self.assertLogs("rosterbot", level="ERROR"):
            await commands.remindraid.callback(event, "123")
        event.followup.send.assert_awaited_once()
        reply = event.followup.send.await_args.args[0]
        self.assertIn("could not be removed", reply)
        self.assertIn("by hand", reply)
        self.assertNotIn("removed what was sent", reply)

    async def test_manual_reminder_failure_removes_what_was_sent_and_says_so(self):
        await storage.insert_raid(self.two_batch_raid(scheduled_at=self.now + 86400))
        self.fail_second_send(discord.HTTPException(SimpleNamespace(status=500, reason="Test"), "Unavailable"))
        event, _ = interaction()
        event.channel = self.channel
        with self.assertLogs("rosterbot", level="ERROR"):
            await commands.remindraid.callback(event, "123")
        event.followup.send.assert_awaited_once_with(
            "I could not post the whole reminder, so I removed what was sent. "
            "Check my channel permissions and try again.",
            ephemeral=True,
        )
        [(_, _, message)] = self.channel.sent
        self.assertTrue(message.deleted)

    async def test_already_deleted_message_is_not_a_rollback_leftover(self):
        missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Gone")
        self.fail_second_send(aiohttp.ServerDisconnectedError(), delete_error=missing)
        with self.assertLogs("rosterbot", level="ERROR"), \
             self.assertRaises(reminders.ReminderDeliveryError) as caught:
            await reminders.send_reminder(self.channel, self.two_batch_raid(), "manual")
        self.assertEqual(caught.exception.leftover_ids, [])
        self.assertEqual(self.channel.sent[0][2].delete_attempts, 1)
