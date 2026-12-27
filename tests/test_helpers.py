import json
import logging
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

import bot
from rosterbot import config, roster, scheduling


class HelperTests(unittest.TestCase):
    def test_unknown_log_level_falls_back_to_info(self):
        self.assertEqual(bot.resolve_log_level("debug"), logging.DEBUG)
        self.assertEqual(bot.resolve_log_level("VERBOSE"), logging.INFO)
        self.assertEqual(bot.resolve_log_level(None), logging.INFO)
        self.assertEqual(bot.resolve_log_level(""), logging.INFO)
        self.assertEqual(bot.resolve_log_level(" debug "), logging.DEBUG)

    def start_bot(self, level):
        with (
            patch.dict("os.environ", {"LOG_LEVEL": level, "DISCORD_TOKEN": "test-token"}),
            patch.object(bot.logging, "basicConfig") as configure,
            patch.object(bot.bot, "run") as run,
        ):
            bot.main()
        return configure, run

    def test_blank_log_level_is_unset_and_does_not_warn(self):
        for level, expected in (("", logging.INFO), ("  ", logging.INFO), (" debug ", logging.DEBUG)):
            with self.subTest(level=level), self.assertNoLogs("rosterbot", level="WARNING"):
                configure, _ = self.start_bot(level)
                self.assertEqual(configure.call_args.kwargs["level"], expected)

    def test_unknown_log_level_warns_once_and_uses_info(self):
        with self.assertLogs("rosterbot", level="WARNING") as logs:
            configure, _ = self.start_bot("verbose")
        self.assertEqual(configure.call_args.kwargs["level"], logging.INFO)
        self.assertEqual(len(logs.output), 1)

    def test_discord_does_not_add_its_own_log_handler(self):
        _, run = self.start_bot("info")
        run.assert_called_once_with("test-token", log_handler=None)

    def test_decoders_tolerate_malformed_saved_values(self):
        for raw in (None, "", "{", "[]", "null", 42):
            with self.subTest(raw=raw):
                self.assertEqual(roster.decode_signups(raw), {})
                self.assertEqual(roster.decode_standby(raw), {})

        for roles in (None, 42, "Tank"):
            with self.subTest(roles=roles):
                raw = json.dumps({"42": {"roles": roles}})
                self.assertEqual(roster.decode_standby(raw), {})

    def test_saved_players_have_consistent_ids_and_types(self):
        signups = roster.decode_signups(json.dumps({
            "MT": {"user_id": "42", "display_name": None, "mention": [], "needs_mount": "false"},
            "invalid": {"user_id": 99},
        }))
        self.assertEqual(signups, {"MT": {
            "user_id": 42, "display_name": "Unknown", "mention": "<@42>", "needs_mount": None,
            "job": None, "ready_status": None,
        }})
        standby = roster.decode_standby(json.dumps({
            "42": {"user_id": 99, "roles": ["Tank", "Tank", "Healer", "invalid"]},
        }))
        self.assertEqual(standby["42"]["user_id"], 42)
        self.assertEqual(standby["42"]["roles"], ["Tank", "Healer"])
        self.assertEqual(roster.decode_signups("{'MT': 'Legacy player'}")["MT"]["mention"], "Legacy player")

    def test_reminder_flags_require_saved_booleans(self):
        self.assertEqual(
            roster.decode_reminders('{"automatic": "false", "five_minute": true, "other": 1}'),
            {"automatic": False, "five_minute": True, "other": False},
        )

    def test_embed_field_fits_long_lines_and_empty_fallback(self):
        self.assertEqual(roster.fit_embed_lines(["x" * 2000], "Empty"), "... and 1 more.")
        self.assertEqual(len(roster.fit_embed_lines([], "x" * 2000)), 1024)
        for count in (1, 10, 1000):
            with self.subTest(count=count):
                field = roster.fit_embed_lines(["x" * 100] * count, "Empty")
                self.assertLessEqual(len(field), 1024)

    def test_long_legacy_roster_stays_within_embed_limits(self):
        raid = {
            "signup_message_id": 123, "raid_name": "Recollection EX", "scheduled_at": 1789275600, "locked": False,
            "signups": roster.decode_signups(json.dumps({key: "x" * 4000 for key in config.ROLE_LABELS})),
            "standby": {"42": {
                "mention": "x" * 4000, "roles": ["Tank"], "needs_mount": None,
            }},
        }
        embed = roster.roster_embed(raid)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertLessEqual(len(embed), 6000)

    def test_chunks_split_overlong_lines(self):
        text = "x" * 4000
        chunks = roster.chunk_text_lines(text)
        self.assertTrue(all(0 < len(chunk) <= 1900 for chunk in chunks))
        self.assertEqual("".join(chunks), text)
        with self.assertRaises(ValueError):
            roster.chunk_text_lines(text, 0)

    def test_yearless_date_uses_raid_timezone_at_year_boundary(self):
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2027, 1, 1, 1, tzinfo=timezone.utc).astimezone(tz)

        with patch.object(scheduling, "utc_timestamp", return_value=FrozenDatetime.now(timezone.utc).timestamp()):
            self.assertEqual(scheduling.parse_raid_date("12/31"), date(2026, 12, 31))

    def test_yearless_dates_never_roll_forward_to_another_year(self):
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc).astimezone(tz)

        with patch.object(scheduling, "utc_timestamp", return_value=FrozenDatetime.now(timezone.utc).timestamp()):
            for value in ("10/24", "Oct 24", "October 24"):
                with self.subTest(value=value):
                    self.assertEqual(scheduling.parse_raid_date(value), date(2026, 10, 24))
            self.assertEqual(scheduling.parse_raid_date("10/23"), date(2026, 10, 23))
            self.assertEqual(scheduling.parse_raid_date("1/1"), date(2026, 1, 1))
            self.assertEqual(scheduling.parse_raid_date("1/1/2027"), date(2027, 1, 1))
            self.assertEqual(scheduling.parse_raid_date(" TODAY "), date(2026, 10, 24))
            with self.assertRaisesRegex(ValueError, "does not exist in 2026"):
                scheduling.parse_raid_date("2/29")
            self.assertEqual(scheduling.parse_raid_date("2028-02-29"), date(2028, 2, 29))

    def test_yearless_leap_day_uses_current_year(self):
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2028, 1, 1, 12, tzinfo=timezone.utc).astimezone(tz)

        with patch.object(scheduling, "utc_timestamp", return_value=FrozenDatetime.now(timezone.utc).timestamp()):
            self.assertEqual(scheduling.parse_raid_date("2/29"), date(2028, 2, 29))
            self.assertEqual(scheduling.parse_raid_date("Feb 29"), date(2028, 2, 29))

    def test_dst_gap_and_repeated_hour_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "does not exist"):
            scheduling.parse_raid_datetime("3/8/2026", "2:30AM")
        with self.assertRaisesRegex(ValueError, "occurs twice"):
            scheduling.parse_raid_datetime("11/1/2026", "1:30AM")

    def test_dst_transition_boundaries(self):
        cases = (
            ("3/8/2026", "1:59AM", datetime(2026, 3, 8, 9, 59, tzinfo=timezone.utc)),
            ("3/8/2026", "3AM", datetime(2026, 3, 8, 10, tzinfo=timezone.utc)),
            ("11/1/2026", "2AM", datetime(2026, 11, 1, 10, tzinfo=timezone.utc)),
        )
        for raid_date, raid_time, expected in cases:
            with self.subTest(date=raid_date, time=raid_time):
                self.assertEqual(scheduling.parse_raid_datetime(raid_date, raid_time), int(expected.timestamp()))
