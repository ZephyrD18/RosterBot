import os
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from . import roster
from .config import (
    DEFAULT_RAID_ROLE_NAME,
    RAID_CLEANUP_SECONDS,
    REMINDER_SELECTION_GRACE_SECONDS,
    REMINDER_WINDOWS,
)


DB_PATH = str(Path(os.getenv("ROSTERBOT_DB_PATH", "raids.db")).expanduser())


@asynccontextmanager
async def connect_db():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        yield db


RAID_COLUMNS = """
    signup_message_id, roster_message_id, channel_id, raid_name, date, time,
    signups, standby, scheduled_at, timezone, locked, group_name,
    reminders_sent, reminder_offset, raid_role_id, raid_role_name,
    announcement_message_id, setup_message, notify_role_id, notify_role_name,
    meeting_server, cleanup_pending, guild_id, finished_at,
    ready_check_started_at, start_reminder_message_ids,
    cleanup_attempts, cleanup_retry_at, cleanup_failing_since
"""


async def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    async with connect_db() as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS signups (
                signup_message_id INTEGER PRIMARY KEY,
                roster_message_id INTEGER,
                channel_id INTEGER,
                raid_name TEXT NOT NULL,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                signups TEXT NOT NULL DEFAULT '{}',
                standby TEXT NOT NULL DEFAULT '{}',
                scheduled_at INTEGER,
                timezone TEXT,
                locked INTEGER NOT NULL DEFAULT 0,
                group_name TEXT,
                reminders_sent TEXT NOT NULL DEFAULT '{}',
                reminder_offset INTEGER,
                raid_role_id INTEGER,
                raid_role_name TEXT,
                announcement_message_id INTEGER,
                setup_message TEXT,
                notify_role_id INTEGER,
                notify_role_name TEXT,
                meeting_server TEXT,
                cleanup_pending INTEGER NOT NULL DEFAULT 0,
                guild_id INTEGER,
                finished_at INTEGER,
                ready_check_started_at INTEGER,
                start_reminder_message_ids TEXT NOT NULL DEFAULT '[]',
                cleanup_attempts INTEGER NOT NULL DEFAULT 0,
                cleanup_retry_at INTEGER,
                cleanup_failing_since INTEGER
            )
            """
        )

        async with db.execute("PRAGMA table_info(signups)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}

        if "message_id" in columns and "signup_message_id" not in columns:
            await db.execute("ALTER TABLE signups RENAME COLUMN message_id TO signup_message_id")
            columns.remove("message_id")
            columns.add("signup_message_id")

        migrations = (
            ("roster_message_id", "INTEGER"),
            ("channel_id", "INTEGER"),
            ("scheduled_at", "INTEGER"),
            ("timezone", "TEXT"),
            ("standby", "TEXT NOT NULL DEFAULT '{}'"),
            ("locked", "INTEGER NOT NULL DEFAULT 0"),
            ("group_name", "TEXT"),
            ("reminders_sent", "TEXT NOT NULL DEFAULT '{}'"),
            ("reminder_offset", "INTEGER"),
            ("raid_role_id", "INTEGER"),
            ("raid_role_name", "TEXT"),
            ("announcement_message_id", "INTEGER"),
            ("setup_message", "TEXT"),
            ("notify_role_id", "INTEGER"),
            ("notify_role_name", "TEXT"),
            ("meeting_server", "TEXT"),
            ("cleanup_pending", "INTEGER NOT NULL DEFAULT 0"),
            ("guild_id", "INTEGER"),
            ("finished_at", "INTEGER"),
            ("ready_check_started_at", "INTEGER"),
            ("start_reminder_message_ids", "TEXT NOT NULL DEFAULT '[]'"),
            ("cleanup_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("cleanup_retry_at", "INTEGER"),
            ("cleanup_failing_since", "INTEGER"),
        )
        for column_name, column_type in migrations:
            if column_name not in columns:
                await db.execute(f"ALTER TABLE signups ADD COLUMN {column_name} {column_type}")

        if "standby_offers" in columns:
            async with db.execute(
                "SELECT signup_message_id, standby_offers, start_reminder_message_ids FROM signups WHERE standby_offers != '{}'",
            ) as cursor:
                retired_offers = await cursor.fetchall()
            for message_id, raw_offers, raw_ids in retired_offers:
                ids = roster.decode_json(raw_ids, [])
                for offer in roster.decode_json(raw_offers, {}).values():
                    if isinstance(offer, dict):
                        ids.append(offer.get("message_id"))
                ids = list(dict.fromkeys(value for value in ids if type(value) is int and 0 < value < 2**63))
                await db.execute(
                    "UPDATE signups SET start_reminder_message_ids = ?, standby_offers = '{}' WHERE signup_message_id = ?",
                    (roster.encode_json(ids), message_id),
                )

        # Rosters finished under the retired completion feature are locked and their start time is moved
        # back, so the next reminder pass retires them through the normal cleanup path (posts deleted,
        # roles removed, row deleted).
        await db.execute(
            """
            UPDATE signups
            SET locked = 1,
                scheduled_at = MIN(COALESCE(scheduled_at, finished_at - ?), finished_at - ?),
                finished_at = NULL
            WHERE finished_at IS NOT NULL AND cleanup_pending = 0
            """,
            (RAID_CLEANUP_SECONDS, RAID_CLEANUP_SECONDS),
        )

        await db.execute(
            "CREATE INDEX IF NOT EXISTS signups_channel_latest ON signups(channel_id, signup_message_id DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS signups_scheduled ON signups(scheduled_at) WHERE scheduled_at IS NOT NULL"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS signups_cleanup ON signups(cleanup_pending) WHERE cleanup_pending = 1"
        )
        await init_role_recovery_db(db)
        await db.commit()


async def init_role_recovery_db(db):
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS role_retries (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role_id INTEGER NOT NULL,
            role_name TEXT NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('add', 'remove')),
            reason TEXT NOT NULL,
            replacement_role_id INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at INTEGER NOT NULL DEFAULT 0,
            failing_since INTEGER,
            PRIMARY KEY (guild_id, user_id, role_id)
        )
        """
    )
    async with db.execute("PRAGMA table_info(role_retries)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    for column_name, column_type in (
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("next_attempt_at", "INTEGER NOT NULL DEFAULT 0"),
        ("failing_since", "INTEGER"),
    ):
        if column_name not in columns:
            await db.execute(f"ALTER TABLE role_retries ADD COLUMN {column_name} {column_type}")


def raid_from_row(row) -> dict:
    raid = dict(row)
    raid["signups"] = roster.decode_signups(raid["signups"])
    raid["standby"] = roster.decode_standby(raid["standby"])
    raid["reminders_sent"] = roster.decode_reminders(raid["reminders_sent"])
    raid["start_reminder_message_ids"] = [
        message_id for message_id in roster.decode_json(raid["start_reminder_message_ids"], [])
        if type(message_id) is int and 0 < message_id < 2**63
    ]
    raid["locked"] = bool(raid["locked"])
    raid["cleanup_pending"] = bool(raid["cleanup_pending"])
    return raid


async def fetch_raids(where_sql: str, params: tuple = ()) -> list[dict]:
    """Load raids matching a fixed SQL condition; pass every value through params.

    where_sql may end with ORDER BY/LIMIT. It is always a constant from code, never user input.
    """
    async with connect_db() as db:
        async with db.execute(f"SELECT {RAID_COLUMNS} FROM signups WHERE {where_sql}", params) as cursor:
            return [raid_from_row(row) for row in await cursor.fetchall()]


async def fetch_signup(signup_message_id: int):
    raids = await fetch_raids("signup_message_id = ?", (signup_message_id,))
    return raids[0] if raids else None


async def fetch_latest_signup_for_channel(channel_id: int):
    raids = await fetch_raids(
        "channel_id = ? AND cleanup_pending = 0 ORDER BY signup_message_id DESC LIMIT 1",
        (channel_id,),
    )
    return raids[0] if raids else None


async def fetch_all_raids():
    return await fetch_raids("cleanup_pending = 0")


async def fetch_raids_for_role(role_id: int, role_name: str):
    return await fetch_raids(
        """
        cleanup_pending = 0 AND (
            raid_role_id = ? OR raid_role_name = ?
            OR ((raid_role_name IS NULL OR raid_role_name = '') AND ? = ?)
        )
        """,
        (role_id, role_name, role_name, DEFAULT_RAID_ROLE_NAME),
    )


async def fetch_scheduled_raids(now: int):
    return await fetch_raids(
        "cleanup_pending = 1 OR scheduled_at <= ?",
        (now + REMINDER_WINDOWS[0][0] + REMINDER_SELECTION_GRACE_SECONDS,),
    )


async def save_raid_state(raid: dict):
    async with connect_db() as db:
        cursor = await db.execute(
            """
            UPDATE signups
            SET roster_message_id = ?, signups = ?, standby = ?, locked = ?,
                group_name = ?, reminders_sent = ?, reminder_offset = ?,
                raid_role_id = ?, raid_role_name = ?, announcement_message_id = ?,
                setup_message = ?, notify_role_id = ?, notify_role_name = ?, meeting_server = ?,
                guild_id = COALESCE(?, guild_id), raid_name = ?, date = ?, time = ?,
                scheduled_at = ?, ready_check_started_at = ?, start_reminder_message_ids = ?
            WHERE signup_message_id = ? AND cleanup_pending = 0
            """,
            (
                raid.get("roster_message_id"),
                roster.encode_json(raid["signups"]),
                roster.encode_json(raid["standby"]),
                int(raid["locked"]),
                raid.get("group_name"),
                roster.encode_json(raid["reminders_sent"]),
                raid.get("reminder_offset"),
                raid.get("raid_role_id"),
                raid.get("raid_role_name"),
                raid.get("announcement_message_id"),
                raid.get("setup_message"),
                raid.get("notify_role_id"),
                raid.get("notify_role_name"),
                raid.get("meeting_server"),
                raid.get("guild_id"),
                raid["raid_name"],
                raid["date"],
                raid["time"],
                raid.get("scheduled_at"),
                raid.get("ready_check_started_at"),
                roster.encode_json(raid.get("start_reminder_message_ids", [])),
                raid["signup_message_id"],
            ),
        )
        if cursor.rowcount == 0:
            raise ValueError("That roster was deleted or is awaiting role cleanup.")
        await db.commit()


async def insert_raid(raid: dict) -> None:
    async with connect_db() as db:
        await db.execute(
            """
            INSERT INTO signups (
                signup_message_id, roster_message_id, channel_id, raid_name, date, time,
                signups, standby, scheduled_at, timezone, locked,
                group_name, reminders_sent, reminder_offset,
                raid_role_id, raid_role_name, announcement_message_id, setup_message,
                notify_role_id, notify_role_name, meeting_server, guild_id,
                ready_check_started_at, start_reminder_message_ids
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                raid["signup_message_id"],
                raid["roster_message_id"],
                raid["channel_id"],
                raid["raid_name"],
                raid["date"],
                raid["time"],
                roster.encode_json(raid["signups"]),
                roster.encode_json(raid["standby"]),
                raid["scheduled_at"],
                raid["timezone"],
                int(raid["locked"]),
                raid["group_name"],
                roster.encode_json(raid["reminders_sent"]),
                raid["reminder_offset"],
                raid["raid_role_id"],
                raid["raid_role_name"],
                raid["announcement_message_id"],
                raid["setup_message"],
                raid["notify_role_id"],
                raid["notify_role_name"],
                raid["meeting_server"],
                raid.get("guild_id"),
                raid.get("ready_check_started_at"),
                roster.encode_json(raid.get("start_reminder_message_ids", [])),
            ),
        )
        await db.commit()


async def save_reminder_state(raid: dict):
    """Save scheduler fields without overwriting newer roster selections."""
    async with connect_db() as db:
        await db.execute(
            """
            UPDATE signups
            SET reminders_sent = ?, reminder_offset = ?, start_reminder_message_ids = ?
            WHERE signup_message_id = ?
            """,
            (
                roster.encode_json(raid["reminders_sent"]),
                raid.get("reminder_offset"),
                roster.encode_json(raid.get("start_reminder_message_ids", [])),
                raid["signup_message_id"],
            ),
        )
        await db.commit()


async def delete_raid_row(signup_message_id: int):
    async with connect_db() as db:
        await db.execute("DELETE FROM signups WHERE signup_message_id = ?", (signup_message_id,))
        await db.commit()


async def mark_raid_cleanup_pending(raid: dict):
    async with connect_db() as db:
        await db.execute(
            "UPDATE signups SET cleanup_pending = 1, locked = 1 WHERE signup_message_id = ?",
            (raid["signup_message_id"],),
        )
        await db.commit()
    raid["cleanup_pending"] = True
    raid["locked"] = True


async def save_raid_guild(signup_message_id: int, guild_id: int) -> None:
    async with connect_db() as db:
        await db.execute(
            "UPDATE signups SET guild_id = ? WHERE signup_message_id = ? AND guild_id IS NULL",
            (guild_id, signup_message_id),
        )
        await db.commit()


async def raids_missing_guild() -> list[tuple[int, int]]:
    """Return (signup_message_id, channel_id) for rosters saved without a server ID."""
    async with connect_db() as db:
        async with db.execute(
            "SELECT signup_message_id, channel_id FROM signups WHERE guild_id IS NULL",
        ) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]


async def save_raid_guilds(updates: list[tuple[int, int]]) -> None:
    """Save (signup_message_id, guild_id) pairs for rosters that still lack a server ID."""
    async with connect_db() as db:
        await db.executemany(
            "UPDATE signups SET guild_id = ? WHERE signup_message_id = ? AND guild_id IS NULL",
            [(guild_id, signup_message_id) for signup_message_id, guild_id in updates],
        )
        await db.commit()


async def save_cleanup_retry(signup_message_id: int, attempts: int, retry_at: int, failing_since: int) -> None:
    async with connect_db() as db:
        await db.execute(
            """
            UPDATE signups SET cleanup_attempts = ?, cleanup_retry_at = ?, cleanup_failing_since = ?
            WHERE signup_message_id = ?
            """,
            (attempts, retry_at, failing_since, signup_message_id),
        )
        await db.commit()


async def move_raid(old_id: int, new_id: int) -> bool:
    """Give an active roster a new signup message ID; False if it was deleted or is awaiting cleanup."""
    async with connect_db() as db:
        cursor = await db.execute(
            "UPDATE signups SET signup_message_id = ? WHERE signup_message_id = ? AND cleanup_pending = 0",
            (new_id, old_id),
        )
        if cursor.rowcount != 1:
            return False
        await db.commit()
    return True
