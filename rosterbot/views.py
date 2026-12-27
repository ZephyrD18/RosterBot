import logging

import discord

from . import client, config, roles, roster, storage
from .config import READY_STATUSES, ROLE_LABELS, ROLES, ROSTER_REFRESH_WARNING, STANDBY_CHOICES


logger = logging.getLogger(__name__)


def is_expired_interaction(error: Exception) -> bool:
    return isinstance(error, discord.HTTPException) and error.status == 404 and error.code == 10062


class ErrorHandledView(discord.ui.View):
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        item_name = getattr(item, "custom_id", type(item).__name__)
        if is_expired_interaction(error):
            logger.warning("Expired component interaction for %s (10062); response skipped", item_name)
            return
        logger.error(
            "Component interaction failed for %s",
            item_name,
            exc_info=(type(error), error, error.__traceback__),
        )
        message = "Something went wrong while updating the roster. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception as report_error:
            logger.warning("Could not report a component interaction error: %r", report_error)


async def update_raid_messages(channel, raid: dict, *, raise_errors: bool = False):
    """Refresh the signup post; raise_errors lets a repair tell a missing post from one it cannot edit."""
    if channel is None:
        return False

    view = RaidSignupView(raid)
    updated = True

    try:
        signup_message = channel.get_partial_message(raid["signup_message_id"])
        await signup_message.edit(embed=roster.roster_embed(raid), view=view)
    except discord.NotFound:
        if raise_errors:
            raise
        logger.warning("Signup message %s no longer exists", raid["signup_message_id"])
        updated = False
    except discord.HTTPException:
        if raise_errors:
            raise
        logger.exception("Could not update signup message %s", raid["signup_message_id"])
        updated = False

    return updated


class PickerView(ErrorHandledView):
    """A private picker whose controls are removed when it expires; callers set `message` after sending it."""

    def __init__(self, signup_message_id: int):
        super().__init__(timeout=300)
        self.signup_message_id = signup_message_id
        self.message: discord.WebhookMessage | discord.InteractionMessage | None = None

    async def on_timeout(self):
        self.stop()
        async with client.get_raid_lock(self.signup_message_id):
            message, self.message = self.message, None
        if message is None:
            return
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            logger.exception("Could not close expired picker for roster %s", self.signup_message_id)


class JobChoiceView(PickerView):
    def __init__(self, signup_message_id: int, user_id: int, role_key: str):
        super().__init__(signup_message_id)
        self.user_id = user_id
        self.role_key = role_key
        self.jobs = config.compatible_jobs(role_key)
        self.menu = discord.ui.Select(
            placeholder="Which job will you play?", min_values=1, max_values=1,
            options=[discord.SelectOption(label=job, value=job) for job in self.jobs],
            custom_id=f"job:{signup_message_id}:{user_id}:{role_key}",
        )
        self.menu.callback = self.choose_callback
        self.add_item(self.menu)

    async def choose_callback(self, interaction: discord.Interaction):
        await self.set_job(interaction, self.menu.values[0])

    async def set_job(self, interaction: discord.Interaction, job: str):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This job picker is not yours.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=False)
        async with client.get_raid_lock(self.signup_message_id):
            raid = await storage.fetch_signup(self.signup_message_id)
            if roster.raid_is_closed(raid):
                await interaction.followup.send("This raid is no longer accepting job changes.", ephemeral=True)
                return
            if raid["locked"]:
                await interaction.followup.send("This roster is locked.", ephemeral=True)
                return
            if self.is_finished():
                await interaction.followup.send("This job picker is closed. Use the Job button to reopen it.", ephemeral=True)
                return
            player = raid["signups"].get(self.role_key)
            valid_jobs = set(config.compatible_jobs(self.role_key))
            if not player or player.get("user_id") != self.user_id:
                await interaction.followup.send("Your signup changed. Use the Job button to choose again.", ephemeral=True)
                return
            if job not in self.jobs or job not in valid_jobs:
                await interaction.followup.send("That job does not fit your selected role.", ephemeral=True)
                return
            player["job"] = job
            await storage.save_raid_state(raid)
            warnings = [] if await update_raid_messages(interaction.channel, raid) else [ROSTER_REFRESH_WARNING]
            self.stop()
        message = f"Job saved: **{job}**. Do you still need the mount?"
        view = MountNeedView(self.signup_message_id, self.user_id)
        view.message = await interaction.edit_original_response(
            content=roster.with_warnings(message, warnings), view=view,
        )


class MountNeedView(PickerView):
    def __init__(self, signup_message_id: int, user_id: int):
        super().__init__(signup_message_id)
        self.user_id = user_id
        self.add_mount_button(True)
        self.add_mount_button(False)

    def add_mount_button(self, needs_mount: bool):
        button = discord.ui.Button(
            label="Yes" if needs_mount else "No",
            style=discord.ButtonStyle.success if needs_mount else discord.ButtonStyle.secondary,
            custom_id=f"mount:{self.signup_message_id}:{self.user_id}:{int(needs_mount)}",
        )
        button.callback = self.create_mount_callback(needs_mount)
        self.add_item(button)

    def create_mount_callback(self, needs_mount: bool):
        async def callback(interaction: discord.Interaction):
            await self.set_mount_status(interaction, needs_mount)

        return callback

    async def set_mount_status(self, interaction: discord.Interaction, needs_mount: bool):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This mount picker is not yours.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=False)
        async with client.get_raid_lock(self.signup_message_id):
            raid = await storage.fetch_signup(self.signup_message_id)
            if not raid:
                await interaction.followup.send("I could not find this raid signup anymore.", ephemeral=True)
                return

            if roster.raid_is_closed(raid):
                await interaction.followup.send("This raid is completed or awaiting cleanup.", ephemeral=True)
                return

            updated = False
            for player in raid["signups"].values():
                if player.get("user_id") == interaction.user.id:
                    player["needs_mount"] = needs_mount
                    updated = True
                    break

            standby_entry = raid["standby"].get(str(interaction.user.id))
            if standby_entry:
                standby_entry["needs_mount"] = needs_mount
                updated = True

            if not updated:
                await interaction.followup.send("You are not on this roster or standby list anymore.", ephemeral=True)
                return

            await storage.save_raid_state(raid)
            warnings = [] if await update_raid_messages(interaction.channel, raid) else [ROSTER_REFRESH_WARNING]
            self.stop()
        result = "Needs Mount" if needs_mount else "Doesn't Need Mount"
        message = f"Mount status saved: **{result}**."
        await interaction.edit_original_response(content=roster.with_warnings(message, warnings), view=None)


def standby_panel_text(raid: dict, roles: list[str]) -> str:
    selected = roster.standby_role_text(roles) if roles else "None"
    return (
        f"Standby roles for **{roster.raid_title(raid)}**: **{selected}**\n"
        "Toggle any roles you can cover, then press **Confirm Standby** to save. "
        "Confirm with no roles selected to leave standby. This picker expires after 5 minutes without a click; "
        "closing it or letting it expire keeps your saved roles unchanged."
    )


class StandbyRoleView(ErrorHandledView):
    def __init__(self, signup_message_id: int, user_id: int, roles: list[str] | None = None):
        super().__init__(timeout=300)
        self.signup_message_id = signup_message_id
        self.user_id = user_id
        self.message: discord.WebhookMessage | discord.InteractionMessage | None = None
        self.roles = roster.normalize_standby_roles(roles or [])
        self.add_role_buttons()
        self.add_confirm_button()
        self.add_clear_button()

    async def on_timeout(self):
        self.stop()
        async with client.get_raid_lock(self.signup_message_id):
            message, self.message = self.message, None
        if message is None:
            return
        try:
            await message.edit(
                content="This standby picker expired. Open Standby again on the roster. Your saved choices are unchanged.",
                view=None,
            )
        except discord.HTTPException:
            logger.exception("Could not close expired standby picker for roster %s", self.signup_message_id)

    def add_role_buttons(self):
        for role_name in STANDBY_CHOICES:
            button = discord.ui.Button(
                label=role_name,
                style=discord.ButtonStyle.primary if role_name in self.roles else discord.ButtonStyle.secondary,
                custom_id=f"standby:{self.signup_message_id}:{self.user_id}:{role_name}",
                row=0,
            )
            button.callback = self.create_toggle_callback(role_name)
            self.add_item(button)

    def add_confirm_button(self):
        button = discord.ui.Button(
            label="Confirm Standby",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id=f"standby:{self.signup_message_id}:{self.user_id}:confirm",
            row=1,
        )
        button.callback = self.confirm_callback
        self.add_item(button)

    def add_clear_button(self):
        button = discord.ui.Button(
            label="Clear selections",
            emoji="🧹",
            style=discord.ButtonStyle.danger,
            custom_id=f"standby:{self.signup_message_id}:{self.user_id}:clear",
            row=1,
        )
        button.callback = self.clear_callback
        self.add_item(button)

    def create_toggle_callback(self, role_name: str):
        async def callback(interaction: discord.Interaction):
            await self.toggle_role(interaction, role_name)

        return callback

    async def fetch_editable_raid(self, interaction: discord.Interaction):
        if self.is_finished():
            await interaction.followup.send("This standby picker is closed. Open Standby again to make changes.", ephemeral=True)
            return None
        raid = await storage.fetch_signup(self.signup_message_id)
        if not raid:
            await interaction.followup.send("I could not find this raid signup anymore.", ephemeral=True)
        elif roster.raid_is_closed(raid):
            await interaction.followup.send("This raid is closed.", ephemeral=True)
        elif raid["locked"]:
            await interaction.followup.send("This roster is locked.", ephemeral=True)
        elif roster.user_is_signed_up(raid, interaction.user.id):
            await interaction.followup.send("You already have a main role. Resign first if you want to move to standby.", ephemeral=True)
        else:
            return raid
        return None

    async def toggle_role(self, interaction: discord.Interaction, role_name: str):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This standby picker is not yours.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=False)
        if role_name not in STANDBY_CHOICES:
            await interaction.followup.send("Choose one of the available standby categories.", ephemeral=True)
            return
        async with client.get_raid_lock(self.signup_message_id):
            raid = await self.fetch_editable_raid(interaction)
            if not raid:
                return
            if role_name in self.roles:
                self.roles.remove(role_name)
            else:
                self.roles.append(role_name)
            self.update_selection_styles()
            self.message = await interaction.edit_original_response(content=standby_panel_text(raid, self.roles), view=self)

    async def confirm_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This standby picker is not yours.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=False)
        async with client.get_raid_lock(self.signup_message_id):
            raid = await self.fetch_editable_raid(interaction)
            if not raid:
                return

            user_key = str(interaction.user.id)
            saved_entry = raid["standby"].get(user_key)
            entry = None
            if self.roles:
                entry = {
                    "user_id": interaction.user.id,
                    "display_name": interaction.user.display_name,
                    "mention": interaction.user.mention,
                    "needs_mount": saved_entry.get("needs_mount") if saved_entry else None,
                    "roles": roster.normalize_standby_roles(self.roles),
                }
                raid["standby"][user_key] = entry
                await storage.save_raid_state(raid)
            elif roster.remove_user_from_standby(raid["standby"], interaction.user.id):
                await storage.save_raid_state(raid)
            warnings = []
            if (entry or saved_entry) and not await update_raid_messages(interaction.channel, raid):
                warnings.append(ROSTER_REFRESH_WARNING)
            self.message = None
            self.stop()

        message = f"Standby roles confirmed: **{roster.standby_role_text(entry['roles'])}**." if entry else "Standby cleared."
        await interaction.edit_original_response(content=roster.with_warnings(message, warnings), view=None)

    async def clear_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This standby picker is not yours.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=False)
        async with client.get_raid_lock(self.signup_message_id):
            raid = await self.fetch_editable_raid(interaction)
            if not raid:
                return
            self.roles.clear()
            self.update_selection_styles()
            self.message = await interaction.edit_original_response(content=standby_panel_text(raid, self.roles), view=self)


    def update_selection_styles(self):
        for button in self.children:
            if button.label in STANDBY_CHOICES:
                button.style = discord.ButtonStyle.primary if button.label in self.roles else discord.ButtonStyle.secondary


class RaidSignupView(ErrorHandledView):
    def __init__(self, raid: dict):
        super().__init__(timeout=None)
        self.signup_message_id = raid["signup_message_id"]
        self.add_role_buttons(raid)
        self.add_standby_button(raid)
        self.add_resign_button(raid)
        self.add_mount_button()
        self.add_job_button(raid)
        self.add_ready_button(raid)
        if roster.raid_is_closed(raid):
            for item in self.children:
                item.disabled = True

    def add_role_buttons(self, raid: dict):
        for index, role in enumerate(ROLES):
            button = discord.ui.Button(
                label=role.label,
                emoji=role.emoji,
                style=role.style,
                custom_id=f"raid_signup:{self.signup_message_id}:role:{role.key}",
                row=index // 2,
                disabled=raid["locked"] or role.key in raid["signups"],
            )
            button.callback = self.create_role_callback(role.key, role.label)
            self.add_item(button)

    def add_standby_button(self, raid: dict):
        button = discord.ui.Button(
            label="Standby",
            emoji="🕯️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"raid_signup:{self.signup_message_id}:standby",
            row=4,
            disabled=raid["locked"],
        )
        button.callback = self.standby_callback
        self.add_item(button)

    def add_resign_button(self, raid: dict):
        button = discord.ui.Button(
            label="Leave roster",
            emoji="🚪",
            style=discord.ButtonStyle.secondary,
            custom_id=f"raid_signup:{self.signup_message_id}:resign",
            row=4,
            disabled=raid["locked"],
        )
        button.callback = self.resign_callback
        self.add_item(button)

    def add_mount_button(self):
        button = discord.ui.Button(
            label="Mount Status",
            style=discord.ButtonStyle.secondary,
            custom_id=f"raid_signup:{self.signup_message_id}:mount",
            row=4,
        )
        button.callback = self.mount_callback
        self.add_item(button)

    def add_job_button(self, raid: dict):
        button = discord.ui.Button(
            label="Job", style=discord.ButtonStyle.secondary,
            custom_id=f"raid_signup:{self.signup_message_id}:job", row=4,
            disabled=raid["locked"],
        )
        button.callback = self.job_callback
        self.add_item(button)

    async def job_callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        raid = await storage.fetch_signup(self.signup_message_id)
        if roster.raid_is_closed(raid):
            await interaction.followup.send("This raid is completed or unavailable.", ephemeral=True)
            return
        if raid["locked"]:
            await interaction.followup.send("This roster is locked.", ephemeral=True)
            return
        role_key = next((key for key, player in raid["signups"].items()
                         if player.get("user_id") == interaction.user.id), None)
        if role_key is None:
            await interaction.followup.send("Choose an open roster role first, then pick the job you want to play.", ephemeral=True)
            return
        view = JobChoiceView(self.signup_message_id, interaction.user.id, role_key)
        view.message = await interaction.followup.send("Which job will you play?", view=view, ephemeral=True, wait=True)

    def add_ready_button(self, raid: dict):
        button = discord.ui.Button(
            label="Ready check", style=discord.ButtonStyle.secondary,
            custom_id=f"raid_signup:{self.signup_message_id}:ready", row=4,
            disabled=not raid.get("ready_check_started_at"),
        )
        button.callback = self.ready_callback
        self.add_item(button)

    async def ready_callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        raid = await storage.fetch_signup(self.signup_message_id)
        if roster.raid_is_closed(raid):
            await interaction.followup.send("This raid is completed or unavailable.", ephemeral=True)
            return
        if not raid.get("ready_check_started_at") or not roster.user_is_signed_up(raid, interaction.user.id):
            await interaction.followup.send("Ready checks are available to signed players after a leader starts one.", ephemeral=True)
            return
        view = ReadyCheckView(self.signup_message_id, raid["ready_check_started_at"])
        view.message = await interaction.followup.send(
            "Will you be ready for the raid?", view=view, ephemeral=True, wait=True,
        )

    async def mount_callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        raid = await storage.fetch_signup(self.signup_message_id)
        if not raid:
            await interaction.followup.send("I could not find this raid signup anymore.", ephemeral=True)
            return

        if roster.raid_is_closed(raid):
            await interaction.followup.send("This raid is completed or awaiting cleanup.", ephemeral=True)
            return

        if not roster.user_is_signed_up(raid, interaction.user.id) and str(interaction.user.id) not in raid["standby"]:
            await interaction.followup.send("You are not on this roster or standby list.", ephemeral=True)
            return

        view = MountNeedView(self.signup_message_id, interaction.user.id)
        view.message = await interaction.followup.send(
            "Do you still need the mount?", view=view, ephemeral=True, wait=True,
        )

    def create_role_callback(self, role_key: str, role_label: str):
        async def callback(interaction: discord.Interaction):
            await self.handle_role(interaction, role_key, role_label)

        return callback

    async def handle_role(self, interaction: discord.Interaction, role_key: str, role_label: str):
        await interaction.response.defer(ephemeral=True, thinking=False)

        async with client.get_raid_lock(self.signup_message_id):
            raid = await storage.fetch_signup(self.signup_message_id)
            if not raid:
                await interaction.followup.send("I could not find this raid signup anymore.", ephemeral=True)
                return

            if raid["locked"]:
                await interaction.followup.send("This roster is locked.", ephemeral=True)
                return

            if roster.raid_is_closed(raid):
                await interaction.followup.send("This raid is completed or awaiting cleanup.", ephemeral=True)
                return

            if role_key in raid["signups"]:
                if raid["signups"][role_key].get("user_id") == interaction.user.id:
                    await interaction.followup.send(f"You are already signed up as **{role_label}**.", ephemeral=True)
                    return
                await interaction.followup.send(
                    f"**{role_label}** is already taken. Use the **Standby** button if you can flex.",
                    ephemeral=True,
                )
                return

            user_id = interaction.user.id
            previous_role_key = None
            needs_mount = None
            job = None
            for existing_role_key, player in list(raid["signups"].items()):
                if player.get("user_id") == user_id:
                    previous_role_key = existing_role_key
                    needs_mount = player.get("needs_mount")
                    job = player.get("job")
                    del raid["signups"][existing_role_key]
                    break

            standby_entry = raid["standby"].get(str(user_id))
            if needs_mount is None and standby_entry:
                needs_mount = standby_entry.get("needs_mount")

            roster.remove_user_from_standby(raid["standby"], user_id)
            raid["signups"][role_key] = roster.player_from_user(interaction.user) | {
                "needs_mount": needs_mount,
                "job": job if job in config.compatible_jobs(role_key) else None,
            }
            await storage.save_raid_state(raid)

            warnings = []
            if isinstance(interaction.user, discord.Member):
                role_warning = await roles.add_raid_role(interaction.user, raid)
                if role_warning:
                    warnings.append(role_warning)

            if not await self.refresh_messages(interaction, raid):
                warnings.append(ROSTER_REFRESH_WARNING)

            if previous_role_key:
                previous_role_label = ROLE_LABELS.get(previous_role_key, previous_role_key)
                message = f"You moved from **{previous_role_label}** to **{role_label}**."
            else:
                message = f"You signed up as **{role_label}**."

        await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)
        view = JobChoiceView(self.signup_message_id, interaction.user.id, role_key)
        view.message = await interaction.followup.send(
            f"Which job will you play as **{role_label}**?", view=view, ephemeral=True, wait=True,
        )

    async def standby_callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        raid = await storage.fetch_signup(self.signup_message_id)
        if not raid:
            await interaction.followup.send("I could not find this raid signup anymore.", ephemeral=True)
            return

        if raid["locked"]:
            await interaction.followup.send("This roster is locked.", ephemeral=True)
            return

        if roster.raid_is_closed(raid):
            await interaction.followup.send("This raid is completed or awaiting cleanup.", ephemeral=True)
            return

        if roster.user_is_signed_up(raid, interaction.user.id):
            await interaction.followup.send(
                "You already have a main role. Resign first if you want to move to standby.",
                ephemeral=True,
            )
            return

        entry = raid["standby"].get(str(interaction.user.id))
        view = StandbyRoleView(self.signup_message_id, interaction.user.id, entry["roles"] if entry else [])
        view.message = await interaction.followup.send(
            standby_panel_text(raid, view.roles),
            view=view,
            ephemeral=True,
            wait=True,
        )

    async def resign_callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=False)

        async with client.get_raid_lock(self.signup_message_id):
            raid = await storage.fetch_signup(self.signup_message_id)
            if not raid:
                await interaction.followup.send("I could not find this raid signup anymore.", ephemeral=True)
                return

            if raid["locked"]:
                await interaction.followup.send("This roster is locked.", ephemeral=True)
                return

            if roster.raid_is_closed(raid):
                await interaction.followup.send("This raid is completed or awaiting cleanup.", ephemeral=True)
                return

            user_id = interaction.user.id
            removed_role_label = None

            for role_key, player in list(raid["signups"].items()):
                if player.get("user_id") == user_id:
                    del raid["signups"][role_key]
                    removed_role_label = ROLE_LABELS.get(role_key, role_key)
                    break

            removed_from_standby = roster.remove_user_from_standby(raid["standby"], user_id)

            if removed_role_label or removed_from_standby:
                await storage.save_raid_state(raid)

                warnings = []
                if removed_role_label and isinstance(interaction.user, discord.Member):
                    role_warning = await roles.remove_raid_role(interaction.user, raid)
                    if role_warning:
                        warnings.append(role_warning)

                if not await self.refresh_messages(interaction, raid):
                    warnings.append(ROSTER_REFRESH_WARNING)

                if removed_role_label and removed_from_standby:
                    message = "You have resigned from the roster entirely."
                elif removed_role_label:
                    message = f"You've resigned from the roster as **{removed_role_label}**."
                else:
                    message = "You have resigned from the standby list."

                await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)
                return

        await interaction.followup.send("You're not registered for any role or standby.", ephemeral=True)

    async def refresh_messages(self, interaction: discord.Interaction, raid: dict) -> bool:
        channel = interaction.channel
        if channel is None and raid.get("channel_id"):
            channel = client.bot.get_channel(raid["channel_id"])

        return await update_raid_messages(channel, raid)


class ReadyCheckView(PickerView):
    def __init__(self, signup_message_id: int, generation: int):
        super().__init__(signup_message_id)
        self.generation = generation
        for status, label in READY_STATUSES.items():
            button = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.success if status == "ready" else discord.ButtonStyle.secondary,
                custom_id=f"ready:{signup_message_id}:{generation}:{status}",
            )
            button.callback = self.create_status_callback(status)
            self.add_item(button)

    def create_status_callback(self, status: str):
        async def callback(interaction: discord.Interaction):
            await self.set_status(interaction, status)

        return callback

    async def set_status(self, interaction: discord.Interaction, status: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.is_finished():
            await interaction.followup.send("This picker is closed. Open Ready Check on the roster again.", ephemeral=True)
            return
        if status not in READY_STATUSES:
            await interaction.followup.send("That ready-check choice is not available.", ephemeral=True)
            return
        async with client.get_raid_lock(self.signup_message_id):
            raid = await storage.fetch_signup(self.signup_message_id)
            if roster.raid_is_closed(raid):
                await interaction.followup.send("This raid is no longer accepting ready-check answers.", ephemeral=True)
                return
            if raid.get("ready_check_started_at") != self.generation:
                await interaction.followup.send("This ready check has ended. Open the current Ready Check on the roster.", ephemeral=True)
                return
            player = next((p for p in raid["signups"].values() if p.get("user_id") == interaction.user.id), None)
            if player is None:
                await interaction.followup.send("Only players on this raid's main roster can answer its ready check.", ephemeral=True)
                return
            player["ready_status"] = status
            await storage.save_raid_state(raid)
            warnings = [] if await update_raid_messages(interaction.channel, raid) else [ROSTER_REFRESH_WARNING]
        message = f"Ready check saved: **{READY_STATUSES[status]}**."
        await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)
