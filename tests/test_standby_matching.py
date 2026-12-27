import json
import unittest

from rosterbot import config, roster


class StandbyPingTests(unittest.TestCase):
    def raid(self, *open_slots):
        return {
            "signups": {
                role_key: {"user_id": index + 100}
                for index, (role_key, *_) in enumerate(config.ROLES) if role_key not in open_slots
            },
            "standby": {},
        }

    def player(self, user_id, *roles):
        return {"user_id": user_id, "mention": f"<@{user_id}>", "roles": list(roles)}

    def pinged(self, raid):
        return [player["user_id"] for player in roster.standby_to_ping(raid)]

    def test_open_slot_pings_standby_regardless_of_roles(self):
        raid = self.raid("MT")
        raid["standby"] = {
            "42": self.player(42, "Tank", "Melee DPS"),
            "43": self.player(43, "Range DPS"),
        }
        self.assertEqual(self.pinged(raid), [42, 43])

    def test_full_roster_never_pings_standby_players(self):
        raid = self.raid()
        raid["standby"] = {"42": self.player(42, *config.STANDBY_CHOICES)}
        self.assertEqual(self.pinged(raid), [])

    def test_closed_rosters_do_not_recruit_standby_into_unclaimable_slots(self):
        for closed_state in ({"locked": True}, {"cleanup_pending": True}):
            with self.subTest(closed_state=closed_state):
                raid = self.raid("MT") | closed_state
                raid["standby"] = {"42": self.player(42, "Tank")}
                self.assertEqual(self.pinged(raid), [])

    def test_multiple_open_slots_ping_a_standby_player_only_once(self):
        raid = self.raid("MT", "OT", "M1")
        # Loading rekeys entries by user ID, which collapses two saved spellings of one ID.
        raid["standby"] = roster.decode_standby(json.dumps({
            "42": {"roles": ["Tank", "Melee DPS"]},
            "042": {"roles": ["Tank"]},
        }))
        self.assertEqual(self.pinged(raid), [42])

    def test_main_roster_members_and_invalid_ids_are_excluded(self):
        raid = self.raid("MT")
        raid["signups"]["M1"] = {"user_id": 42}
        raid["standby"] = {
            "42": self.player(42, "Tank"),
            "invalid": self.player("43", "Tank"),
            "boolean": self.player(True, "Tank"),
        }
        self.assertEqual(self.pinged(raid), [])

    def test_legacy_dps_expands_to_both_new_dps_categories(self):
        saved = roster.decode_standby(json.dumps({
            "42": {"roles": ["Tank", "DPS"], "job": "Warrior", "needs_mount": False},
        }))
        self.assertEqual(saved["42"]["roles"], ["Tank", "Melee DPS", "Range DPS"])
        self.assertNotIn("job", saved["42"])
        self.assertFalse(saved["42"]["needs_mount"])
        raid = self.raid("R2") | {"standby": saved}
        self.assertEqual(self.pinged(raid), [42])

    def test_roles_are_ordered_deduplicated_and_unknown_categories_removed(self):
        roles = ["Range DPS", "Tank", "Tank", "Unknown", "Healer", "Melee DPS"]
        self.assertEqual(roster.normalize_standby_roles(roles), config.STANDBY_CHOICES)
        self.assertEqual(roster.standby_role_text(roles), "Any")
        self.assertEqual(roster.standby_role_text(["Melee DPS", "Tank"]), "Tank/Melee DPS")
