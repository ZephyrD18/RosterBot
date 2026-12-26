import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from rosterbot import commands as commands_module, config, roster, storage, views
from test_bot import sample_raid
from test_interactions import interaction


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()
        self.raid = sample_raid()
        await storage.insert_raid(self.raid)
        self.event, self.role = interaction()
        self.message = SimpleNamespace(id=999, delete=AsyncMock(), edit=AsyncMock())
        self.event.channel.send = AsyncMock(return_value=self.message)
        self.event.channel.get_partial_message = lambda _: self.message

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    async def test_bump_rechecks_pending_cleanup_after_resolving(self):
        async def resolve(*_, **__):
            snapshot = await storage.fetch_signup(123)
            await storage.mark_raid_cleanup_pending(snapshot.copy())
            return snapshot, None

        with patch.object(commands_module, "resolve_raid_for_command", side_effect=resolve):
            await commands_module.bumproster.callback(self.event)

        self.event.channel.send.assert_not_awaited()
        self.assertIn("cleanup is pending", self.event.followup.send.await_args.args[0])
        self.assertEqual((await storage.fetch_signup(123))["roster_message_id"], 456)

    async def test_manager_commands_report_failed_post_refresh(self):
        commands = (
            (commands_module.lockroster, ()),
            (commands_module.unlockroster, ()),
            (commands_module.clearroster, ()),
            (commands_module.raidrole, (self.role,)),
        )
        for command, arguments in commands:
            with self.subTest(command=command.name):
                with (
                    patch.object(commands_module, "resolve_raid_for_command", new=AsyncMock(return_value=(self.raid, None))),
                    patch.object(views, "update_raid_messages", new=AsyncMock(return_value=False)),
                ):
                    await command.callback(self.event, *arguments)
                self.assertIn(config.ROSTER_REFRESH_WARNING, self.event.followup.send.await_args.args[0])

    async def test_signup_and_resign_report_failed_post_refresh(self):
        self.raid["standby"]["42"] = roster.player_from_user(self.event.user) | {
            "roles": ["Tank"], "needs_mount": False,
        }
        await storage.save_raid_state(self.raid)
        view = views.RaidSignupView(self.raid)
        try:
            with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=False)):
                await view.handle_role(self.event, "MT", "Main Tank")
                self.assertTrue(any(
                    config.ROSTER_REFRESH_WARNING in call.args[0]
                    for call in self.event.followup.send.await_args_list
                ))
                picker = self.event.followup.send.await_args.kwargs["view"]
                self.assertIsInstance(picker, views.JobChoiceView)
                picker.stop()
                saved = await storage.fetch_signup(123)
                self.assertEqual(saved["signups"]["MT"]["user_id"], 42)
                self.assertFalse(saved["signups"]["MT"]["needs_mount"])
                self.assertEqual(saved["standby"], {})

                await view.resign_callback(self.event)
                self.assertIn(config.ROSTER_REFRESH_WARNING, self.event.followup.send.await_args.args[0])
                self.assertEqual((await storage.fetch_signup(123))["signups"], {})
        finally:
            view.stop()

    async def test_standby_confirm_and_clear_report_failed_post_refresh(self):
        self.raid["standby"]["42"] = roster.player_from_user(self.event.user) | {
            "roles": ["Tank"], "needs_mount": False,
        }
        await storage.save_raid_state(self.raid)
        for selected_roles in (["Melee DPS", "Range DPS"], []):
            with self.subTest(selected_roles=selected_roles):
                view = views.StandbyRoleView(123, 42, selected_roles)
                try:
                    with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=False)):
                        await view.confirm_callback(self.event)
                    message = self.event.edit_original_response.await_args.kwargs["content"]
                    self.assertIn(config.ROSTER_REFRESH_WARNING, message)
                    standby = (await storage.fetch_signup(123))["standby"]
                    if selected_roles:
                        self.assertEqual(standby["42"]["roles"], selected_roles)
                        self.assertFalse(standby["42"]["needs_mount"])
                    else:
                        self.assertEqual(standby, {})
                finally:
                    view.stop()

    async def test_mount_change_reports_failed_post_refresh(self):
        self.raid["signups"]["MT"] = roster.player_from_user(self.event.user) | {"needs_mount": False}
        await storage.save_raid_state(self.raid)
        view = views.MountNeedView(123, 42)
        try:
            with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=False)):
                await view.set_mount_status(self.event, True)
            message = self.event.edit_original_response.await_args.kwargs["content"]
            self.assertIn("Needs Mount", message)
            self.assertIn(config.ROSTER_REFRESH_WARNING, message)
            self.assertTrue((await storage.fetch_signup(123))["signups"]["MT"]["needs_mount"])
        finally:
            view.stop()
