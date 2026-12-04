import copy
import unittest

from game_room.library import stream_allowed
import household


class StreamingAccessTests(unittest.TestCase):
    def setUp(self):
        patch = household.configured(owner="sam")
        patch.start()
        self.addCleanup(patch.stop)
        self.config = {"host": {"inventory_verified": True},
                       "diagnostic_profile": {"client_os_user": "sam", "host_os_user": "sam",
                                              "user_reported_playback_verified": True}}

    def test_owner_with_a_verified_streaming_pc(self):
        self.assertTrue(stream_allowed(self.config, "sam"))

    def test_no_other_account_inherits_the_owners_access(self):
        for name in ["game-sam", "guest", "child", "root"]:
            with self.subTest(name=name):
                self.assertFalse(stream_allowed(self.config, name))

    def test_no_streaming_pc_set_up(self):
        with household.configured(owner="sam", stream=False):
            self.assertFalse(stream_allowed(self.config, "sam"))

    def test_installed_client_or_live_pipeline_does_not_replace_playback_acceptance(self):
        del self.config["diagnostic_profile"]["user_reported_playback_verified"]
        self.config["diagnostic_profile"]["live_stream_verified"] = True
        self.assertFalse(stream_allowed(self.config, "sam"))

    def test_unknown_host_or_different_steam_route_stays_gated(self):
        for section, key, value in [("host", "inventory_verified", False),
                                    ("diagnostic_profile", "host_os_user", "game-sam"),
                                    ("diagnostic_profile", "client_os_user", "child"),
                                    ("diagnostic_profile", "user_reported_playback_verified", "true")]:
            config = copy.deepcopy(self.config)
            config[section][key] = value
            with self.subTest(key=key, value=value):
                self.assertFalse(stream_allowed(config, "sam"))

    def test_missing_or_malformed_configuration_denies_access(self):
        for config in [None, [], {}, {"diagnostic_profile": []}, {"host": [], "diagnostic_profile": {}}]:
            with self.subTest(config=config):
                self.assertFalse(stream_allowed(config, "sam"))


if __name__ == "__main__":
    unittest.main()
