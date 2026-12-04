import unittest
from unittest.mock import patch

from game_room import steam_remote as sr


class FakeHost:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, start=False):
        self.calls.append(start)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class SteamLightTest(unittest.TestCase):
    def light(self, probe, host, now=None):
        clock = now or [0.]
        return sr.Light(clock=lambda: clock[0], probe=lambda: probe, host=host), clock

    def test_connected_is_green_and_never_touches_host(self):
        host = FakeHost()
        light, _ = self.light(sr.CONNECTED, host)
        self.assertEqual(light.check(True)[0], sr.GREEN)
        self.assertEqual(host.calls, [])

    def test_listening_is_yellow(self):
        light, _ = self.light(sr.LISTENING, FakeHost())
        self.assertEqual(light.check(True)[0], sr.YELLOW)

    def test_unreachable_host_is_red(self):
        light, _ = self.light(sr.OFFLINE, FakeHost(RuntimeError("no route")))
        self.assertEqual(light.check(True), (sr.RED, "Unreachable · check that it is on"))

    def test_closed_steam_starts_once_then_waits_before_retrying(self):
        host = FakeHost("stopped", "starting", "stopped", "stopped", "starting")
        light, clock = self.light(sr.OFFLINE, host)
        self.assertEqual(light.check(True)[0], sr.YELLOW)
        self.assertEqual(host.calls, [False, True])
        clock[0] = 15
        self.assertEqual(light.check(True)[0], sr.RED)  # exited again: no immediate retry
        self.assertEqual(host.calls, [False, True, False])
        clock[0] = 200
        self.assertEqual(light.check(True)[0], sr.YELLOW)
        self.assertEqual(host.calls, [False, True, False, False, True])

    def test_start_not_allowed_outside_tv_session(self):
        host = FakeHost("stopped")
        light, _ = self.light(sr.OFFLINE, host)
        self.assertEqual(light.check(False), (sr.RED, "Steam is closed"))
        self.assertEqual(host.calls, [False])

    def test_signed_out_desktop_is_red_without_start(self):
        host = FakeHost("signed-out")
        light, _ = self.light(sr.OFFLINE, host)
        self.assertEqual(light.check(True)[0], sr.RED)
        self.assertEqual(host.calls, [False])

    def test_open_steam_that_never_answers_turns_red(self):
        light, clock = self.light(sr.OFFLINE, FakeHost("running", "running"))
        self.assertEqual(light.check(True)[0], sr.YELLOW)
        clock[0] = 181
        self.assertEqual(light.check(True)[0], sr.RED)

    def test_host_script_compiles(self):
        compile(sr.HOST_STEAM, "host", "exec")

    def test_host_reply_is_validated(self):
        with patch.object(sr.stream_client, "remote", return_value="sure\n"), \
             patch.object(sr, "load_json", return_value={}):
            with self.assertRaises(ValueError):
                sr.host_steam()
        with patch.object(sr.stream_client, "remote", return_value="stopped\n") as remote, \
             patch.object(sr, "load_json", return_value={}):
            self.assertEqual(sr.host_steam(start=True), "stopped")
            self.assertEqual(remote.call_args.args[-1], "start")


if __name__ == "__main__":
    unittest.main()
