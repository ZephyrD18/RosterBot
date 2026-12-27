import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite

from rosterbot import client, commands, config, posts, roles, scheduling, storage, views
from test_bot import DISTANT_DATE, FUTURE_DATE, sample_raid
from test_interactions import interaction


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()
        self.raid = sample_raid() | {
            "scheduled_at": 2_000_000_000,
            "ready_check_started_at": 100,
            "signups": {
                "MT": {
                    "user_id": 42, "display_name": "Tester", "mention": "<@42>",
                    "job": "Warrior", "needs_mount": False, "ready_status": "ready",
                },
            },
        }
        await storage.insert_raid(self.raid)
        self.event, self.role = interaction()
        self.event.channel.guild = self.event.guild
        self.event.channel.send = AsyncMock()

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    async def resolve_saved_raid(self, *_, **__):
        # Latest-roster lookup skips cleanup-pending rows, so hand the command the saved row directly.
        return await storage.fetch_signup(123), None

    async def mark_cleanup_pending(self):
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("UPDATE signups SET cleanup_pending = 1, locked = 1 WHERE signup_message_id = 123")
            await db.commit()

    async def test_reschedule_preserves_signup_job_and_mount_and_resets_readiness(self):
        self.raid["reminders_sent"] = {"automatic": True, "five_minute": True}
        await storage.save_raid_state(self.raid)
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await commands.editraid.callback(self.event, date=FUTURE_DATE, time="8PM")
        saved = await storage.fetch_signup(123)
        self.assertEqual(saved["scheduled_at"], scheduling.parse_raid_datetime(FUTURE_DATE, "8PM"))
        self.assertEqual(saved["signups"]["MT"]["job"], "Warrior")
        self.assertFalse(saved["signups"]["MT"]["needs_mount"])
        self.assertIsNone(saved["signups"]["MT"]["ready_status"])
        self.assertIsNone(saved["ready_check_started_at"])
        self.assertEqual(saved["reminders_sent"], {})
        self.event.channel.send.assert_awaited_once()
        self.assertFalse(self.event.channel.send.await_args.kwargs["allowed_mentions"].roles)

    async def test_text_edit_does_not_reset_reminders_or_ready_check(self):
        self.raid["reminders_sent"] = {"automatic": True}
        await storage.save_raid_state(self.raid)
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=False)):
            await commands.editraid.callback(self.event, raid_name="Weekly clear", meeting_server="-", group="Team A")
        saved = await storage.fetch_signup(123)
        self.assertEqual(saved["raid_name"], "Weekly clear")
        self.assertIsNone(saved["meeting_server"])
        self.assertEqual(saved["group_name"], "Team A")
        self.assertEqual(saved["reminders_sent"], {"automatic": True})
        self.assertEqual(saved["ready_check_started_at"], 100)
        self.assertIn(config.ROSTER_REFRESH_WARNING, self.event.followup.send.await_args.args[0])
        self.event.channel.send.assert_not_awaited()

    async def test_reschedule_deletes_old_start_reminder_before_saving_new_time(self):
        self.raid["start_reminder_message_ids"] = [555]
        self.raid["reminders_sent"] = {"five_minute": True}
        await storage.save_raid_state(self.raid)
        message = SimpleNamespace(delete=AsyncMock())
        self.event.channel.get_partial_message = Mock(return_value=message)
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await commands.editraid.callback(self.event, date=FUTURE_DATE, time="8PM")
        message.delete.assert_awaited_once()
        self.event.channel.get_partial_message.assert_called_once_with(555)
        saved = await storage.fetch_signup(123)
        self.assertEqual(saved["start_reminder_message_ids"], [])
        self.assertEqual(saved["reminders_sent"], {})
        self.assertEqual(saved["scheduled_at"], scheduling.parse_raid_datetime(FUTURE_DATE, "8PM"))

    async def test_failed_old_reminder_cleanup_preserves_schedule_and_reminder_flags(self):
        self.raid["start_reminder_message_ids"] = [555]
        self.raid["reminders_sent"] = {"automatic": True, "five_minute": True}
        await storage.save_raid_state(self.raid)
        with (
            patch.object(posts, "delete_start_reminders", new=AsyncMock(return_value=False)) as cleanup,
            patch.object(views, "update_raid_messages", new=AsyncMock()) as refresh,
        ):
            await commands.editraid.callback(self.event, date=FUTURE_DATE, time="8PM")
        cleanup.assert_awaited_once()
        refresh.assert_not_awaited()
        self.event.channel.send.assert_not_awaited()
        saved = await storage.fetch_signup(123)
        self.assertEqual(saved["scheduled_at"], self.raid["scheduled_at"])
        self.assertEqual(saved["start_reminder_message_ids"], [555])
        self.assertEqual(saved["reminders_sent"], self.raid["reminders_sent"])
        self.assertEqual(saved["ready_check_started_at"], 100)
        self.assertIn("schedule was not changed", self.event.followup.send.await_args.args[0])

    async def test_invalid_edits_do_not_change_saved_raid(self):
        for arguments, expected in (
            ({"date": FUTURE_DATE}, "both date and time"),
            ({"date": "1/1/2000", "time": "8PM"}, "future"),
            ({"date": DISTANT_DATE, "time": "8PM"}, "within the next year"),
            ({"raid_name": " "}, "cannot be blank"),
        ):
            with self.subTest(arguments=arguments):
                await commands.editraid.callback(self.event, **arguments)
                self.assertIn(expected, self.event.followup.send.await_args.args[0])
                self.assertEqual((await storage.fetch_signup(123))["scheduled_at"], self.raid["scheduled_at"])
        self.event.channel.send.assert_not_awaited()

    async def test_cleanup_pending_roster_cannot_be_edited_or_ready_checked(self):
        await self.mark_cleanup_pending()
        for command, arguments in ((commands.editraid, {"raid_name": "Changed"}), (commands.readycheck, {})):
            with patch.object(commands, "resolve_raid_for_command", side_effect=self.resolve_saved_raid):
                await command.callback(self.event, **arguments)
            self.assertIn("Only an active raid", self.event.followup.send.await_args.args[0])
        self.event.channel.send.assert_not_awaited()

    async def test_ready_check_clears_previous_answers_and_accepts_only_signed_players(self):
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await commands.readycheck.callback(self.event)
            saved = await storage.fetch_signup(123)
            self.assertIsNone(saved["signups"]["MT"]["ready_status"])
            self.assertNotIn("view", self.event.channel.send.await_args.kwargs)
            view = views.ReadyCheckView(123, saved["ready_check_started_at"])
            try:
                await view.set_status(self.event, "late")
                self.assertEqual((await storage.fetch_signup(123))["signups"]["MT"]["ready_status"], "late")
                self.event.user.id = 43
                await view.set_status(self.event, "ready")
                self.assertIn("Only players", self.event.followup.send.await_args.args[0])
                self.assertEqual((await storage.fetch_signup(123))["signups"]["MT"]["ready_status"], "late")
            finally:
                view.stop()

    async def test_old_ready_check_cannot_overwrite_new_check(self):
        view = views.ReadyCheckView(123, 99)
        try:
            await view.set_status(self.event, "unavailable")
            self.assertIn("has ended", self.event.followup.send.await_args.args[0])
            self.assertEqual((await storage.fetch_signup(123))["signups"]["MT"]["ready_status"], "ready")
        finally:
            view.stop()

    async def test_new_checks_in_same_second_have_distinct_generations(self):
        with (
            patch.object(scheduling, "utc_timestamp", return_value=100),
            patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)),
        ):
            await commands.readycheck.callback(self.event)
            first = (await storage.fetch_signup(123))["ready_check_started_at"]
            await commands.readycheck.callback(self.event)
            second = (await storage.fetch_signup(123))["ready_check_started_at"]
        self.assertEqual(first, 101)
        self.assertEqual(second, 102)

    async def test_cleanup_pending_roster_rejects_unlock_clear_lock_and_role_changes(self):
        await self.mark_cleanup_pending()
        for command, arguments in (
            (commands.unlockroster, ()), (commands.clearroster, ()),
            (commands.lockroster, ()), (commands.raidrole, (self.role,)),
        ):
            with self.subTest(command=command.name):
                with (
                    patch.object(storage, "save_raid_state", new=AsyncMock()) as save,
                    patch.object(views, "update_raid_messages", new=AsyncMock()) as refresh,
                    patch.object(roles, "add_raid_role", new=AsyncMock()) as add,
                    patch.object(commands, "resolve_raid_for_command", side_effect=self.resolve_saved_raid),
                ):
                    await command.callback(self.event, *arguments)
                save.assert_not_awaited()
                refresh.assert_not_awaited()
                add.assert_not_awaited()
                self.assertIn("being deleted", self.event.followup.send.await_args.args[0])
        saved = await storage.fetch_signup(123)
        self.assertTrue(saved["locked"])
        self.assertTrue(saved["cleanup_pending"])
        self.assertEqual(saved["signups"]["MT"]["job"], "Warrior")

    async def test_manual_reminder_rechecks_cleanup_pending_state_after_resolving(self):
        async def resolve(*_, **__):
            snapshot = await storage.fetch_signup(123)
            await self.mark_cleanup_pending()
            return snapshot, None

        with patch.object(commands, "resolve_raid_for_command", side_effect=resolve):
            await commands.remindraid.callback(self.event)
        self.event.channel.send.assert_not_awaited()
        self.assertIn("being deleted", self.event.followup.send.await_args.args[0])

    async def test_remindraid_pings_standby_when_a_slot_is_open(self):
        self.raid["signups"]["MT"] |= {"user_id": 41, "mention": "<@41>"}
        self.raid["standby"] = {"42": {"user_id": 42, "mention": "<@42>", "roles": ["Healer"]}}
        await storage.save_raid_state(self.raid)
        await commands.remindraid.callback(self.event)
        self.event.channel.send.assert_awaited_once()
        content = self.event.channel.send.await_args.args[0]
        self.assertIn("<@41>", content)
        self.assertIn("<@42>", content)
        self.assertIn(42, [user.id for user in self.event.channel.send.await_args.kwargs["allowed_mentions"].users])
        self.assertEqual(self.event.followup.send.await_args.args[0], "Reminder sent.")

    def test_exactly_the_sixteen_commands_are_registered(self):
        self.assertEqual(sorted(command.name for command in client.tree.get_commands()), [
            "bumproster", "clearroster", "deleteraid", "deleteroster", "editraid", "help", "lockroster",
            "missingroles", "raidpreset", "raidrole", "raidsetup", "readycheck", "remindraid", "repairraid",
            "roster", "unlockroster",
        ])

    def track_posts(self):
        messages = {}
        self.event.channel.get_partial_message = lambda message_id: messages.setdefault(
            message_id, SimpleNamespace(delete=AsyncMock()),
        )
        return messages

    async def assert_deletes_active_roster(self, command):
        messages = self.track_posts()
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])) as remove:
            await command.callback(self.event)
        for message_id in (123, 456):
            messages[message_id].delete.assert_awaited_once()
        remove.assert_awaited_once()
        self.assertIsNone(await storage.fetch_signup(123))
        self.assertTrue(self.event.followup.send.await_args.args[0].startswith("Deleted "))

    async def assert_finishes_cleanup_pending_roster(self, command):
        await self.mark_cleanup_pending()
        messages = self.track_posts()
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=["Discord unavailable"])):
            await command.callback(self.event, "123")
        self.assertTrue(self.event.followup.send.await_args.args[0].startswith("Could not fully delete "))
        self.assertIsNotNone(await storage.fetch_signup(123))
        with patch.object(roles, "remove_all_raid_roles", new=AsyncMock(return_value=[])):
            await command.callback(self.event, "123")
        self.assertTrue(self.event.followup.send.await_args.args[0].startswith("Deleted "))
        self.assertIsNone(await storage.fetch_signup(123))
        # The posts went when the roster was first marked, so they are not deleted again.
        self.assertEqual(messages, {})

    async def test_deleteroster_removes_posts_roles_and_the_saved_roster(self):
        await self.assert_deletes_active_roster(commands.deleteroster)

    async def test_deleteraid_removes_posts_roles_and_the_saved_roster(self):
        await self.assert_deletes_active_roster(commands.deleteraid)

    async def test_deleteroster_finishes_a_cleanup_pending_roster(self):
        await self.assert_finishes_cleanup_pending_roster(commands.deleteroster)

    async def test_deleteraid_finishes_a_cleanup_pending_roster(self):
        await self.assert_finishes_cleanup_pending_roster(commands.deleteraid)

    def test_fixed_cleanup_has_no_finish_command_or_duration_setting(self):
        self.assertNotIn("finishraid", {command.name for command in client.tree.get_commands()})
        for command in (commands.raidsetup, commands.raidpreset, commands.editraid):
            self.assertNotIn("duration_minutes", {parameter.name for parameter in command.parameters})

