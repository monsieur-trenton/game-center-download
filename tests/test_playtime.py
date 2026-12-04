from contextlib import redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import household
import sys
from unittest.mock import patch
import xml.etree.ElementTree as ET

from game_room.playtime import Ledger, read_status, validate_policy
from game_room import playtime_service as service
from game_room.playtime_service import Enforcer, Logind, account_for, main, notify

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.fromisoformat("2026-11-14T12:00:00-07:00").timestamp()


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.policy = household.playtime_policy()
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.close)

    def advance(self, seconds, active=("game-alex",)):
        events = []
        for _ in range(seconds // 5):
            status = self.ledger.tick(self.policy, active, NOW)
            events.extend(status["warnings"])
        return status, events

    def test_separate_child_allowances_and_adults_untimed(self):
        status = self.ledger.tick(self.policy, ["game-alex", "game-alex", "sam", "game-jordan"], NOW)
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 5)
        self.assertEqual(status["children"]["game-robin"]["used_seconds"], 0)
        self.assertEqual(status["terminate"], [])

    def test_logout_pauses_accounting(self):
        self.advance(25)
        status, _ = self.advance(50, active=())
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 25)

    def test_warnings_then_final_save_minute_then_logout(self):
        status, warnings = self.advance(3600)
        self.assertEqual([w["seconds"] for w in warnings], [600, 300, 60, 60])
        self.assertEqual(warnings[-1]["kind"], "save")
        self.assertEqual(status["terminate"], [])
        status, warnings = self.advance(55)
        self.assertEqual(status["terminate"], [])
        self.assertEqual(warnings, [])
        status = self.ledger.tick(self.policy, ["game-alex"], NOW)
        self.assertEqual(status["terminate"], ["game-alex"])

    def test_lowering_limit_still_gives_a_save_warning(self):
        self.policy["children"]["game-alex"]["daily_minutes"] = 120
        self.advance(3600)
        self.policy["children"]["game-alex"]["daily_minutes"] = 0
        status = self.ledger.tick(self.policy, ["game-alex"], NOW)
        self.assertEqual(status["terminate"], [])
        self.assertEqual(status["warnings"][0]["kind"], "save")
        self.assertEqual(status["children"]["game-alex"]["save_grace_remaining"], 55)

    def test_local_midnight_resets_usage_and_extra_time(self):
        self.advance(20)
        self.ledger.grant(self.policy, "game-alex", 15, NOW)
        midnight = datetime.fromisoformat("2026-11-15T00:00:00-07:00").timestamp()
        status = self.ledger.tick(self.policy, (), midnight, quantum=0)
        self.assertEqual(status["day"], "2026-11-15")
        self.assertEqual(status["children"]["game-alex"]["remaining_seconds"], 3600)
        self.assertEqual(status["children"]["game-alex"]["bonus_minutes"], 0)

    def test_clock_rollback_does_not_grant_a_fresh_day(self):
        self.ledger.tick(self.policy, ["game-alex"], NOW + 86400)
        status = self.ledger.tick(self.policy, (), NOW, quantum=0)
        self.assertEqual(status["day"], "2026-11-15")
        self.assertEqual(status["children"]["game-alex"]["remaining_seconds"], 3595)

    def test_backward_roll_within_a_day_after_midnight_gives_no_fresh_allowance(self):
        self.advance(25)
        midnight = datetime.fromisoformat("2026-11-15T00:00:05-07:00").timestamp()
        self.ledger.tick(self.policy, ["game-alex"], midnight)
        status = self.ledger.tick(self.policy, ["game-alex"], NOW, quantum=0)
        self.assertEqual(status["day"], "2026-11-15")
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 5)
        self.assertIsNone(status["clock_anomaly"])

    def test_forward_clock_jump_does_not_freeze_the_ledger(self):
        self.advance(25)
        status = self.ledger.tick(self.policy, ["game-alex"], NOW + 30 * 86400)
        self.assertEqual(status["day"], "2026-12-14")
        # Clock corrected: today's usage continues instead of the bogus date.
        status = self.ledger.tick(self.policy, ["game-alex"], NOW + 60)
        self.assertEqual(status["day"], "2026-11-14")
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 30)
        self.assertEqual(status["clock_anomaly"]["stored_day"], "2026-12-14")
        # The next real midnight still resets normally.
        midnight = datetime.fromisoformat("2026-11-15T00:00:00-07:00").timestamp()
        status = self.ledger.tick(self.policy, (), midnight, quantum=0)
        self.assertEqual(status["day"], "2026-11-15")
        self.assertEqual(status["children"]["game-alex"]["remaining_seconds"], 3600)

    def test_repair_day_clears_bogus_future_usage_and_anomaly(self):
        self.advance(25)
        self.ledger.tick(self.policy, ["game-alex"], NOW + 30 * 86400)
        self.ledger.tick(self.policy, (), NOW, quantum=0)
        repaired = self.ledger.repair_day(self.policy, NOW)
        self.assertEqual(repaired, {"day": "2026-11-14", "removed_future_days": ["2026-12-14"]})
        status = self.ledger.tick(self.policy, (), NOW, quantum=0)
        self.assertIsNone(status["clock_anomaly"])
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 25)
        status = self.ledger.tick(self.policy, (), NOW + 30 * 86400, quantum=0)
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 0)

    def test_quantum_is_bounded(self):
        status = self.ledger.tick(self.policy, ["game-alex"], NOW, quantum=10)
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 10)
        for bad in (11, -1, 2.5, True):
            with self.assertRaises(ValueError):
                self.ledger.tick(self.policy, ["game-alex"], NOW, quantum=bad)

    def test_undelivered_warning_repeats_until_marked(self):
        self.policy["children"]["game-alex"]["daily_minutes"] = 10
        first = self.ledger.tick(self.policy, ["game-alex"], NOW, mark_warnings=False)
        self.assertEqual(first["warnings"][0]["thresholds"], [600])
        again = self.ledger.tick(self.policy, ["game-alex"], NOW, mark_warnings=False)
        self.assertEqual(len(again["warnings"]), 1)
        self.ledger.mark_warned(again["day"], "game-alex", again["warnings"][0]["thresholds"])
        self.assertEqual(self.ledger.tick(self.policy, ["game-alex"], NOW, mark_warnings=False)["warnings"], [])

    def test_extra_time_extends_today_without_erasing_usage(self):
        self.advance(25)
        self.ledger.grant(self.policy, "game-alex", 15, NOW)
        status = self.ledger.tick(self.policy, (), NOW, quantum=0)
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 25)
        self.assertEqual(status["children"]["game-alex"]["remaining_seconds"], 4475)
        self.assertEqual(status["children"]["game-robin"]["remaining_seconds"], 3600)

    def test_extra_time_after_exhaustion_restores_access(self):
        status, _ = self.advance(3660)
        self.assertEqual(status["terminate"], ["game-alex"])
        self.ledger.grant(self.policy, "game-alex", 15, NOW)
        status = self.ledger.tick(self.policy, ["game-alex"], NOW, quantum=0)
        self.assertEqual(status["terminate"], [])
        self.assertGreater(status["children"]["game-alex"]["remaining_seconds"], 0)

    def test_adult_cannot_be_a_quota_target(self):
        with self.assertRaises(ValueError):
            self.ledger.grant(self.policy, "sam", 15, NOW)
        self.policy["children"]["sam"] = self.policy["children"]["game-alex"]
        with self.assertRaises(ValueError):
            validate_policy(self.policy)

    def test_no_simulated_suspend_catch_up(self):
        self.ledger.tick(self.policy, ["game-alex"], NOW)
        status = self.ledger.tick(self.policy, ["game-alex"], NOW + 7200)
        self.assertEqual(status["children"]["game-alex"]["used_seconds"], 10)


class PersistenceTests(unittest.TestCase):
    def test_restart_preserves_usage_and_save_grace(self):
        policy = household.playtime_policy()
        policy["children"]["game-alex"]["daily_minutes"] = 0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.sqlite3"
            ledger = Ledger(path)
            ledger.tick(policy, ["game-alex"], NOW)
            ledger.close()
            ledger = Ledger(path)
            try:
                status = ledger.tick(policy, ["game-alex"], NOW + 5)
                self.assertEqual(status["children"]["game-alex"]["used_seconds"], 10)
                self.assertEqual(status["children"]["game-alex"]["save_grace_remaining"], 50)
                self.assertEqual(status["warnings"], [])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                ledger.close()

    def test_stale_or_disabled_service_is_not_shown_as_enforcing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps({"updated_at": NOW, "enforcing": True, "children": {}}))
            self.assertTrue(read_status(path, NOW + 10)["available"])
            self.assertFalse(read_status(path, NOW + 21)["available"])
            path.write_text(json.dumps({"updated_at": NOW, "enforcing": False}))
            self.assertFalse(read_status(path, NOW)["available"])


class EnforcementBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.policy = household.playtime_policy()
        self.policy["children"]["game-alex"]["uid"] = 1003
        self.policy["children"]["game-robin"]["uid"] = 1004

    def test_account_uid_mismatch_refuses_action(self):
        with patch("game_room.playtime_service.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1000)):
            with self.assertRaisesRegex(ValueError, "UID changed"):
                account_for(self.policy, "game-alex")
        with self.assertRaisesRegex(ValueError, "Only the child accounts"):
            account_for(self.policy, "sam")

    def backend(self, sessions, states):
        backend = Logind.__new__(Logind)
        backend.manager = SimpleNamespace(ListSessions=lambda: sessions)
        backend.session_state = lambda path: states[path]
        return backend

    def test_logind_counts_duplicate_sessions_only_once(self):
        backend = self.backend([("s1", 1003, "game-alex", "seat0", "/s1"), ("s2", 1003, "game-alex", "", "/s2"),
                                ("s3", 1000, "sam", "seat0", "/s3")],
                               {"/s1": "active", "/s2": "online", "/s3": "active"})
        with patch("game_room.playtime_service.account_for", side_effect=lambda p, n: SimpleNamespace(pw_uid=p["children"][n]["uid"])):
            self.assertEqual(backend.active_children(self.policy), {"game-alex"})

    def test_logind_ignores_closing_sessions_and_counts_online(self):
        backend = self.backend([("s1", 1003, "game-alex", "seat0", "/s1"), ("s2", 1004, "game-robin", "", "/s2")],
                               {"/s1": "closing", "/s2": "online"})
        with patch("game_room.playtime_service.account_for", side_effect=lambda p, n: SimpleNamespace(pw_uid=p["children"][n]["uid"])):
            self.assertEqual(backend.active_children(self.policy), {"game-robin"})

    def test_one_broken_child_account_does_not_stop_the_other(self):
        backend = self.backend([("s1", 1003, "game-alex", "seat0", "/s1"), ("s2", 1004, "game-robin", "", "/s2")],
                               {"/s1": "active", "/s2": "active"})
        def lookup(policy, name):
            if name == "game-alex":
                raise KeyError("getpwnam(): name not found")
            return SimpleNamespace(pw_uid=policy["children"][name]["uid"])
        with patch("game_room.playtime_service.account_for", side_effect=lookup), \
             patch("game_room.playtime_service.log") as log:
            self.assertEqual(backend.active_children(self.policy), {"game-robin"})
            self.assertEqual(backend.active_children(self.policy), {"game-robin"})
        self.assertEqual(log.call_count, 1)  # Reported once, not every poll.
        self.assertEqual(backend.skipped, {"game-alex"})

    def test_vanished_session_is_skipped(self):
        class Gone(Exception):
            pass
        backend = self.backend([("s1", 1003, "game-alex", "seat0", "/s1")], {})
        backend.errors = (Gone,)
        def state(path):
            raise Gone("no such session")
        backend.session_state = state
        with patch("game_room.playtime_service.account_for", side_effect=lambda p, n: SimpleNamespace(pw_uid=p["children"][n]["uid"])):
            self.assertEqual(backend.active_children(self.policy), set())

    def test_notifications_drop_privileges_to_the_child(self):
        account = SimpleNamespace(pw_uid=1003, pw_gid=1003, pw_dir="/home/game-alex")
        with patch("game_room.playtime_service.account_for", return_value=account), \
             patch("game_room.playtime_service.subprocess.run") as run:
            notify(self.policy, {"username": "game-alex", "kind": "save", "seconds": 60})
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["/usr/bin/setpriv", "--reuid", "1003"])
        self.assertIn("Save and quit now", argv[-1])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_pkexec_policy_requires_auth_and_only_matches_admin_subcommand(self):
        action = ET.parse(ROOT / "game_room/deployment/org.gameroom.playtime.policy").getroot().find("action")
        self.assertEqual(action.find("defaults/allow_active").text, "auth_admin")
        annotations = {node.attrib["key"]: node.text for node in action.findall("annotate")}
        self.assertEqual(annotations["org.freedesktop.policykit.exec.argv1"], "admin")
        self.assertEqual(annotations["org.freedesktop.policykit.exec.path"], "/usr/local/bin/game-room-time")

    def test_direct_unprivileged_settings_change_is_refused(self):
        with patch.object(sys, "argv", ["game-room-time", "admin", "grant", "game-alex", "15"]), \
             patch("game_room.playtime_service.os.geteuid", return_value=1003), \
             patch("game_room.playtime_service.open_ledger") as ledger:
            with self.assertRaisesRegex(SystemExit, "require adult authentication"):
                main()
            ledger.assert_not_called()

    def test_logout_targets_only_the_verified_child_uid(self):
        backend = Logind.__new__(Logind)
        from unittest.mock import Mock
        backend.manager = SimpleNamespace(TerminateUser=Mock())
        account = SimpleNamespace(pw_uid=1003, pw_dir="/home/game-alex")
        with patch("game_room.playtime_service.pwd.getpwnam", return_value=account):
            backend.terminate(self.policy, "game-alex")
            backend.manager.TerminateUser.assert_called_once_with(1003)
            with self.assertRaises(ValueError):
                backend.terminate(self.policy, "sam")


class FakeBusError(Exception):
    pass


class EnforcerTests(unittest.TestCase):
    """The service loop body with fake logind, clock and notifications."""
    def setUp(self):
        self.policy = household.playtime_policy()
        self.policy["children"]["game-alex"]["uid"] = 1003
        self.policy["children"]["game-robin"]["uid"] = 1004
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.close)
        self.time = [100.0]
        self.logind = SimpleNamespace(errors=(FakeBusError,), skipped=frozenset(),
                                      active_children=lambda policy: {"game-alex"}, terminate=lambda *a: None)
        self.enforcer = Enforcer(self.ledger, self.logind, clock=lambda: self.time[0])
        for name, value in (("load_policy", lambda: self.policy), ("publish", lambda *a: None)):
            change = patch.object(service, name, value)
            change.start()
            self.addCleanup(change.stop)
        self.notify = patch.object(service, "notify").start()
        self.addCleanup(patch.stopall)
        self.log = patch.object(service, "log").start()

    def used(self, status):
        return status["children"]["game-alex"]["used_seconds"]

    def test_charges_measured_monotonic_time_capped_per_poll(self):
        self.assertEqual(self.used(self.enforcer.step()), 5)  # First poll prepays.
        self.time[0] += 5.6
        self.assertEqual(self.used(self.enforcer.step()), 10)
        self.time[0] += 5.6  # Carried fractions are not lost.
        self.assertEqual(self.used(self.enforcer.step()), 16)
        self.time[0] += 3600  # A stall or skipped polls bill at most the cap.
        self.assertEqual(self.used(self.enforcer.step()), 26)

    def test_transient_logind_error_skips_one_poll_then_recovers(self):
        self.enforcer.step()
        calls = []
        def flaky(policy):
            calls.append(1)
            if len(calls) == 1:
                raise FakeBusError("org.freedesktop.DBus.Error.NoReply")
            return {"game-alex"}
        self.logind.active_children = flaky
        self.time[0] += 5
        self.assertIsNone(self.enforcer.step())
        self.time[0] += 5
        status = self.enforcer.step()
        self.assertEqual(self.used(status), 15)  # The missed poll is charged, capped.
        self.assertEqual(self.enforcer.failures, 0)

    def test_persistent_logind_failure_exits_for_systemd_restart(self):
        def broken(policy):
            raise FakeBusError("disconnected")
        self.logind.active_children = broken
        for _ in range(service.MAX_LOGIND_FAILURES - 1):
            self.enforcer.step()
        with self.assertRaises(SystemExit):
            self.enforcer.step()

    def test_failed_warning_is_retried_and_recorded_only_after_delivery(self):
        self.policy["children"]["game-alex"]["daily_minutes"] = 10
        self.notify.side_effect = OSError("no session bus")
        self.enforcer.step()
        self.time[0] += 5
        self.enforcer.step()
        self.assertEqual(self.notify.call_count, 2)
        self.notify.side_effect = None
        self.time[0] += 5
        self.enforcer.step()
        self.time[0] += 5
        self.enforcer.step()
        self.assertEqual(self.notify.call_count, 3)
        self.assertEqual(self.log.call_count, 1)  # Repeated identical failures logged once.

    def test_untimed_children_are_published(self):
        self.logind.skipped = frozenset({"game-robin"})
        self.assertEqual(self.enforcer.step()["untimed"], ["game-robin"])

    def test_repair_day_admin_command(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.sqlite3"
            ledger = Ledger(path)
            ledger.tick(self.policy, ["game-alex"], datetime.now().timestamp() + 30 * 86400)
            ledger.close()
            output = io.StringIO()
            with patch.object(service, "open_ledger", lambda: Ledger(path)), redirect_stdout(output):
                service.admin(SimpleNamespace(operation="repair-day", username=None, minutes=None))
            self.assertEqual(len(json.loads(output.getvalue())["removed_future_days"]), 1)
            with self.assertRaisesRegex(ValueError, "no child"):
                service.admin(SimpleNamespace(operation="repair-day", username="game-alex", minutes=None))
            with self.assertRaisesRegex(ValueError, "needs a child"):
                service.admin(SimpleNamespace(operation="grant", username=None, minutes=None))
