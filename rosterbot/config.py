from typing import NamedTuple

import discord
from discord import app_commands


DEFAULT_RAID_ROLE_NAME = "FFXIVActiveRoster"
DEFAULT_NOTIFY_ROLE_NAME = "FFXIV Raid"
DEFAULT_TIMEZONE_NAME = "PT"
UNSAFE_RAID_ROLE_PERMISSIONS = discord.Permissions(
    administrator=True,
    kick_members=True,
    ban_members=True,
    manage_channels=True,
    manage_guild=True,
    view_audit_log=True,
    manage_messages=True,
    mention_everyone=True,
    view_guild_insights=True,
    mute_members=True,
    deafen_members=True,
    move_members=True,
    manage_nicknames=True,
    manage_roles=True,
    manage_webhooks=True,
    manage_expressions=True,
    manage_events=True,
    manage_threads=True,
    moderate_members=True,
    view_creator_monetization_analytics=True,
    pin_messages=True,
    bypass_slowmode=True,
)

STANDBY_CHOICES = ["Tank", "Healer", "Melee DPS", "Range DPS"]

PRESET_CHOICES = [
    app_commands.Choice(name="Everkeep EX", value="Everkeep EX"),
    app_commands.Choice(name="M1S", value="AAC Light-heavyweight M1 Savage"),
    app_commands.Choice(name="M2S", value="AAC Light-heavyweight M2 Savage"),
    app_commands.Choice(name="M3S", value="AAC Light-heavyweight M3 Savage"),
    app_commands.Choice(name="M4S", value="AAC Light-heavyweight M4 Savage"),
    app_commands.Choice(name="FRU", value="Futures Rewritten Ultimate"),
]

PACIFIC_STANDARD_OFFSET = -8
PACIFIC_DAYLIGHT_OFFSET = -7

class RaidRole(NamedTuple):
    key: str
    label: str
    emoji: str
    style: discord.ButtonStyle
    section: str
    job_group: str


ROLES: tuple[RaidRole, ...] = (
    RaidRole("MT", "Main Tank", "🛡️", discord.ButtonStyle.primary, "Tanks", "Tank"),
    RaidRole("OT", "Off Tank", "🛡️", discord.ButtonStyle.primary, "Tanks", "Tank"),
    RaidRole("H1", "Healer 1", "✨", discord.ButtonStyle.success, "Healers", "Healer"),
    RaidRole("H2", "Healer 2", "✨", discord.ButtonStyle.success, "Healers", "Healer"),
    RaidRole("M1", "Melee 1", "⚔️", discord.ButtonStyle.danger, "DPS", "Melee"),
    RaidRole("M2", "Melee 2", "⚔️", discord.ButtonStyle.danger, "DPS", "Melee"),
    RaidRole("R1", "Ranged 1", "🏹", discord.ButtonStyle.danger, "DPS", "Ranged"),
    RaidRole("R2", "Ranged 2", "🏹", discord.ButtonStyle.danger, "DPS", "Ranged"),
)

ROLE_LABELS = {role.key: role.label for role in ROLES}
JOB_GROUPS = {
    "Tank": ("Paladin", "Warrior", "Dark Knight", "Gunbreaker"),
    "Healer": ("White Mage", "Scholar", "Astrologian", "Sage"),
    "Melee": ("Monk", "Dragoon", "Ninja", "Samurai", "Reaper", "Viper"),
    "Ranged": ("Bard", "Machinist", "Dancer", "Black Mage", "Summoner", "Red Mage", "Pictomancer"),
}
ALL_JOBS = frozenset(job for jobs in JOB_GROUPS.values() for job in jobs)


def compatible_jobs(role_key: str) -> tuple[str, ...]:
    return next((JOB_GROUPS[role.job_group] for role in ROLES if role.key == role_key), ())


REMINDER_WINDOWS = [
    (24 * 60 * 60, "24 hours"),
    (12 * 60 * 60, "12 hours"),
    (8 * 60 * 60, "8 hours"),
    (6 * 60 * 60, "6 hours"),
]
FIVE_MINUTE_REMINDER_SECONDS = 5 * 60
REMINDER_SELECTION_GRACE_SECONDS = 60
RAID_CLEANUP_SECONDS = 2 * 60 * 60
MAX_SCHEDULE_AHEAD_SECONDS = 366 * 24 * 60 * 60
DISTANT_SCHEDULE_ERROR = "Choose a raid time within the next year."
RETRY_BACKOFF_MAX_SECONDS = 6 * 60 * 60
DEPARTED_SERVER_RETENTION_SECONDS = 7 * 24 * 60 * 60

READY_STATUSES = {
    "ready": "Ready",
    "late": "Running late",
    "unavailable": "Cannot attend",
}

ROSTER_REFRESH_WARNING = "The changes were saved, but I could not update every raid post. Check my channel permissions."
MISSED_REMINDER_WARNING = "Skipped a due reminder for %s because the raid started before it could be sent"
