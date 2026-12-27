import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import discord

from rosterbot import config, roles, roster, storage, views
from test_bot import sample_raid
from test_interactions import interaction
from test_storage import make_raid

RANGED = ("Bard", "Machinist", "Dancer", "Black Mage", "Summoner", "Red Mage", "Pictomancer")


class JobChoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_db_path = storage.DB_PATH
        self.directory = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.directory.name) / "raids.db")
        await storage.init_db()
        self.event, _ = interaction()
        self.event.response.send_message = AsyncMock()
        self.raid = sample_raid() | {"roster_message_id": None}
        self.raid["signups"]["MT"] = roster.player_from_user(self.event.user)
        await storage.insert_raid(self.raid)

    async def asyncTearDown(self):
        storage.DB_PATH = self.original_db_path
        self.directory.cleanup()

    def test_every_slot_has_only_appropriate_clickable_jobs(self):
        expected = {
            "MT": ("Paladin", "Warrior", "Dark Knight", "Gunbreaker"),
            "OT": ("Paladin", "Warrior", "Dark Knight", "Gunbreaker"),
            "H1": ("White Mage", "Scholar", "Astrologian", "Sage"),
            "H2": ("White Mage", "Scholar", "Astrologian", "Sage"),
            "M1": ("Monk", "Dragoon", "Ninja", "Samurai", "Reaper", "Viper"),
            "M2": ("Monk", "Dragoon", "Ninja", "Samurai", "Reaper", "Viper"),
            "R1": RANGED,
            "R2": RANGED,
        }
        for role_key, jobs in expected.items():
            with self.subTest(role_key=role_key):
                view = views.JobChoiceView(123, 42, role_key)
                self.assertEqual(tuple(option.value for option in view.menu.options), jobs)
                self.assertEqual(view.menu.min_values, 1)
                self.assertEqual(view.menu.max_values, 1)
                view.stop()
        self.assertEqual(len(config.ALL_JOBS), 21)

    def test_both_ranged_slots_offer_all_seven_ranged_jobs(self):
        self.assertEqual(config.compatible_jobs("R1"), RANGED)
        self.assertEqual(config.compatible_jobs("R2"), RANGED)
        self.assertEqual((config.ROLE_LABELS["R1"], config.ROLE_LABELS["R2"]), ("Ranged 1", "Ranged 2"))

    def test_ranged_jobs_saved_before_the_merge_still_load(self):
        signups = roster.decode_signups(json.dumps({
            "R1": {"user_id": 1, "job": "Bard"}, "R2": {"user_id": 2, "job": "Black Mage"},
        }))
        dps = next(f.value for f in roster.roster_embed(make_raid() | {"signups": signups}).fields if f.name == "DPS")
        self.assertIn("**Ranged 1:** <@1> · Bard", dps)
        self.assertIn("**Ranged 2:** <@2> · Black Mage", dps)

    async def test_caster_can_take_ranged_1(self):
        self.raid["signups"]["R1"] = self.raid["signups"].pop("MT")
        await storage.save_raid_state(self.raid)
        view = views.JobChoiceView(123, 42, "R1")
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await view.set_job(self.event, "Pictomancer")
        self.assertEqual((await storage.fetch_signup(123))["signups"]["R1"]["job"], "Pictomancer")
        view.stop()

    async def test_warrior_choice_opens_clickable_mount_question_and_no_is_saved(self):
        view = views.JobChoiceView(123, 42, "MT")
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await view.set_job(self.event, "Warrior")
            self.assertEqual((await storage.fetch_signup(123))["signups"]["MT"]["job"], "Warrior")
            message = self.event.edit_original_response.await_args.kwargs
            self.assertIn("Do you still need the mount?", message["content"])
            mount = message["view"]
            self.assertEqual([button.label for button in mount.children], ["Yes", "No"])
            await mount.set_mount_status(self.event, False)
        saved = (await storage.fetch_signup(123))["signups"]["MT"]
        self.assertEqual(saved["job"], "Warrior")
        self.assertFalse(saved["needs_mount"])
        mount.stop()

    async def test_main_role_click_opens_job_menu_before_mount(self):
        view = views.RaidSignupView(self.raid)
        with (
            patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)),
            patch.object(roles, "add_raid_role", new=AsyncMock(return_value=None)),
        ):
            await view.handle_role(self.event, "OT", "Off Tank")
        picker = self.event.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(picker, views.JobChoiceView)
        self.assertEqual(picker.role_key, "OT")
        self.assertEqual(set((await storage.fetch_signup(123))["signups"]), {"OT"})
        picker.stop()
        view.stop()

    async def test_tank_slot_rejects_dps_job_without_changing_saved_state(self):
        view = views.JobChoiceView(123, 42, "MT")
        await view.set_job(self.event, "Black Mage")
        self.assertIsNone((await storage.fetch_signup(123))["signups"]["MT"]["job"])
        self.assertIn("does not fit", self.event.followup.send.await_args.args[0])
        view.stop()

    async def test_picker_rejects_another_player(self):
        view = views.JobChoiceView(123, 99, "MT")
        await view.set_job(self.event, "Warrior")
        self.assertIsNone((await storage.fetch_signup(123))["signups"]["MT"]["job"])
        self.event.response.send_message.assert_awaited_once()
        view.stop()

    async def test_stale_picker_cannot_change_new_slot(self):
        view = views.JobChoiceView(123, 42, "MT")
        self.raid["signups"]["M1"] = self.raid["signups"].pop("MT")
        await storage.save_raid_state(self.raid)
        await view.set_job(self.event, "Warrior")
        self.assertIsNone((await storage.fetch_signup(123))["signups"]["M1"]["job"])
        self.assertIn("signup changed", self.event.followup.send.await_args.args[0])
        view.stop()

    async def test_cleanup_pending_raid_rejects_job_changes(self):
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("UPDATE signups SET cleanup_pending = 1, locked = 1 WHERE signup_message_id = 123")
            await db.commit()
        picker = views.JobChoiceView(123, 42, "MT")
        await picker.set_job(self.event, "Warrior")
        self.assertIsNone((await storage.fetch_signup(123))["signups"]["MT"]["job"])
        self.assertEqual(self.event.followup.send.await_args.args[0], "This raid is no longer accepting job changes.")
        picker.stop()

    async def test_locked_roster_rejects_an_open_job_picker(self):
        view = views.JobChoiceView(123, 42, "MT")
        self.raid["locked"] = True
        await storage.save_raid_state(self.raid)
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)) as refresh:
            await view.set_job(self.event, "Warrior")
        self.assertIsNone((await storage.fetch_signup(123))["signups"]["MT"]["job"])
        self.assertIn("locked", self.event.followup.send.await_args.args[0])
        self.event.edit_original_response.assert_not_awaited()
        refresh.assert_not_awaited()
        view.stop()

    async def test_locked_roster_disables_and_rejects_the_job_button(self):
        self.raid["locked"] = True
        await storage.save_raid_state(self.raid)
        view = views.RaidSignupView(self.raid)
        job_button = next(item for item in view.children if item.custom_id == "raid_signup:123:job")
        mount_button = next(item for item in view.children if item.custom_id == "raid_signup:123:mount")
        self.assertTrue(job_button.disabled)
        self.assertFalse(mount_button.disabled)
        await view.job_callback(self.event)
        self.assertIn("locked", self.event.followup.send.await_args.args[0])
        self.assertNotIn("view", self.event.followup.send.await_args.kwargs)
        view.stop()

    async def test_clicking_your_own_slot_again_says_you_already_hold_it(self):
        view = views.RaidSignupView(self.raid)
        await view.handle_role(self.event, "MT", "Main Tank")
        reply = self.event.followup.send.await_args.args[0]
        self.assertEqual(reply, "You are already signed up as **Main Tank**.")
        view.stop()

    async def test_resign_is_refused_while_role_cleanup_is_pending(self):
        view = views.RaidSignupView(self.raid)
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("UPDATE signups SET cleanup_pending = 1, locked = 1 WHERE signup_message_id = 123")
            await db.commit()
        await view.resign_callback(self.event)
        self.assertIn("being deleted", self.event.followup.send.await_args.args[0])
        self.assertIn("MT", (await storage.fetch_signup(123))["signups"])
        view.stop()

    async def test_buttons_report_pending_cleanup_before_the_lock(self):
        view = views.RaidSignupView(self.raid)
        async with aiosqlite.connect(storage.DB_PATH) as db:
            await db.execute("UPDATE signups SET cleanup_pending = 1, locked = 1 WHERE signup_message_id = 123")
            await db.commit()
        mount = views.MountNeedView(123, 42)
        pending = "This raid is being deleted; role cleanup is pending."
        unavailable = "This raid is being deleted or is unavailable."
        for name, click, expected in (
            ("role", lambda: view.handle_role(self.event, "OT", "Off Tank"), pending),
            ("standby", lambda: view.standby_callback(self.event), pending),
            ("resign", lambda: view.resign_callback(self.event), pending),
            ("mount", lambda: view.mount_callback(self.event), pending),
            ("mount answer", lambda: mount.set_mount_status(self.event, True), pending),
            ("job", lambda: view.job_callback(self.event), unavailable),
            ("ready", lambda: view.ready_callback(self.event), unavailable),
        ):
            with self.subTest(button=name):
                await click()
                self.assertEqual(self.event.followup.send.await_args.args[0], expected)
        mount.stop()
        saved = await storage.fetch_signup(123)
        self.assertEqual((set(saved["signups"]), saved["standby"]), ({"MT"}, {}))
        view.stop()

    async def test_role_and_standby_buttons_report_a_locked_roster(self):
        view = views.RaidSignupView(self.raid)
        self.raid["locked"] = True
        await storage.save_raid_state(self.raid)
        for name, click in (
            ("role", lambda: view.handle_role(self.event, "OT", "Off Tank")),
            ("standby", lambda: view.standby_callback(self.event)),
        ):
            with self.subTest(button=name):
                await click()
                self.assertEqual(self.event.followup.send.await_args.args[0], "This roster is locked.")
        view.stop()

    async def test_resign_is_refused_on_a_locked_roster(self):
        view = views.RaidSignupView(self.raid)
        self.raid["locked"] = True
        await storage.save_raid_state(self.raid)
        await view.resign_callback(self.event)
        self.assertEqual(self.event.followup.send.await_args.args[0], "This roster is locked.")
        self.assertIn("MT", (await storage.fetch_signup(123))["signups"])
        view.stop()

    async def test_expired_pickers_remove_their_controls(self):
        pickers = (views.JobChoiceView(123, 42, "MT"), views.MountNeedView(123, 42), views.ReadyCheckView(123, 100))
        for view in pickers:
            with self.subTest(view=type(view).__name__):
                message = SimpleNamespace(edit=AsyncMock())
                view.message = message
                await view.on_timeout()
                message.edit.assert_awaited_once_with(view=None)
                self.assertTrue(view.is_finished())

    async def test_expired_picker_handles_a_discord_edit_failure(self):
        view = views.MountNeedView(123, 42)
        failure = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Gone")
        view.message = SimpleNamespace(edit=AsyncMock(side_effect=failure))
        with self.assertLogs("rosterbot", level="ERROR"):
            await view.on_timeout()

    async def test_opened_pickers_keep_their_message_for_expiry(self):
        signup = views.RaidSignupView(self.raid | {"ready_check_started_at": 100})
        self.raid["ready_check_started_at"] = 100
        await storage.save_raid_state(self.raid)
        for callback in (signup.job_callback, signup.mount_callback, signup.ready_callback):
            with self.subTest(callback=callback.__name__):
                message = object()
                self.event.followup.send.return_value = message
                await callback(self.event)
                picker = self.event.followup.send.await_args.kwargs["view"]
                # Without wait=True Discord returns no message, and the picker cannot be expired.
                self.assertIs(self.event.followup.send.await_args.kwargs["wait"], True)
                self.assertIs(picker.message, message)
                picker.stop()
        picker = views.JobChoiceView(123, 42, "MT")
        self.event.edit_original_response.return_value = message = object()
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await picker.set_job(self.event, "Warrior")
        mount = self.event.edit_original_response.await_args.kwargs["view"]
        self.assertIs(mount.message, message)
        with patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)):
            await mount.set_mount_status(self.event, True)
        self.assertTrue(mount.is_finished())
        signup.stop()

    async def test_job_picker_after_a_role_click_keeps_its_message(self):
        view = views.RaidSignupView(self.raid)
        message = object()
        self.event.followup.send.return_value = message
        with (
            patch.object(views, "update_raid_messages", new=AsyncMock(return_value=True)),
            patch.object(roles, "add_raid_role", new=AsyncMock(return_value=None)),
        ):
            await view.handle_role(self.event, "OT", "Off Tank")
        picker = self.event.followup.send.await_args.kwargs["view"]
        self.assertIs(self.event.followup.send.await_args.kwargs["wait"], True)
        self.assertIs(picker.message, message)
        picker.stop()
        view.stop()

    async def test_standby_player_selects_a_main_role_before_choosing_a_job(self):
        self.raid["signups"] = {}
        self.raid["standby"]["42"] = roster.player_from_user(self.event.user) | {"roles": ["Healer"]}
        await storage.save_raid_state(self.raid)
        view = views.RaidSignupView(self.raid)
        await view.job_callback(self.event)
        self.assertIn("Choose an open roster role first", self.event.followup.send.await_args.args[0])
        self.assertNotIn("view", self.event.followup.send.await_args.kwargs)
        self.assertNotIn("job", (await storage.fetch_signup(123))["standby"]["42"])
        view.stop()
