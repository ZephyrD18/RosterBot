import ast
import json
from collections.abc import Iterable

import discord

from .config import ALL_JOBS, READY_STATUSES, ROLE_LABELS, ROLES, STANDBY_CHOICES


def encode_json(value) -> str:
    return json.dumps(value, separators=(",", ":"))


def decode_json(raw: str | None, fallback):
    if not raw:
        return fallback

    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        try:
            value = ast.literal_eval(raw)
        except (SyntaxError, ValueError, TypeError, RecursionError):
            return fallback

    return value if isinstance(value, type(fallback)) else fallback


def normalize_player(player: dict) -> dict:
    user_id = player.get("user_id")
    if isinstance(user_id, str) and len(user_id) <= 20 and user_id.isascii() and user_id.isdecimal():
        user_id = int(user_id)
    if type(user_id) is not int or not 0 < user_id < 2**64:
        user_id = None

    display_name = player.get("display_name")
    if not isinstance(display_name, str) or not display_name:
        display_name = "Unknown"
    mention = player.get("mention")
    if user_id:
        mention = f"<@{user_id}>"
    elif not isinstance(mention, str) or not mention:
        mention = display_name
    needs_mount = player.get("needs_mount")
    job = player.get("job")
    ready_status = player.get("ready_status")
    return {
        "user_id": user_id,
        "display_name": display_name,
        "mention": mention,
        "needs_mount": needs_mount if type(needs_mount) is bool else None,
        "job": job if isinstance(job, str) and job in ALL_JOBS else None,
        "ready_status": ready_status if ready_status in ("ready", "late", "unavailable") else None,
    }


def decode_signups(raw: str | None) -> dict:
    value = decode_json(raw, {})
    normalized = {}
    for role_key, player in value.items():
        if role_key not in ROLE_LABELS:
            continue
        if isinstance(player, dict):
            normalized[role_key] = normalize_player(player)
        else:
            normalized[role_key] = {
                "user_id": None,
                "display_name": str(player),
                "mention": str(player),
                "needs_mount": None,
                "job": None,
                "ready_status": None,
            }
    return normalized


def decode_standby(raw: str | None) -> dict:
    value = decode_json(raw, {})
    standby = {}
    for user_id, entry in value.items():
        if not isinstance(entry, dict):
            continue

        saved_roles = entry.get("roles")
        if not isinstance(saved_roles, (list, tuple, set)):
            continue
        roles = normalize_standby_roles(saved_roles)
        if not roles:
            continue

        player = normalize_player({**entry, "user_id": user_id})
        if player["user_id"] is not None:
            standby[str(player["user_id"])] = {
                "user_id": player["user_id"],
                "display_name": player["display_name"],
                "mention": player["mention"],
                "needs_mount": player["needs_mount"],
                "roles": roles,
            }
    return standby


def decode_reminders(raw: str | None) -> dict:
    value = decode_json(raw, {})
    return {str(key): sent is True for key, sent in value.items()}


def player_from_user(user: discord.abc.User) -> dict:
    return {
        "user_id": user.id,
        "display_name": user.display_name,
        "mention": user.mention,
        "needs_mount": None,
        "job": None,
        "ready_status": None,
    }


def player_text(player: dict | None) -> str:
    if not player:
        return "OPEN"
    return player.get("mention") or player.get("display_name") or "Unknown"


def mount_text(player: dict | None) -> str:
    if not player or player.get("needs_mount") is None:
        return "Mount Unknown"

    return "Needs Mount" if player.get("needs_mount") else "Doesn't Need Mount"


def roster_player_text(player: dict | None) -> str:
    if not player:
        return "OPEN"

    job = player.get("job") or "Job not chosen"
    ready = READY_STATUSES.get(player.get("ready_status"))
    text = f"{player_text(player)} · {job} · {mount_text(player)}"
    return f"{text} · {ready}" if ready else text


def user_is_signed_up(raid: dict, user_id: int) -> bool:
    return any(player.get("user_id") == user_id for player in raid["signups"].values())


def remove_user_from_standby(standby: dict, user_id: int) -> bool:
    return standby.pop(str(user_id), None) is not None


def standby_role_text(roles: list[str]) -> str:
    roles = normalize_standby_roles(roles)
    if set(roles) == set(STANDBY_CHOICES):
        return "Any"

    return "/".join(role for role in STANDBY_CHOICES if role in roles)


def normalize_standby_roles(roles) -> list[str]:
    if not isinstance(roles, (list, tuple, set)):
        return []
    return [role for role in STANDBY_CHOICES if role in roles or (role in ("Melee DPS", "Range DPS") and "DPS" in roles)]


def is_valid_user_id(user_id) -> bool:
    return type(user_id) is int and 0 < user_id < 2**64


def raid_is_closed(raid: dict | None) -> bool:
    """True for a deleted roster or one whose posts are gone while role cleanup is pending."""
    return not raid or bool(raid.get("cleanup_pending"))


def is_recruiting(raid: dict) -> bool:
    return (
        any(role_key not in raid["signups"] for role_key in ROLE_LABELS)
        and not raid.get("locked")
        and not raid_is_closed(raid)
    )


def standby_to_ping(raid: dict) -> list[dict]:
    if not is_recruiting(raid):
        return []
    signed_ids = {player.get("user_id") for player in raid["signups"].values()}
    players = {}
    for entry in raid["standby"].values():
        user_id = entry.get("user_id")
        if is_valid_user_id(user_id) and user_id not in signed_ids:
            players.setdefault(user_id, entry)
    return list(players.values())


def mount_needed_count(raid: dict) -> int:
    return sum(player.get("needs_mount") is True for player in raid["signups"].values())


def missing_role_labels(signups: dict) -> list[str]:
    return [role.label for role in ROLES if role.key not in signups]


def fit_embed_lines(lines: list[str], empty_text: str) -> str:
    if not lines:
        return empty_text[:1024]

    visible_lines = []
    visible_length = 0
    for line in lines:
        remaining = len(lines) - len(visible_lines) - 1
        suffix = f"\n... and {remaining} more." if remaining else ""
        added_length = len(line) + bool(visible_lines)
        if visible_length + added_length + len(suffix) > 1024:
            break
        visible_lines.append(line)
        visible_length += added_length

    remaining = len(lines) - len(visible_lines)
    suffix = f"... and {remaining} more." if remaining else ""
    if visible_lines and suffix:
        suffix = "\n" + suffix
    return "\n".join(visible_lines) + suffix


def chunk_text_lines(text: str, max_length: int = 1900) -> list[str]:
    if max_length < 1:
        raise ValueError("Chunk length must be positive.")
    chunks = []
    current_lines = []
    current_length = 0
    for line in text.splitlines():
        if len(line) > max_length:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_length = 0
            parts = [line[index:index + max_length] for index in range(0, len(line), max_length)]
            chunks.extend(parts[:-1])
            line = parts[-1]
        added_length = len(line) + (1 if current_lines else 0)
        if current_lines and current_length + added_length > max_length:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_length = 0

        current_lines.append(line)
        current_length += len(line) + (1 if len(current_lines) > 1 else 0)

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks or [""]


def signed_player_mentions(signups: dict) -> str:
    mentions = [player_text(player) for player in signups.values()]
    return " ".join(mentions) if mentions else "No one is signed up yet."


def with_warnings(message: str, warnings: list[str]) -> str:
    return "\n".join([message, *dict.fromkeys(warnings)])


def mentions_for(players: Iterable[dict]) -> discord.AllowedMentions:
    user_ids = dict.fromkeys(player.get("user_id") for player in players)
    return discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=[discord.Object(id=user_id) for user_id in user_ids if is_valid_user_id(user_id)],
        replied_user=False,
    )


def reminder_text(raid: dict, kind: str, now: int, *, standby_players: list[dict],
                  include_signed_players: bool) -> str:
    title = raid_title(raid)
    if kind == "start":
        minutes = max(1, (raid["scheduled_at"] - now + 59) // 60)
        lines = [f"**{title} starts in {minutes} {'minute' if minutes == 1 else 'minutes'}!**"]
    elif kind == "early":
        lines = [f"Reminder: **{title}** starts <t:{raid['scheduled_at']}:R>.", schedule_text(raid, countdown=False)]
    elif kind == "manual":
        lines = [f"Raid reminder for **{title}**.", schedule_text(raid)]
    else:
        raise ValueError(f"Unknown reminder kind: {kind}")

    if include_signed_players:
        if kind != "start":
            lines.append(f"Ping: {signed_player_mentions(raid['signups'])}")
        elif raid["signups"]:
            lines.append(signed_player_mentions(raid["signups"]))
    recruiting = is_recruiting(raid)
    if recruiting:
        lines.extend(("There are still slots open to join!", f"Open: {', '.join(missing_role_labels(raid['signups']))}"))
    if standby_players:
        lines.append(" ".join(f"<@{player['user_id']}>" for player in standby_players) + " — snag a role!")
    link = raid_link(raid)
    if recruiting and link:
        lines.append(f"Choose a role and job: {link}")
    return "\n".join(lines)


def reminder_batches(raid: dict, kind: str, now: int) -> list[list[dict]]:
    signed = list(raid["signups"].values())
    batches = []
    current = []
    for player in standby_to_ping(raid):
        candidate = [*current, player]
        if current and (
            len(mentions_for([*signed, *candidate]).users) > 90
            or len(reminder_text(raid, kind, now, standby_players=candidate, include_signed_players=True)) > 1900
        ):
            batches.append(current)
            candidate = [player]
        current = candidate
    return [*batches, current]


def schedule_text(raid: dict, *, countdown: bool = True) -> str:
    meeting_text = f"\n**Meeting Server:** {raid['meeting_server']}" if raid.get("meeting_server") else ""
    if raid.get("scheduled_at"):
        countdown_text = f"\n**Countdown:** <t:{raid['scheduled_at']}:R>" if countdown else ""
        return f"**When:** <t:{raid['scheduled_at']}:F>{countdown_text}{meeting_text}"

    return f"**Date:** {raid['date']}\n**Gather Time:** {raid['time']}{meeting_text}"


def raid_title(raid: dict) -> str:
    group = f" [{raid['group_name']}]" if raid.get("group_name") else ""
    return f"{raid['raid_name']}{group}"


def raid_link(raid: dict, guild_id: int | None = None) -> str | None:
    """Jump URL for the signup post; guild_id stands in for rosters saved without one."""
    guild_id = raid.get("guild_id") or guild_id
    if not guild_id or not raid.get("channel_id"):
        return None
    return f"https://discord.com/channels/{guild_id}/{raid['channel_id']}/{raid['signup_message_id']}"


def default_setup_message(raid_name: str) -> str:
    return (
        f"Hey guys! This weekend will be **{raid_name}**! Please look at the appropriate forum channel "
        "for a guide or go in blind! Pick your role below and let's get this mount!"
    )


def clean_setup_message(message: str | None) -> str | None:
    if not message:
        return None

    cleaned = " ".join(message.strip().split())
    return cleaned[:1500] if cleaned else None


def clean_short_text(value: str | None, field_name: str, max_length: int) -> str | None:
    if not value:
        return None

    cleaned = " ".join(value.strip().split())
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name} must be {max_length} characters or fewer.")
    return cleaned or None


def roster_embed(raid: dict) -> discord.Embed:
    missing = missing_role_labels(raid["signups"])
    state = "Locked" if raid["locked"] else "Recruiting" if missing else "Full party"
    summary = (
        f"**{len(raid['signups'])}/8 signed up · {len(missing)} open · {len(raid['standby'])} standby**\n"
        f"**{state}**\n\n{schedule_text(raid)}"
        "\n\nChoose a role, pick your job, then answer the mount question."
    )
    if raid.get("ready_check_started_at"):
        ready = sum(player.get("ready_status") == "ready" for player in raid["signups"].values())
        summary += f"\n**Ready check:** {ready}/{len(raid['signups'])} ready"
    embed = discord.Embed(
        title=f"⚔️ {raid_title(raid)}",
        description=summary,
        color=0xC8A34D if not missing else 0x315DA8,
    )

    section_lines = {}
    for role in ROLES:
        player = raid["signups"].get(role.key)
        line = f"{role.emoji} **{role.label}:** {roster_player_text(player)}"
        section_lines.setdefault(role.section, []).append(line)

    for section, lines in section_lines.items():
        embed.add_field(name=section, value=fit_embed_lines(lines, "OPEN"), inline=False)
    standby_lines = [
        f"{player_text(entry)} · {standby_role_text(entry['roles'])}"
        for entry in raid["standby"].values()
    ]
    embed.add_field(
        name="Standby",
        value=fit_embed_lines(standby_lines, "No standby players."),
        inline=False,
    )
    players = list(raid["signups"].values())
    need = mount_needed_count(raid)
    have = sum(player.get("needs_mount") is False for player in players)
    unknown = len(players) - need - have
    embed.add_field(name="Mount status", value=f"Need: {need} · Have: {have} · Unanswered: {unknown}", inline=False)
    embed.set_footer(text=f"Signup message ID: {raid['signup_message_id']}")
    return embed


def roster_export_text(raid: dict) -> str:
    lines = [f"{raid_title(raid)}", f"When: <t:{raid['scheduled_at']}:F>" if raid.get("scheduled_at") else ""]
    for role in ROLES:
        player = raid["signups"].get(role.key)
        lines.append(f"{role.label}: {roster_player_text(player)}")
    missing = missing_role_labels(raid["signups"])
    lines.append(f"Missing: {', '.join(missing) if missing else 'None'}")
    if raid["standby"]:
        lines.append("Standby:")
        for entry in raid["standby"].values():
            lines.append(f"{player_text(entry)} · {standby_role_text(entry['roles'])}")
    lines.append(f"Mounts Needed: {mount_needed_count(raid)}")
    return "\n".join(line for line in lines if line)
