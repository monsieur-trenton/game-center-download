import unittest

from gi.repository import GLib

from game_room import screen_awake
from game_room.controller import pressed


class FakeBus:
    """A desktop that offers only some of the inhibit services."""
    def __init__(self, offered):
        self.offered, self.calls, self.next_cookie = set(offered), [], 41

    def call_sync(self, name, path, interface, method, arguments, reply, flags, timeout, cancellable):
        self.calls.append((name, method, arguments.unpack()))
        if name not in self.offered:
            raise GLib.Error("The name is not activatable")
        if method in ("Inhibit",):
            self.next_cookie += 1
            return GLib.Variant("(u)", (self.next_cookie,))
        return None


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus({"org.gnome.SessionManager", "org.freedesktop.PowerManagement"})
        self.clock, self.resets = Clock(), []
        self.presence = screen_awake.Presence(bus=lambda: self.bus, reset=lambda: self.resets.append(self.clock.now),
                                              clock=self.clock, hold=300)

    def methods(self):
        return [(name, method) for name, method, _ in self.bus.calls]

    def test_first_press_asks_every_offered_service_once(self):
        self.presence.touch()
        self.presence.touch()
        self.assertEqual(self.methods(), [("org.freedesktop.ScreenSaver", "Inhibit"),
                                          ("org.gnome.SessionManager", "Inhibit"),
                                          ("org.freedesktop.PowerManagement", "Inhibit")])
        gnome = self.bus.calls[1][2]
        self.assertEqual(gnome, ("game-room", 0, "Playing with a controller", 8))
        self.assertEqual(len(self.presence.cookies), 2)

    def test_hold_lapses_five_minutes_after_the_last_press(self):
        self.presence.touch()
        self.clock.now += 200
        self.presence.touch()
        self.clock.now += 299
        self.presence.expire()
        self.assertEqual(self.presence.remaining(), 1)
        self.clock.now += 1
        self.presence.expire()
        self.assertIsNone(self.presence.remaining())
        released = [(name, method, args) for name, method, args in self.bus.calls if method != "Inhibit"]
        self.assertEqual(released, [("org.gnome.SessionManager", "Uninhibit", (42,)),
                                    ("org.freedesktop.PowerManagement", "UnInhibit", (43,))])
        self.presence.touch()
        self.assertEqual(sum(method == "Inhibit" for _, method in self.methods()), 6)

    def test_x_blanking_timer_is_reset_at_most_every_thirty_seconds(self):
        for step in range(7):
            self.presence.touch()
            self.clock.now += 10
        self.assertEqual(self.resets, [1000.0, 1030.0, 1060.0])

    def test_stopping_releases_and_nothing_is_held_before_a_press(self):
        self.presence.stop()
        self.presence.expire()
        self.assertEqual(self.bus.calls, [])
        self.presence.touch()
        self.presence.stop()
        self.assertEqual(self.presence.cookies, [])
        self.assertIsNone(self.presence.remaining())

    def test_no_session_bus_or_display_is_harmless(self):
        def no_bus():
            raise GLib.Error("No session bus")

        def no_display():
            raise OSError("No display")
        presence = screen_awake.Presence(bus=no_bus, reset=no_display, clock=self.clock)
        presence.touch()
        self.clock.now += screen_awake.HOLD_SECONDS
        presence.expire()
        self.assertIsNone(presence.remaining())


class PressTests(unittest.TestCase):
    def test_presses_and_pushes_count_but_releases_and_centring_do_not(self):
        self.assertTrue(pressed((0, ("button", 1, 1))))
        self.assertTrue(pressed((0, ("axis", 0, -1))))
        self.assertTrue(pressed((0, ("hat", 0, 4))))
        self.assertFalse(pressed((0, ("button", 1, 0))))
        self.assertFalse(pressed((0, ("axis", 0, 0))))
        self.assertFalse(pressed(None))


if __name__ == "__main__":
    unittest.main()
