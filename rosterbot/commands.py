import logging

import discord
from discord import app_commands

from . import client, posts, reminders, roles, roster, scheduling, storage, views
from .config import DEFAULT_NOTIFY_ROLE_NAME, DEFAULT_RAID_ROLE_NAME, PRESET_CHOICES, ROSTER_REFRESH_WARNING


logger = logging.getLogger(__name__)


def require_roster_manager(interaction: discord.Interaction) -> tuple[bool, str | None]:
    if not isinstance(interaction.user, discord.Member):
        return False, "I could not confirm your server permissions."

    permissions = interaction.permissions
    if permissions.manage_messages or permissions.administrator:
        return True, None

    return False, "You need Manage Messages permission to manage raid rosters."


async def resolve_raid_for_command(
    interaction: discord.Interaction,
    signup_message_id: str | None,
    *,
    allow_cleanup_pending: bool = False,
):
    if interaction.channel is None or interaction.guild is None:
        return None, "This command needs to be used in a server channel."

    if signup_message_id:
        try:
            message_id = int(signup_message_id.strip())
            if not 0 < message_id <= 2**63 - 1:
                raise ValueError
            raid = await storage.fetch_signup(message_id)
        except ValueError:
            return None, "That signup message ID does not look valid."
    else:
        raid = await storage.fetch_latest_signup_for_channel(interaction.channel_id)

    if not raid:
        return None, "I could not find a raid signup."

    if raid.get("channel_id") != interaction.channel_id:
        return None, "That signup belongs to a different channel."

    if roster.raid_is_closed(raid) and not allow_cleanup_pending:
        return None, "That raid's posts were deleted and role cleanup is pending. It will retry automatically; use a deletion command with its signup ID to retry now."

    return raid, None


async def begin_command(
    interaction: discord.Interaction,
    signup_message_id: str | None,
    *,
    manager: bool = True,
    allow_cleanup_pending: bool = False,
) -> dict | None:
    """Defer the reply, check Manage Messages, and find the roster; on failure, say why and return None."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    if manager:
        allowed, error = require_roster_manager(interaction)
        if not allowed:
            await interaction.followup.send(error, ephemeral=True)
            return None

    raid, error = await resolve_raid_for_command(
        interaction, signup_message_id, allow_cleanup_pending=allow_cleanup_pending,
    )
    if error:
        await interaction.followup.send(error, ephemeral=True)
        return None
    return raid


async def reload_raid(
    interaction: discord.Interaction,
    signup_message_id: int,
    *,
    missing: str,
    closed: str | None = None,
) -> dict | None:
    """Re-read the roster under the caller's lock.

    Replies with `missing` when the roster is gone, and with `closed` (or `missing`) when it is closed.
    """
    raid = await storage.fetch_signup(signup_message_id)
    if not raid:
        await interaction.followup.send(missing, ephemeral=True)
        return None
    if roster.raid_is_closed(raid):
        await interaction.followup.send(closed or missing, ephemeral=True)
        return None
    return raid


def reset_roster_state(raid: dict) -> None:
    raid["signups"] = {}
    raid["standby"] = {}
    raid["locked"] = False


@client.tree.command(name="raidsetup", description="Create a raid signup with an announcement message and notification ping")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(
    raid_name="Name of the raid",
    date="Date in Pacific Time: today, 5/25, May 25, or 2026-05-25. No year means this year.",
    time="Raid time in Pacific Time (PT), such as 20:00, 8:00 PM, or 8PM",
    meeting_server="Optional server/world where everyone should gather",
    message="Optional message sent with the notification ping",
    notify_role=f"Optional role to ping. Defaults to {DEFAULT_NOTIFY_ROLE_NAME}.",
    group="Optional group or team name, such as Group A",
)
async def raidsetup(
    interaction: discord.Interaction,
    raid_name: str,
    date: str,
    time: str,
    meeting_server: str | None = None,
    message: str | None = None,
    notify_role: discord.Role | None = None,
    group: str | None = None,
):
    await interaction.response.defer(ephemeral=True, thinking=True)
    allowed, error = require_roster_manager(interaction)
    if not allowed:
        await interaction.followup.send(error, ephemeral=True)
        return

    setup_message = roster.clean_setup_message(message) or roster.default_setup_message(raid_name)
    await posts.create_raid(
        interaction,
        raid_name,
        date,
        time,
        group_name=group,
        setup_message=setup_message,
        notify_role=notify_role,
        send_announcement=True,
        meeting_server=meeting_server,
    )


@client.tree.command(name="raidpreset", description="Create a raid signup from a preset raid name")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(
    preset="Preset raid",
    date="Date in Pacific Time: today, 5/25, May 25, or 2026-05-25. No year means this year.",
    time="Raid time in Pacific Time (PT), such as 20:00, 8:00 PM, or 8PM",
    group="Optional group or team name",
)
@app_commands.choices(preset=PRESET_CHOICES)
async def raidpreset(
    interaction: discord.Interaction,
    preset: app_commands.Choice[str],
    date: str,
    time: str,
    group: str | None = None,
):
    await interaction.response.defer(ephemeral=True, thinking=True)
    allowed, error = require_roster_manager(interaction)
    if not allowed:
        await interaction.followup.send(error, ephemeral=True)
        return

    await posts.create_raid(interaction, preset.value, date, time, group_name=group)


@client.tree.command(name="lockroster", description="Lock a roster so players cannot change roles")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def lockroster(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return

    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"],
            missing="That roster was deleted or moved; run the command again.", closed="This raid is being deleted; role cleanup is pending.",
        )
        if raid is None:
            return
        raid["locked"] = True
        await storage.save_raid_state(raid)
        warnings = [] if await views.update_raid_messages(interaction.channel, raid) else [ROSTER_REFRESH_WARNING]
    await interaction.followup.send(roster.with_warnings(f"Locked **{roster.raid_title(raid)}**.", warnings), ephemeral=True)


@client.tree.command(name="unlockroster", description="Unlock a roster so players can change roles again")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def unlockroster(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return

    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"],
            missing="That roster was deleted or moved; run the command again.", closed="This raid is being deleted; role cleanup is pending.",
        )
        if raid is None:
            return
        raid["locked"] = False
        await storage.save_raid_state(raid)
        warnings = [] if await views.update_raid_messages(interaction.channel, raid) else [ROSTER_REFRESH_WARNING]
    await interaction.followup.send(roster.with_warnings(f"Unlocked **{roster.raid_title(raid)}**.", warnings), ephemeral=True)


@client.tree.command(name="missingroles", description="Show open roles for a roster")
@app_commands.guild_only()
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def missingroles(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id, manager=False)
    if raid is None:
        return

    missing = roster.missing_role_labels(raid["signups"])
    await interaction.followup.send(
        f"Missing roles for **{roster.raid_title(raid)}**: {', '.join(missing) if missing else 'none.'}",
        ephemeral=True,
    )


@client.tree.command(name="remindraid", description="Send a manual reminder to signed players")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def remindraid(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return

    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"],
            missing="That roster was deleted or moved; run the command again.", closed="This raid is being deleted; role cleanup is pending.",
        )
        if raid is None:
            return
        try:
            await reminders.send_reminder(interaction.channel, raid, "manual")
        except reminders.ReminderDeliveryError as error:
            if error.leftover_ids:
                message = (
                    "I could not post the whole reminder, and some reminder messages could not be removed. "
                    "Delete them by hand, check my channel permissions, and try again."
                )
            else:
                message = (
                    "I could not post the whole reminder, so I removed what was sent. "
                    "Check my channel permissions and try again."
                )
            await interaction.followup.send(message, ephemeral=True)
            return
    await interaction.followup.send("Reminder sent.", ephemeral=True)


@client.tree.command(name="roster", description="Export a copy-paste roster")
@app_commands.guild_only()
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def roster_command(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id, manager=False)
    if raid is None:
        return

    for chunk in roster.chunk_text_lines(roster.roster_export_text(raid)):
        await interaction.followup.send(f"```text\n{chunk}\n```", ephemeral=True)


@client.tree.command(name="raidrole", description="Set the Discord role assigned to signed players")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True, manage_roles=True)
@app_commands.describe(
    role="Dedicated Discord role to assign to signed players",
    signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.",
)
async def raidrole(
    interaction: discord.Interaction,
    role: discord.Role,
    signup_message_id: str | None = None,
):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return

    if not interaction.user.guild_permissions.manage_roles:
        await interaction.followup.send("You need Manage Roles permission to choose a signup role.", ephemeral=True)
        return
    if interaction.user.id != interaction.guild.owner_id and role >= interaction.user.top_role:
        await interaction.followup.send("Choose a role below your highest server role.", ephemeral=True)
        return

    safety_error = roles.raid_role_safety_error(role)
    if safety_error:
        await interaction.followup.send(safety_error, ephemeral=True)
        return

    bot_member = interaction.guild.me
    if bot_member is None or role >= bot_member.top_role:
        await interaction.followup.send(
            "I cannot manage that role. Choose a regular role below my bot role in the server role list.",
            ephemeral=True,
        )
        return

    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"],
            missing="That roster was deleted or moved; run the command again.", closed="This raid is being deleted; role cleanup is pending.",
        )
        if raid is None:
            return
        warnings = []
        old_role = roles.raid_role_for_guild(interaction.guild, raid)
        old_role_raid = raid.copy()

        raid["raid_role_id"] = role.id
        raid["raid_role_name"] = role.name
        await storage.save_raid_state(raid)

        for player in raid["signups"].values():
            try:
                member = await client.fetch_guild_member(interaction.guild, player.get("user_id"))
            except discord.HTTPException:
                logger.exception("Could not fetch guild member %s for raid role change", player.get("user_id"))
                if player.get("user_id"):
                    await roles.queue_role_change(interaction.guild, player["user_id"], role, old_role, raid)
                warnings.append("I could not check one or more saved players, so their raid roles may still need updating.")
                continue
            if member:
                warning = await roles.add_raid_role(member, raid)
                if warning:
                    warnings.append(warning)
                    await roles.queue_role_change(interaction.guild, member.id, role, old_role, raid)
                if warning is None and old_role and old_role.id != role.id:
                    warning = await roles.remove_raid_role(member, old_role_raid)
                    if warning:
                        warnings.append(warning)

        if not await views.update_raid_messages(interaction.channel, raid):
            warnings.append(ROSTER_REFRESH_WARNING)

    await interaction.followup.send(
        roster.with_warnings(f"Raid role set to {role.mention} for **{roster.raid_title(raid)}**.", warnings), ephemeral=True,
    )


async def restore_raid_roles(guild: discord.Guild, raid: dict) -> list[str]:
    """Give every signed player the raid role; the caller holds the roster's lock."""
    warnings = []
    role = roles.raid_role_for_guild(guild, raid)
    for player in raid["signups"].values():
        user_id = player.get("user_id")
        if not user_id:
            continue
        try:
            member = await client.fetch_guild_member(guild, user_id)
        except discord.HTTPException:
            if role is not None:
                await roles.queue_role_update(
                    guild.id, user_id, role.id, role.name, "add", f"Repair {roster.raid_title(raid)}",
                )
                warnings.append("I could not check a player's server membership; the role update remains saved for retry.")
            else:
                warnings.append("I could not check a player's server membership.")
            continue
        if member is not None:
            warning = await roles.add_raid_role(member, raid)
            if warning:
                warnings.append(warning)
    return warnings


@client.tree.command(name="repairraid", description="Repair raid posts and retry saved role updates")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def repairraid(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return
    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"], missing="That raid was deleted or is awaiting deletion cleanup.",
        )
        if raid is None:
            return
        old_id = raid["signup_message_id"]
        warnings = await posts.repair_raid_messages(interaction.channel, raid)
        new_id = raid["signup_message_id"]
        if new_id == old_id:
            warnings.extend(await restore_raid_roles(interaction.guild, raid))
        else:
            # Buttons on the new post use its ID, so the roles need that lock and the roster as saved now.
            async with client.get_raid_lock(new_id):
                current = await storage.fetch_signup(new_id)
                if not roster.raid_is_closed(current):
                    warnings.extend(await restore_raid_roles(interaction.guild, current))
        warnings.extend(await roles.retry_pending_role_updates(interaction.guild.id))
    message = f"Checked posts and roles for **{roster.raid_title(raid)}**."
    if warnings:
        message = roster.with_warnings(message, warnings)
    else:
        message += " Repairs are complete."
    await interaction.followup.send(message, ephemeral=True)


@client.tree.command(name="bumproster", description="Move the roster post to the bottom of the channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def bumproster(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return

    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"],
            missing="That roster was deleted or moved; run the command again.", closed="This raid is being deleted; role cleanup is pending.",
        )
        if raid is None:
            return

        warnings = await posts.repair_raid_messages(interaction.channel, raid, repost=True)

    message = f"Bumped **{roster.raid_title(raid)}**. New signup message ID: `{raid['signup_message_id']}`."
    await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)


@client.tree.command(name="clearroster", description="Clear a raid roster and remove assigned raid roles")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def clearroster(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return

    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(
            interaction, raid["signup_message_id"],
            missing="That roster was deleted or moved; run the command again.",
            closed="This raid is being deleted; role cleanup is pending.",
        )
        if raid is None:
            return
        signed_players = list(raid["signups"].values())
        reset_roster_state(raid)
        raid["ready_check_started_at"] = None
        await storage.save_raid_state(raid)

        warnings = []
        for player in signed_players:
            warning = await roles.remove_raid_role_from_player(interaction.guild, raid, player)
            if warning:
                warnings.append(warning)

        if not await views.update_raid_messages(interaction.channel, raid):
            warnings.append(ROSTER_REFRESH_WARNING)

    await interaction.followup.send(roster.with_warnings(f"Cleared **{roster.raid_title(raid)}**.", warnings), ephemeral=True)


async def delete_raid_command(interaction: discord.Interaction, signup_message_id: str | None):
    raid = await begin_command(interaction, signup_message_id, allow_cleanup_pending=True)
    if raid is None:
        return

    deleted, warnings = await posts.delete_raid_for_command(interaction, raid)
    message = f"Deleted **{roster.raid_title(raid)}**." if deleted else f"Could not fully delete **{roster.raid_title(raid)}**."
    await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)


@client.tree.command(name="deleteroster", description="Clear a roster, remove raid roles, and delete bot posts")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def deleteroster(interaction: discord.Interaction, signup_message_id: str | None = None):
    await delete_raid_command(interaction, signup_message_id)


@client.tree.command(name="deleteraid", description="Delete a raid signup, roster post, and database entry")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def deleteraid(interaction: discord.Interaction, signup_message_id: str | None = None):
    await delete_raid_command(interaction, signup_message_id)


@client.tree.command(name="help", description="Show the raid signup bot commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="RosterBot Coordinator Help",
        description=(
            "Use this bot to create FFXIV raid signups, assign one player per role, "
            "track standby players, send reminders, and keep the roster readable."
        ),
        color=0x5865F2,
    )
    embed.add_field(
        name="/raidsetup",
        value=(
            "Creates a raid signup and sends a separate announcement message "
            f"that pings `{DEFAULT_NOTIFY_ROLE_NAME}` by default. This ping role is only notified; players still "
            f"only receive `{DEFAULT_RAID_ROLE_NAME}` when they pick a roster role. `meeting_server` is shown on "
            "the roster card, in the early reminder, and in `/remindraid`. Requires Manage Messages; pinging a nonmentionable role also requires Mention Everyone."
        ),
        inline=False,
    )
    embed.add_field(
        name="/raidpreset",
        value=(
            "Creates a signup and roster using a preset raid name, such as Everkeep EX, M4S, or FRU. "
            "For an announcement ping and meeting server, use `/raidsetup`. Requires Manage Messages."
        ),
        inline=False,
    )
    embed.add_field(
        name="Dates and Times",
        value=(
            "Enter dates and times in Pacific Time (PT). `today` uses the Pacific calendar date. "
            "A date without a year, such as `10/24`, uses the current year. "
            "Past dates/times return an error; include the year to schedule for a later year. "
            "Posted Discord timestamps display in each viewer's timezone."
        ),
        inline=False,
    )
    embed.add_field(
        name="Buttons",
        value=(
            "Role buttons claim open roles. Filled roles are locked. `Standby` lets unsigned players "
            "select any combination of Tank, Healer, Melee DPS, and Range DPS. `Leave roster` removes you from both the main roster "
            "and standby, then reopens your main-party spot. "
            "Main roster players receive the configured raid role."
            " Pick a job from the clickable role-specific menu, then answer the mount question. "
            "Use `Job` or `Mount Status` to change those details later."
        ),
        inline=False,
    )
    embed.add_field(
        name="Standby List",
        value=(
            "Click `Standby`, toggle every role type you can cover, then press `Confirm Standby`. "
            "Changes are saved only on confirmation; closing the picker keeps your saved roles. "
            "Clear selections edits only the draft. No job choice is needed for standby. "
            "Reminders ping everyone on standby while a slot is open and the roster is unlocked."
        ),
        inline=False,
    )
    embed.add_field(
        name="/lockroster and /unlockroster",
        value=(
            "Locks or unlocks a roster. Locked rosters stop role changes, job changes, standby changes, and resigns. "
            "Mount Status and ready-check answers still work. Requires Manage Messages."
        ),
        inline=False,
    )
    embed.add_field(
        name="/clearroster, /deleteroster, and /deleteraid",
        value=(
            "`/clearroster` removes assigned raid roles and resets the roster while keeping the bot posts. "
            "`/deleteroster` removes assigned raid roles, deletes the signup and roster posts, "
            "and removes the saved roster. "
            "`/deleteraid` is an alias for `/deleteroster`. Both include the announcement post. Requires Manage Messages."
        ),
        inline=False,
    )
    embed.add_field(
        name="/bumproster",
        value=(
            "Deletes the old roster post and reposts the same current roster at the bottom of the channel. "
            "The saved roster data stays intact; its signup message ID changes. Requires Manage Messages."
        ),
        inline=False,
    )
    embed.add_field(
        name="/missingroles and /roster",
        value=(
            "`/missingroles` shows open slots. `/roster` gives a copy-paste roster export. "
            "Both default to the newest signup in the channel."
        ),
        inline=False,
    )
    embed.add_field(
        name="/remindraid",
        value=(
            "Sends a manual reminder message that pings this roster's signed players, "
            "plus standby players while a slot is open and the roster is unlocked. "
            "Requires Manage Messages."
        ),
        inline=False,
    )
    embed.add_field(
        name="/raidrole",
        value=(
            "Sets the dedicated Discord role assigned to signed players for an existing roster. "
            "Requires Manage Messages and Manage Roles. Choose an ordinary role below your highest role "
            "and the bot's role. The server owner is exempt from the caller hierarchy check."
        ),
        inline=False,
    )
    embed.add_field(
        name="Reminders",
        value=(
            "The early reminder uses the longest available reminder window: "
            "24 hours, otherwise 12 hours, otherwise 8 hours, otherwise 6 hours before raid time. "
            "Early reminders and the five-minute reminder ping signed players, plus standby players while a slot is open "
            "and the roster is unlocked. The five-minute reminder deletes when the raid starts. "
            "The roster and tracked posts auto-delete two hours after start. "
            "Failed role updates are saved and retried automatically, waiting longer after repeated failures. "
            "`/repairraid` retries immediately. The bot must be running."
        ),
        inline=False,
    )
    embed.add_field(
        name="Edit, check readiness, and repair",
        value=(
            "`/editraid` changes details without losing players; provide both date and time to reschedule. "
            "`/readycheck` asks signed players to mark Ready, Running late, or Cannot attend. "
            "`/repairraid` rebuilds missing posts and retries role updates. These commands require Manage Messages."
        ),
        inline=False,
    )
    embed.add_field(
        name="Targeting Older Rosters",
        value=(
            "Most management commands accept `signup_message_id`. Leave it blank to use the newest signup "
            "in the channel, or paste the ID from the signup embed footer to target a specific roster."
        ),
        inline=False,
    )
    embed.set_footer(text="This help message is only visible to you.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def start_ready_check(interaction: discord.Interaction, raid: dict) -> list[str]:
    generation = max(scheduling.now(), (raid.get("ready_check_started_at") or 0) + 1)
    raid["ready_check_started_at"] = generation
    for player in raid["signups"].values():
        player["ready_status"] = None
    await storage.save_raid_state(raid)
    warnings = []
    roster_url = roster.raid_link(raid, interaction.guild.id)
    try:
        await interaction.channel.send(
            f"Ready check for **{roster.raid_title(raid)}**. {roster.signed_player_mentions(raid['signups'])}\n"
            f"Use **Ready Check** on the [roster]({roster_url}) to choose Ready, Running late, or Cannot attend.",
            allowed_mentions=roster.mentions_for(raid["signups"].values()),
        )
    except discord.HTTPException:
        logger.exception("Could not post ready check for %s", raid["signup_message_id"])
        warnings.append("The ready check was started, but I could not post its announcement. Players can use Ready Check on the roster.")
    if not await views.update_raid_messages(interaction.channel, raid):
        warnings.append(ROSTER_REFRESH_WARNING)
    return warnings


@client.tree.command(name="editraid", description="Edit a raid without losing signups; provide both date and time to reschedule")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(
    signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.",
    raid_name="New raid name",
    date="New Pacific date; also provide time",
    time="New Pacific time; also provide date",
    meeting_server="New meeting world/server; use - to clear",
    group="New group name; use - to clear",
)
async def editraid(
    interaction: discord.Interaction,
    signup_message_id: str | None = None,
    raid_name: str | None = None,
    date: str | None = None,
    time: str | None = None,
    meeting_server: str | None = None,
    group: str | None = None,
):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return
    if all(value is None for value in (raid_name, date, time, meeting_server, group)):
        await interaction.followup.send("Choose at least one field to update.", ephemeral=True)
        return
    if (date is None) != (time is None):
        await interaction.followup.send("Provide both date and time when changing the schedule. Both use Pacific Time.", ephemeral=True)
        return
    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(interaction, raid["signup_message_id"], missing="Only an active raid can be edited.")
        if raid is None:
            return
        try:
            changes = {}
            if raid_name is not None:
                name = roster.clean_short_text(raid_name, "Raid name", 100)
                if not name:
                    raise ValueError("Raid name cannot be blank.")
                changes["raid_name"] = name
            if meeting_server is not None:
                changes["meeting_server"] = roster.clean_short_text(None if meeting_server.strip() == "-" else meeting_server, "Meeting server", 100)
            if group is not None:
                changes["group_name"] = roster.clean_short_text(None if group.strip() == "-" else group, "Group name", 50)
            if date is not None:
                scheduled_at = scheduling.parse_future_raid_time(date, time)
                changes.update(date=date.strip(), time=time.strip(), scheduled_at=scheduled_at)
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        schedule_changed = changes.get("scheduled_at", raid.get("scheduled_at")) != raid.get("scheduled_at")
        if schedule_changed and not await posts.delete_start_reminders(interaction.channel, raid):
            await interaction.followup.send(
                "I could not delete the existing raid reminder, so the schedule was not changed. Check my channel permissions and try again.",
                ephemeral=True,
            )
            return
        raid.update(changes)
        if schedule_changed:
            raid["reminders_sent"] = {}
            raid["reminder_offset"] = scheduling.choose_reminder_offset(raid["scheduled_at"])
            raid["ready_check_started_at"] = None
            for player in raid["signups"].values():
                player["ready_status"] = None
        await storage.save_raid_state(raid)
        warnings = []
        if schedule_changed:
            try:
                await interaction.channel.send(
                    f"Schedule updated for **{roster.raid_title(raid)}**: <t:{raid['scheduled_at']}:F> "
                    f"(<t:{raid['scheduled_at']}:R>).\n{roster.signed_player_mentions(raid['signups'])}",
                    allowed_mentions=roster.mentions_for(raid["signups"].values()),
                )
            except discord.HTTPException:
                logger.exception("Could not announce schedule change for %s", raid["signup_message_id"])
                warnings.append("The new schedule was saved, but I could not announce it.")
        if not await views.update_raid_messages(interaction.channel, raid):
            warnings.append(ROSTER_REFRESH_WARNING)
    message = f"Updated **{roster.raid_title(raid)}** without changing its signups."
    await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)


@client.tree.command(name="readycheck", description="Ask this raid's signed players whether they are ready")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(signup_message_id="Optional signup message ID. Leave blank for newest signup in this channel.")
async def readycheck(interaction: discord.Interaction, signup_message_id: str | None = None):
    raid = await begin_command(interaction, signup_message_id)
    if raid is None:
        return
    async with client.get_raid_lock(raid["signup_message_id"]):
        raid = await reload_raid(interaction, raid["signup_message_id"], missing="Only an active raid can start a ready check.")
        if raid is None:
            return
        if not raid["signups"]:
            await interaction.followup.send("There are no signed players to ready-check yet.", ephemeral=True)
            return
        warnings = await start_ready_check(interaction, raid)
    message = "Ready check started. Players can update their answer from the roster."
    await interaction.followup.send(roster.with_warnings(message, warnings), ephemeral=True)


@client.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = error.original if isinstance(error, app_commands.CommandInvokeError) else error
    command_name = interaction.command.name if interaction.command else "unknown"
    if views.is_expired_interaction(original):
        logger.warning("Expired command interaction for %s (10062); response skipped", command_name)
        return
    logger.error(
        "Application command failed: %s",
        command_name,
        exc_info=(type(original), original, original.__traceback__),
    )

    if isinstance(original, discord.Forbidden):
        message = "I am missing a Discord permission needed for that command. Please check my channel permissions."
    else:
        message = "Something went wrong while running that command. Please try again."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as report_error:
        logger.warning("Could not report an application command error: %r", report_error)
