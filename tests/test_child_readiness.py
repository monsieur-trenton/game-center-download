"""Child-account readiness: weekday/weekend allowances, bedtime, usage history,
login gate and the PIN helper's schedule operations. Never touches the system."""
import contextlib
from datetime import datetime
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import types
from types import SimpleNamespace
import unittest

import household
from unittest.mock import Mock, patch

from game_room import parent_controls as pin
from game_room import playtime
from game_room import playtime_service as service
from game_room.playtime import (BEDTIME, NO_TIME_LEFT, children, Ledger, bedtime_state, describe, login_decision,
                                minutes_for, read_history, validate_policy)
from game_room.playtime_service import Enforcer

ROOT = Path(__file__).resolve().parent.parent
UTC_MINUS_7 = "-07:00"


def at(text):
    """A timestamp from a UTC-7 wall-clock time ('2026-11-14T12:00')."""
    return datetime.fromisoformat(text + UTC_MINUS_7).timestamp()


SATURDAY_NOON = at("2026-11-14T12:00:00")  # November 14, 2026 is a Saturday.
FRIDAY_NOON = at("2026-11-13T12:00:00")


def installed_policy():
    """Exactly the format of the deployed /etc/game-room/playtime.json."""
    return {"version": 1, "timezone": "Etc/GMT+7", "warning_seconds": [600, 300, 60],
            "save_grace_seconds": 60, "children": {
                "game-alex": {"display_name": "Alex", "daily_minutes": 60, "uid": 1003},
                "game-robin": {"display_name": "Robin", "daily_minutes": 60, "uid": 1004}}}


class PolicySchemaTests(unittest.TestCase):
    def test_existing_installed_and_repository_policies_still_validate_unchanged(self):
        policy = installed_policy()
        before = json.dumps(policy, sort_keys=True)
        self.assertIs(validate_policy(policy, bound=True), policy)
        self.assertEqual(json.dumps(policy, sort_keys=True), before)
        validate_policy(household.playtime_policy())

    def test_old_policy_behaves_as_before_on_weekdays_and_weekends(self):
        ledger = Ledger(":memory:")
        self.addCleanup(ledger.close)
        for now in (FRIDAY_NOON, SATURDAY_NOON):
            child = ledger.tick(installed_policy(), (), now, quantum=0)["children"]["game-alex"]
            self.assertEqual((child["daily_minutes"], child["remaining_seconds"]), (60, 3600))
            self.assertEqual((child["bedtime"], child["in_bedtime"], child["reason"]), (None, False, None))
            self.assertEqual((child["weekday_minutes"], child["weekend_minutes"]), (60, 60))

    def test_weekday_and_weekend_minutes_default_to_daily_minutes(self):
        child = {"display_name": "Alex", "daily_minutes": 60, "weekend_minutes": 120}
        self.assertEqual(minutes_for(child, datetime(2026, 11, 13).date()), 60)   # Friday
        self.assertEqual(minutes_for(child, datetime(2026, 11, 14).date()), 120)  # Saturday
        self.assertEqual(minutes_for(child, datetime(2026, 11, 15).date()), 120)  # Sunday
        child["weekday_minutes"] = 30
        self.assertEqual(minutes_for(child, datetime(2026, 11, 16).date()), 30)   # Monday

    def test_strict_validation(self):
        bad_children = [
            {"weekday_minutes": 1441}, {"weekend_minutes": -1}, {"weekday_minutes": True},
            {"weekend_minutes": "60"}, {"weekday_minutes": 1.5}, {"weekday_minutes": None},
            {"bedtime": {"start": "24:00", "end": "07:00"}}, {"bedtime": {"start": "7:00", "end": "21:00"}},
            {"bedtime": {"start": "21:00:00", "end": "07:00"}}, {"bedtime": {"start": "21:00", "end": "21:00"}},
            {"bedtime": {"start": "21:00"}}, {"bedtime": {"start": "21:00", "end": "07:00", "days": "all"}},
            {"bedtime": "21:00-07:00"}, {"bedtime": None}, {"bedtime": {"start": "２１:00", "end": "07:00"}},
            {"curfew": "21:00"}, {"display_name": ""}, {"uid": "1003"},
        ]
        for change in bad_children:
            with self.subTest(change=change):
                policy = installed_policy()
                policy["children"]["game-alex"].update(change)
                with self.assertRaises(ValueError):
                    validate_policy(policy)
        policy = installed_policy()
        policy["extra"] = True
        with self.assertRaises(ValueError):
            validate_policy(policy)
        policy = installed_policy()
        del policy["children"]["game-alex"]["display_name"]
        with self.assertRaises(ValueError):
            validate_policy(policy)
        good = installed_policy()
        good["children"]["game-alex"].update(weekday_minutes=0, weekend_minutes=1440,
                                              bedtime={"start": "21:00", "end": "07:00"})
        validate_policy(good, bound=True)


def bedtime_policy(start="21:00", end="07:00", child="game-alex", **minutes):
    policy = installed_policy()
    policy["children"][child]["bedtime"] = {"start": start, "end": end}
    policy["children"][child].update(minutes)
    return policy


class BedtimeWindowTests(unittest.TestCase):
    def test_window_crossing_midnight(self):
        bedtime = {"start": "21:00", "end": "07:00"}
        for text, inside in (("2026-11-14T20:59:59", False), ("2026-11-14T21:00:00", True),
                             ("2026-11-14T23:59:00", True), ("2026-11-15T00:00:00", True),
                             ("2026-11-15T06:59:59", True), ("2026-11-15T07:00:00", False),
                             ("2026-11-15T12:00:00", False)):
            with self.subTest(text=text):
                self.assertEqual(bedtime_state(bedtime, "Etc/GMT+7", at(text))["inside"], inside)
        state = bedtime_state(bedtime, "Etc/GMT+7", at("2026-11-15T03:00:00"))
        self.assertEqual((state["start"], state["end"]), (at("2026-11-14T21:00:00"), at("2026-11-15T07:00:00")))
        state = bedtime_state(bedtime, "Etc/GMT+7", at("2026-11-15T08:00:00"))
        self.assertEqual((state["start"], state["end"]), (at("2026-11-15T21:00:00"), at("2026-11-16T07:00:00")))

    def test_same_day_window(self):
        bedtime = {"start": "13:00", "end": "14:30"}
        self.assertFalse(bedtime_state(bedtime, "Etc/GMT+7", at("2026-11-14T12:59:59"))["inside"])
        self.assertTrue(bedtime_state(bedtime, "Etc/GMT+7", at("2026-11-14T14:29:59"))["inside"])
        state = bedtime_state(bedtime, "Etc/GMT+7", at("2026-11-14T14:30:00"))
        self.assertEqual((state["inside"], state["start"]), (False, at("2026-11-15T13:00:00")))

    def test_window_uses_the_policy_timezone_not_utc(self):
        bedtime = {"start": "21:00", "end": "07:00"}
        utc_evening = datetime.fromisoformat("2026-11-15T03:30:00+00:00").timestamp()  # 20:30 at UTC-7
        self.assertFalse(bedtime_state(bedtime, "Etc/GMT+7", utc_evening)["inside"])
        self.assertTrue(bedtime_state(bedtime, "UTC", utc_evening)["inside"])
        # A zone with daylight saving: windows follow local wall time.
        night = datetime.fromisoformat("2026-03-08T21:30:00-04:00").timestamp()  # New York, after spring forward
        state = bedtime_state(bedtime, "America/New_York", night)
        self.assertTrue(state["inside"])
        self.assertEqual(state["end"] - state["start"], 10 * 3600)


class BedtimeEnforcementTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.close)

    def run_until(self, policy, start, seconds, active=("game-alex",)):
        warnings, terminated, status = [], None, None
        for offset in range(0, seconds + 1, 5):
            status = self.ledger.tick(policy, active, start + offset)
            warnings.extend(dict(w, at=offset) for w in status["warnings"])
            if status["terminate"] and terminated is None:
                terminated = offset
        return status, warnings, terminated

    def test_bedtime_warns_ahead_then_save_grace_then_logout(self):
        policy = bedtime_policy("12:15", "07:00")
        status, warnings, terminated = self.run_until(policy, SATURDAY_NOON, 17 * 60)
        self.assertEqual([(w["kind"], w["seconds"], w["reason"], w["at"]) for w in warnings], [
            ("remaining", 600, "bedtime", 300), ("remaining", 300, "bedtime", 600),
            ("remaining", 60, "bedtime", 840), ("save", 60, "bedtime", 900)])
        self.assertEqual(terminated, 960)  # One full save minute after 12:15.
        child = status["children"]["game-alex"]
        self.assertEqual((child["reason"], child["in_bedtime"], child["remaining_seconds"]), (BEDTIME, True, 0))
        self.assertGreater(child["allowance_remaining_seconds"], 0)
        # Robin has no bedtime and is unaffected.
        self.assertIsNone(status["children"]["game-robin"]["reason"])
        self.assertEqual(status["children"]["game-robin"]["remaining_seconds"], 3600)

    def test_bedtime_warning_messages(self):
        account = SimpleNamespace(pw_uid=1003, pw_gid=1003, pw_dir="/home/game-alex")
        messages = []
        with patch.object(service, "account_for", return_value=account), \
             patch.object(service.subprocess, "run", side_effect=lambda argv, **kw: messages.append(argv[-1])):
            service.notify(installed_policy(), {"username": "game-alex", "kind": "remaining", "seconds": 300,
                                                "reason": "bedtime"})
            service.notify(installed_policy(), {"username": "game-alex", "kind": "save", "seconds": 60,
                                                "reason": "bedtime"})
            service.notify(installed_policy(), {"username": "game-alex", "kind": "remaining", "seconds": 300})
        self.assertEqual(messages[0], "Bedtime in 5 minute(s). Finish up and save your game.")
        self.assertIn("It's bedtime. Save and quit now", messages[1])
        self.assertIn("minute(s) of playtime left today", messages[2])

    def test_remaining_is_the_smaller_of_allowance_and_time_until_bedtime(self):
        policy = bedtime_policy("12:15", "07:00", daily_minutes=5)
        child = self.ledger.tick(policy, (), SATURDAY_NOON, quantum=0)["children"]["game-alex"]
        self.assertEqual(child["remaining_seconds"], 300)
        status = self.ledger.tick(policy, ["game-alex"], SATURDAY_NOON)
        self.assertEqual(status["warnings"][0]["reason"], "allowance")
        policy = bedtime_policy("12:15", "07:00", daily_minutes=60)
        child = self.ledger.tick(policy, (), SATURDAY_NOON + 0.5, quantum=0)["children"]["game-alex"]
        self.assertEqual((child["remaining_seconds"], child["allowance_remaining_seconds"]), (900, 3595))

    def test_no_time_left_takes_priority_and_is_published(self):
        policy = bedtime_policy("21:00", "07:00", daily_minutes=0)
        child = self.ledger.tick(policy, (), at("2026-11-14T22:00:00"), quantum=0)["children"]["game-alex"]
        self.assertEqual((child["reason"], child["exhausted"]), (NO_TIME_LEFT, True))
        self.assertEqual(describe(child), "Bedtime until 07:00")
        self.assertEqual(describe(dict(child, in_bedtime=False)), "No time left today")

    def test_crossing_midnight_new_day_stays_blocked_until_bedtime_ends(self):
        policy = bedtime_policy("21:00", "07:00")
        self.ledger.tick(policy, (), at("2026-11-14T20:00:00"), quantum=0)
        status = self.ledger.tick(policy, (), at("2026-11-15T00:00:00"), quantum=0)
        child = status["children"]["game-alex"]
        self.assertEqual((status["day"], child["reason"], child["remaining_seconds"]), ("2026-11-15", BEDTIME, 0))
        self.assertEqual(child["allowance_remaining_seconds"], 3600)
        child = self.ledger.tick(policy, (), at("2026-11-15T07:00:00"), quantum=0)["children"]["game-alex"]
        self.assertEqual((child["reason"], child["remaining_seconds"], child["exhausted"]), (None, 3600, False))

    def test_after_a_daytime_window_ends_play_and_warnings_resume(self):
        policy = bedtime_policy("12:00", "12:30")
        status, warnings, terminated = self.run_until(policy, SATURDAY_NOON, 70)
        self.assertEqual(terminated, 60)
        status = self.ledger.tick(policy, ["game-alex"], at("2026-11-14T12:30:00"))
        child = status["children"]["game-alex"]
        self.assertEqual((status["terminate"], child["exhausted"], child["save_grace_remaining"]), ([], False, 0))
        # The next day's window warns again from the start.
        status, warnings, _ = self.run_until(policy, at("2026-11-15T11:49:00"), 60)
        self.assertEqual([w["seconds"] for w in warnings], [600])

    def test_signing_in_during_bedtime_after_grace_is_logged_out_at_once(self):
        policy = bedtime_policy("12:00", "13:00")
        self.run_until(policy, SATURDAY_NOON, 70)
        self.ledger.tick(policy, (), SATURDAY_NOON + 300, quantum=0)
        status = self.ledger.tick(policy, ["game-alex"], SATURDAY_NOON + 305)
        self.assertEqual((status["terminate"], status["warnings"]), (["game-alex"], []))

    def test_weekend_boundary_uses_the_policy_timezone(self):
        policy = installed_policy()
        policy["children"]["game-alex"].update(weekday_minutes=30, weekend_minutes=120)
        ledger = self.ledger
        child = ledger.tick(policy, (), at("2026-11-13T23:59:59"), quantum=0)["children"]["game-alex"]
        self.assertEqual((child["daily_minutes"], child["weekend"], child["remaining_seconds"]), (30, False, 1800))
        status = ledger.tick(policy, (), at("2026-11-14T00:00:00"), quantum=0)
        child = status["children"]["game-alex"]
        self.assertEqual((status["day"], child["daily_minutes"], child["weekend"]), ("2026-11-14", 120, True))
        self.assertEqual(child["remaining_seconds"], 7200)
        # 03:00 UTC on Saturday is still Friday evening at UTC-7.
        other = Ledger(":memory:")
        self.addCleanup(other.close)
        utc_saturday = datetime.fromisoformat("2026-11-14T03:00:00+00:00").timestamp()
        status = other.tick(policy, (), utc_saturday, quantum=0)
        self.assertEqual((status["day"], status["children"]["game-alex"]["daily_minutes"]), ("2026-11-13", 30))
        # Sunday night to Monday switches back.
        status = ledger.tick(policy, (), at("2026-11-16T00:00:00"), quantum=0)
        self.assertEqual(status["children"]["game-alex"]["daily_minutes"], 30)

    def test_clock_rollback_keeps_the_ledger_days_weekend_allowance(self):
        policy = installed_policy()
        policy["children"]["game-alex"].update(weekday_minutes=30, weekend_minutes=120)
        self.ledger.tick(policy, (), at("2026-11-14T00:00:05"), quantum=0)
        status = self.ledger.tick(policy, (), at("2026-11-13T23:00:00"), quantum=0)
        self.assertEqual((status["day"], status["children"]["game-alex"]["daily_minutes"]), ("2026-11-14", 120))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.close)
        rows = [("2026-11-06", "game-alex", 5000, 0), ("2026-11-08", "game-alex", 3600, 900),
                ("2026-11-10", "game-robin", 89, 0), ("2026-11-14", "game-alex", 29, 1800),
                ("2026-11-14", "game-robin", 3630, 0)]
        self.ledger.db.executemany("INSERT INTO usage(day, username, used_seconds, bonus_seconds) VALUES (?,?,?,?)", rows)
        self.ledger.db.execute("INSERT INTO metadata VALUES ('latest_day', '2026-11-14')")
        self.ledger.db.commit()

    def test_last_seven_days_per_child_with_missing_days_as_zero(self):
        history = self.ledger.history(installed_policy(), SATURDAY_NOON)
        self.assertEqual(history["days"], ["2026-11-08", "2026-11-09", "2026-11-10", "2026-11-11",
                                           "2026-11-12", "2026-11-13", "2026-11-14"])
        alex = history["children"]["game-alex"]
        self.assertEqual(alex[0], {"day": "2026-11-08", "used_minutes": 60, "bonus_minutes": 15})
        self.assertEqual(alex[-1], {"day": "2026-11-14", "used_minutes": 0, "bonus_minutes": 30})
        self.assertEqual(alex[1]["used_minutes"], 0)
        robin = history["children"]["game-robin"]
        self.assertEqual((robin[2]["used_minutes"], robin[-1]["used_minutes"]), (1, 61))
        self.assertEqual(set(history["children"]), set(children(household.playtime_policy())))
        self.assertNotIn("2026-11-06", json.dumps(history))

    def test_history_is_read_only_and_follows_the_ledger_day(self):
        before = list(self.ledger.db.execute("SELECT * FROM metadata"))
        history = self.ledger.history(installed_policy(), at("2026-11-13T23:00:00"))  # Clock rolled back.
        self.assertEqual(history["days"][-1], "2026-11-14")
        self.assertEqual(list(self.ledger.db.execute("SELECT * FROM metadata")), before)

    def test_enforcer_publishes_history_and_features(self):
        policy = installed_policy()
        logind = SimpleNamespace(errors=(), skipped=frozenset(), active_children=lambda p: set(), terminate=Mock())
        published = []
        with patch.object(service, "load_policy", return_value=policy), \
             patch.object(service, "publish", side_effect=lambda status, enforcing: published.append(status)), \
             patch.object(service, "notify"):
            Enforcer(self.ledger, logind, clock=lambda: 1.0).step()
        status = dict(published[0], available=True)
        self.assertEqual(read_history(status)["children"]["game-alex"][-1]["day"], published[0]["day"])
        self.assertIn("bedtime", status["features"])
        self.assertIsNone(read_history({"history": {"days": "bad"}}))
        self.assertIsNone(read_history({}))

    def test_history_command_reads_only_the_public_status(self):
        status = {"available": True, "history": {"days": ["2026-11-14"], "children": {}}}
        output = io.StringIO()
        with patch.object(sys, "argv", ["game-room-time", "history"]), \
             patch.object(service, "read_status", return_value=status), \
             patch.object(service, "open_ledger") as ledger, patch.object(service.os, "geteuid", return_value=1003), \
             contextlib.redirect_stdout(output):
            service.main()
        ledger.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["days"], ["2026-11-14"])


class AdminOperationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "playtime.json"
        self.path.write_text(json.dumps(installed_policy()))
        self.usage = Path(folder.name) / "usage.sqlite3"
        for target, value in (("POLICY_PATH", self.path), ("root_owned", Mock()),
                              ("account_for", Mock()), ("open_ledger", lambda: Ledger(self.usage))):
            change = patch.object(service, target, value)
            change.start()
            self.addCleanup(change.stop)
        os_umask = os.umask(0o022)
        self.addCleanup(os.umask, os_umask)

    def admin(self, operation, username="game-alex", minutes=None, bedtime=None):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            service.admin(SimpleNamespace(operation=operation, username=username, minutes=minutes, bedtime=bedtime))
        return json.loads(output.getvalue())

    def child(self):
        return json.loads(self.path.read_text())["children"]["game-alex"]

    def test_weekday_weekend_and_bedtime_changes(self):
        self.admin("set-weekday", minutes=45)
        self.admin("set-weekend", minutes=90)
        result = self.admin("set-bedtime", bedtime={"start": "20:30", "end": "07:15"})
        self.assertEqual(result["bedtime"], {"start": "20:30", "end": "07:15"})
        self.assertEqual(self.child(), {"display_name": "Alex", "daily_minutes": 60, "uid": 1003,
                                        "weekday_minutes": 45, "weekend_minutes": 90,
                                        "bedtime": {"start": "20:30", "end": "07:15"}})
        self.assertEqual(json.loads(self.path.read_text())["children"]["game-robin"],
                         installed_policy()["children"]["game-robin"])
        self.admin("clear-bedtime")
        self.assertNotIn("bedtime", self.child())
        # set-limit means "the same every day" again, as the launcher shows it.
        self.assertEqual(self.admin("set-limit", minutes=75)["minutes"], 75)
        self.assertEqual(self.child(), {"display_name": "Alex", "daily_minutes": 75, "uid": 1003})

    def test_grant_still_adds_time_for_today_only(self):
        self.admin("grant", minutes=15)
        ledger = Ledger(self.usage)
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.tick(installed_policy(), (), quantum=0)["children"]["game-alex"]["bonus_minutes"], 15)
        self.assertEqual(self.child(), installed_policy()["children"]["game-alex"])

    def test_invalid_changes_leave_the_policy_untouched(self):
        before = self.path.read_bytes()
        for operation, minutes, bedtime in (("set-weekday", 1441, None), ("set-weekend", -1, None),
                                            ("set-bedtime", None, {"start": "21:00", "end": "21:00"}),
                                            ("set-bedtime", None, {"start": "9pm", "end": "07:00"}),
                                            ("set-bedtime", 30, {"start": "21:00", "end": "07:00"}),
                                            ("set-bedtime", None, None), ("clear-bedtime", 5, None),
                                            ("set-weekday", None, None), ("shell", 1, None)):
            with self.subTest(operation=operation, minutes=minutes, bedtime=bedtime), self.assertRaises(ValueError):
                self.admin(operation, minutes=minutes, bedtime=bedtime)
        with self.assertRaises(ValueError):
            self.admin("clear-bedtime", username=None)
        self.assertEqual(self.path.read_bytes(), before)

    def test_cli_values_are_parsed_strictly(self):
        def parse(operation, *values):
            return service.admin_arguments(SimpleNamespace(operation=operation, username="game-alex", values=list(values)))
        self.assertEqual(parse("set-weekend", "120").minutes, 120)
        self.assertEqual(parse("set-bedtime", "21:00", "07:00").bedtime, {"start": "21:00", "end": "07:00"})
        self.assertIsNone(parse("clear-bedtime").bedtime)
        for operation, values in (("grant", ("+15",)), ("grant", ("1_5",)), ("grant", ("15", "16")),
                                  ("set-bedtime", ("21:00",)), ("clear-bedtime", ("21:00",)), ("grant", ("٣",))):
            with self.subTest(values=values), self.assertRaises(ValueError):
                parse(operation, *values)


def status_for(child=None, updated_at=SATURDAY_NOON, enforcing=True, **extra):
    child = {"display_name": "Alex", "remaining_seconds": 1200, "allowance_remaining_seconds": 1200,
             "reason": None, "bedtime": None, **(child or {})}
    status = {"updated_at": updated_at, "enforcing": enforcing, "timezone": "Etc/GMT+7",
              "children": {"game-alex": child}, "untimed": [], **extra}
    status["available"] = enforcing and 0 <= SATURDAY_NOON - updated_at <= 20
    return status


def no_group(name):
    raise KeyError(name)


class LoginGateDecisionTests(unittest.TestCase):
    def test_children_come_from_the_group_or_the_policy(self):
        with patch.object(service.grp, "getgrnam", no_group):
            self.assertTrue(service.is_child("game-alex", household.playtime_policy))
            for user in ("sam", "game-sam", "game-jordan", "root", "game-alex2"):
                self.assertFalse(service.is_child(user, household.playtime_policy))
            self.assertFalse(service.is_child("game-alex", Mock(side_effect=OSError("no policy"))))
        group = SimpleNamespace(gr_mem=["game-kid"])
        with patch.object(service.grp, "getgrnam", return_value=group):
            # A group member is a child even when the policy can't be read.
            self.assertTrue(service.is_child("game-kid", Mock(side_effect=OSError("no policy"))))

    def test_child_refused_when_timer_status_stale_missing_or_not_enforcing(self):
        for status in (status_for(updated_at=SATURDAY_NOON - 21), status_for(enforcing=False),
                       {"available": False, "children": {}}, status_for(untimed=["game-alex"]),
                       dict(status_for(), children={}), status_for({"remaining_seconds": "lots", "allowance_remaining_seconds": "x"}),
                       None):
            with self.subTest(status=status):
                allowed, message = login_decision("game-alex", status, SATURDAY_NOON)
                self.assertFalse(allowed)
                self.assertIn("timer is not running", message)

    def test_child_refused_without_time_left_or_at_bedtime(self):
        allowed, message = login_decision("game-alex", status_for({"remaining_seconds": 0, "allowance_remaining_seconds": 0,
                                                                    "reason": NO_TIME_LEFT}), SATURDAY_NOON)
        self.assertEqual((allowed, message), (False, "No playtime left today. Ask a parent if you need extra time."))
        # Bedtime starting after the status was written is still caught.
        status = status_for({"bedtime": {"start": "12:00", "end": "07:00"}}, updated_at=SATURDAY_NOON - 10)
        self.assertEqual(login_decision("game-alex", status, SATURDAY_NOON),
                         (False, "It's bedtime. Playtime starts again at 07:00."))
        # Bedtime that ended seconds ago no longer refuses.
        ended = status_for({"bedtime": {"start": "21:00", "end": "12:00"}, "remaining_seconds": 0, "reason": BEDTIME},
                           updated_at=SATURDAY_NOON - 5)
        self.assertEqual(login_decision("game-alex", ended, SATURDAY_NOON), (True, ""))

    def test_child_allowed_with_time_and_outside_bedtime(self):
        status = status_for({"bedtime": {"start": "21:00", "end": "07:00"}})
        self.assertEqual(login_decision("game-alex", status, SATURDAY_NOON), (True, ""))


class LoginCheckTests(unittest.TestCase):
    def setUp(self):
        change = patch.object(service.grp, "getgrnam", no_group)
        change.start()
        self.addCleanup(change.stop)

    def test_adult_exits_zero_without_reading_the_status(self):
        with patch.object(service, "read_status", side_effect=AssertionError("read")), \
             patch.object(service, "root_owned", side_effect=AssertionError("stat")), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            for user in ("sam", "root", "game-sam", "game-jordan", "", None):
                self.assertEqual(service.login_check(user, path="/nonexistent/status.json",
                                                     policy_loader=household.playtime_policy), 0)
        self.assertEqual(output.getvalue(), "")

    def test_child_fails_closed_on_missing_or_untrusted_status(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "status.json"
            for setup in (lambda: None, lambda: path.write_text(json.dumps(status_for()))):
                setup()
                with contextlib.redirect_stdout(io.StringIO()) as output:  # Not root-owned here: refused.
                    self.assertEqual(service.login_check("game-alex", path=path, now=SATURDAY_NOON, policy_loader=household.playtime_policy), 1)
                self.assertIn("timer is not running", output.getvalue())

    def test_child_uses_fresh_root_owned_status(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "status.json"
            with patch.object(service, "root_owned"):
                path.write_text(json.dumps(status_for()))
                self.assertEqual(service.login_check("game-alex", path=path, now=SATURDAY_NOON, policy_loader=household.playtime_policy), 0)
                path.write_text(json.dumps(status_for({"reason": NO_TIME_LEFT, "remaining_seconds": 0,
                                                       "allowance_remaining_seconds": 0})))
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(service.login_check("game-alex", path=path, now=SATURDAY_NOON, policy_loader=household.playtime_policy), 1)
                self.assertEqual(output.getvalue(), "No playtime left today. Ask a parent if you need extra time.\n")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(service.login_check("game-alex", path=path, now=SATURDAY_NOON + 60, policy_loader=household.playtime_policy), 1)

    def test_cli_takes_the_user_from_pam(self):
        with patch.object(sys, "argv", ["game-room-time", "login-check"]), \
             patch.dict(os.environ, {"PAM_USER": "sam"}), patch.object(service.signal, "signal"), \
             patch.object(service, "load_policy", household.playtime_policy), \
             patch.object(service.signal, "alarm"), patch.object(service, "read_status") as read:
            with self.assertRaises(SystemExit) as exit:
                service.main()
        self.assertEqual(exit.exception.code, 0)
        read.assert_not_called()

    def test_shell_wrapper_allows_non_children_without_starting_python(self):
        wrapper = ROOT / "game_room/deployment/game-room-login-gate"
        self.assertTrue(os.access(wrapper, os.X_OK))
        for user in ("root", pwd.getpwuid(os.getuid()).pw_name):
            # An empty PATH proves nothing else is consulted; python3 would need it... and is not run.
            result = subprocess.run(["/bin/sh", str(wrapper)], env={"PAM_USER": user, "PATH": ""},
                                    capture_output=True, timeout=5)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""), user)
        text = wrapper.read_text()
        self.assertIn('*" gameroom-children "*)', text)
        self.assertIn("|| exec $CHECK", text)  # An account id can't describe is checked, not waved through.
        self.assertIn('CHECK="/usr/bin/python3 -I /opt/game-room-playtime/playtime_service.py login-check"', text)

    def test_pam_snippet_skips_non_children_and_is_account_only(self):
        lines = [line.split() for line in (ROOT / "game_room/deployment/game-room-child-gate.pam").read_text().splitlines()
                 if line.strip() and not line.startswith("#")]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line[0] == "account" for line in lines))
        self.assertEqual(lines[0], ["account", "[success=1", "default=ignore]", "pam_succeed_if.so", "quiet",
                                    "user", "notingroup", "gameroom-children"])
        self.assertEqual(lines[1], ["account", "required", "pam_exec.so", "quiet", "stdout",
                                    "/usr/local/sbin/game-room-login-gate"])


installer = importlib.import_module("game_room.install_playtime")

LIGHTDM_TEXT = b"""#%PAM-1.0
auth    requisite       pam_nologin.so
auth    sufficient      pam_succeed_if.so user ingroup nopasswdlogin
@include common-auth
-auth    optional        pam_gnome_keyring.so
@include common-account
session required        pam_limits.so
@include common-session
@include common-password
"""
AUTOLOGIN_TEXT = b"""#%PAM-1.0
auth    requisite       pam_nologin.so
auth    required        pam_permit.so
@include common-account
@include common-session
@include common-password
"""


class LoginGateInstallerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "etc/pam.d").mkdir(parents=True)
        (self.root / "usr/local/sbin").mkdir(parents=True)
        (self.root / "state").mkdir()
        self.lightdm = self.root / "etc/pam.d/lightdm"
        self.autologin = self.root / "etc/pam.d/lightdm-autologin"
        self.lightdm.write_bytes(LIGHTDM_TEXT)
        self.autologin.write_bytes(AUTOLOGIN_TEXT)
        files = {source: (self.root / str(destination).lstrip("/"), mode)
                 for source, (destination, mode) in installer.GATE_FILES.items()}
        self.probes, self.commands = [], []
        def probe(wrapper, user):
            self.probes.append(user)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        for name, value in (("GATE_FILES", files), ("GATE_SERVICES", (self.lightdm, self.autologin)),
                            ("GATE_REQUIRED_SERVICE", self.lightdm), ("STATE_DIR", self.root / "state"),
                            ("GATE_MANIFEST", self.root / "state/login-gate.json"), ("root_owned", Mock()),
                            ("login_gate_problems", Mock(return_value=[])), ("probe_gate", Mock(side_effect=probe)),
                            ("load_policy", household.installed_playtime_policy),
                            ("run", Mock(side_effect=lambda *argv: self.commands.append(argv)))):
            change = patch.object(installer, name, value)
            change.start()
            self.addCleanup(change.stop)
        change = patch("game_room.playtime_service.root_owned")
        change.start()
        self.addCleanup(change.stop)
        # As on a computer without the group yet, whatever this one has.
        change = patch.object(installer.grp, "getgrnam", no_group)
        change.start()
        self.addCleanup(change.stop)
        self.files = files

    def quiet(self, function):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            function()
        return output.getvalue()

    def test_gate_block_goes_before_common_account_and_removal_restores_exactly(self):
        updated = installer.gated(LIGHTDM_TEXT)
        lines = updated.decode().splitlines()
        index = lines.index("@include common-account")
        self.assertEqual(lines[index - 1], "account substack game-room-child-gate")
        self.assertEqual(updated.count(b"game-room-child-gate"), 2)
        self.assertEqual(installer.ungated(updated), LIGHTDM_TEXT)
        self.assertIsNone(installer.ungated(LIGHTDM_TEXT))
        with self.assertRaisesRegex(ValueError, "already present"):
            installer.gated(updated)
        for unfamiliar in (b"account required pam_unix.so\n", LIGHTDM_TEXT + b"@include common-account\n"):
            with self.assertRaisesRegex(ValueError, "exactly one"):
                installer.gated(unfamiliar)
        with self.assertRaisesRegex(ValueError, "changed by hand"):
            installer.ungated(updated.replace(b"account substack", b"account   substack"))

    def test_install_then_remove(self):
        output = self.quiet(installer.install_login_gate)
        self.assertIn("game-alex: allowed now", output)
        self.assertEqual(self.probes, ["root", "sam", "game-sam", "game-jordan", "game-alex", "game-robin"])
        self.assertEqual(self.commands, [("/usr/sbin/groupadd", "--system", "-f", "gameroom-children"),
                                         ("/usr/bin/gpasswd", "-M", "game-alex,game-robin", "gameroom-children")])
        for source, (path, mode) in self.files.items():
            self.assertEqual(path.read_bytes(), source.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o777, mode)
        self.assertEqual(self.lightdm.read_bytes(), installer.gated(LIGHTDM_TEXT))
        self.assertEqual(self.autologin.read_bytes(), installer.gated(AUTOLOGIN_TEXT))
        record = json.loads(installer.GATE_MANIFEST.read_text())
        self.assertEqual(record["services"][str(self.lightdm)]["original"], LIGHTDM_TEXT.decode())
        self.assertEqual(installer.GATE_MANIFEST.stat().st_mode & 0o777, 0o600)
        self.assertIn("restored to its original", self.quiet(installer.remove_login_gate))
        self.assertEqual((self.lightdm.read_bytes(), self.autologin.read_bytes()), (LIGHTDM_TEXT, AUTOLOGIN_TEXT))
        self.assertFalse(any(path.exists() for path, _ in self.files.values()))
        self.assertFalse(installer.GATE_MANIFEST.exists())
        self.assertTrue(installer.GATE_MANIFEST.with_name("login-gate.removed.json").exists())

    def test_failed_edit_rolls_back_everything(self):
        real = installer.atomic_bytes
        calls = []
        def flaky(path, content, mode):
            calls.append(path)
            if path == self.autologin and len(calls) == 2:
                raise OSError("fixture failure")
            real(path, content, mode)
        with patch.object(installer, "atomic_bytes", side_effect=flaky), self.assertRaises(OSError):
            self.quiet(installer.install_login_gate)
        self.assertEqual((self.lightdm.read_bytes(), self.autologin.read_bytes()), (LIGHTDM_TEXT, AUTOLOGIN_TEXT))
        self.assertFalse(any(path.exists() for path, _ in self.files.values()))
        self.assertFalse(installer.GATE_MANIFEST.exists())

    def test_adult_probe_failure_installs_nothing(self):
        installer.probe_gate.side_effect = lambda wrapper, user: SimpleNamespace(
            returncode=1 if user == "sam" else 0, stdout="", stderr="")
        with self.assertRaisesRegex(ValueError, "did not allow sam"):
            self.quiet(installer.install_login_gate)
        self.assertEqual(self.lightdm.read_bytes(), LIGHTDM_TEXT)
        self.assertFalse(any(path.exists() for path, _ in self.files.values()))

    def test_crashing_child_probe_installs_nothing(self):
        installer.probe_gate.side_effect = lambda wrapper, user: SimpleNamespace(
            returncode=1 if user in ("game-alex", "game-robin") else 0, stdout="", stderr="Traceback ...")
        with self.assertRaisesRegex(ValueError, "failed unexpectedly"):
            self.quiet(installer.install_login_gate)
        self.assertEqual(self.lightdm.read_bytes(), LIGHTDM_TEXT)

    def test_prerequisites_and_existing_installation_are_refused(self):
        installer.login_gate_problems.return_value = ["The installed timer predates the login check; run --upgrade first."]
        with self.assertRaisesRegex(ValueError, "--upgrade first"):
            installer.install_login_gate()
        self.assertFalse(any(path.exists() for path, _ in self.files.values()))

    def test_removal_after_a_package_update_removes_only_our_lines(self):
        self.quiet(installer.install_login_gate)
        self.lightdm.write_bytes(self.lightdm.read_bytes() + b"session optional pam_new.so\n")
        self.autologin.write_bytes(AUTOLOGIN_TEXT)  # A package reset this file.
        output = self.quiet(installer.remove_login_gate)
        self.assertIn("removed only the gate lines", output)
        self.assertIn("already absent", output)
        self.assertEqual(self.lightdm.read_bytes(), LIGHTDM_TEXT + b"session optional pam_new.so\n")

    def test_real_problem_checks_are_read_only(self):
        # A separate copy: this class patches the shared module's checks.
        spec2 = importlib.util.spec_from_file_location("game_room._install_playtime_plan",
                                                       ROOT / "game_room/install_playtime.py")
        fresh = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(fresh)
        code = self.root / "opt/playtime_service.py"
        code.parent.mkdir()
        code.write_text("def login_check(): pass\n")
        files = dict(fresh.FILES)
        files[fresh.PACKAGE / "playtime_service.py"] = (code, 0o644)
        with patch.object(fresh, "FILES", files), patch.object(fresh, "GATE_SERVICES", (self.lightdm, self.autologin)), \
             patch.object(fresh, "GATE_REQUIRED_SERVICE", self.lightdm), \
             patch.object(fresh, "GATE_MANIFEST", self.root / "state/login-gate.json"), \
             patch.object(fresh, "GATE_FILES", self.files), \
             patch.object(fresh, "read_status", return_value={"available": True}):
            before = (self.lightdm.read_bytes(), self.autologin.read_bytes())
            plan = fresh.login_gate_plan()
            self.assertEqual((self.lightdm.read_bytes(), self.autologin.read_bytes()), before)
            self.assertEqual(plan["prerequisites"], [])
            self.assertIn("+account substack game-room-child-gate", plan["edits"][str(self.lightdm)])
            code.write_text("# old timer\n")
            self.assertIn("run --upgrade first", " ".join(fresh.login_gate_problems()))
        with patch.object(fresh, "FILES", files), patch.object(fresh, "GATE_SERVICES", (self.lightdm,)), \
             patch.object(fresh, "GATE_REQUIRED_SERVICE", self.lightdm), \
             patch.object(fresh, "GATE_MANIFEST", self.root / "state/login-gate.json"), \
             patch.object(fresh, "GATE_FILES", self.files), \
             patch.object(fresh, "read_status", return_value={"available": False}):
            self.assertIn("not running", " ".join(fresh.login_gate_problems()))


class PinHelperScheduleTests(unittest.TestCase):
    def test_new_operations_validate_strictly(self):
        base = {"pin": "731926", "username": "game-robin"}
        valid = [dict(base, operation="set-weekday", minutes=0), dict(base, operation="set-weekend", minutes=1440),
                 dict(base, operation="set-bedtime", start="21:00", end="07:00"), dict(base, operation="clear-bedtime"),
                 dict(base, operation="set-limit", minutes=60), dict(base, operation="grant", minutes=15)]
        for data in valid:
            self.assertEqual(pin.validate_request(dict(data), household.family()["children"]), data)
        invalid = [dict(base, operation="set-weekday", minutes=1441), dict(base, operation="set-weekend", minutes=True),
                   dict(base, operation="grant", minutes=0), dict(base, operation="set-weekday"),
                   dict(base, operation="set-bedtime", start="21:00", end="21:00"),
                   dict(base, operation="set-bedtime", start="21:00", end="7:00"),
                   dict(base, operation="set-bedtime", start="21:00", end="24:00"),
                   dict(base, operation="set-bedtime", start=2100, end="07:00"),
                   dict(base, operation="set-bedtime", start="21:00", end="07:00", minutes=5),
                   dict(base, operation="clear-bedtime", minutes=0), dict(base, operation="clear-bedtime", start="21:00"),
                   dict(base, operation="set-bedtime", start="21:00", end="07:00", username="sam"),
                   dict(base, operation="clear-bedtime", username="game-sam"),
                   dict(base, operation="clear-bedtime", pin="12345"), dict(base, operation="repair-day"),
                   dict(base, operation="set-bedtime", start="21:00\n", end="07:00")]
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(ValueError):
                pin.validate_request(data, household.family()["children"])

    def fake_timer(self, operations):
        module = types.ModuleType("playtime_service")
        module.admin = Mock()
        if operations is not None:
            module.ADMIN_OPERATIONS = operations
        return module

    def apply(self, data, operations=service.ADMIN_OPERATIONS):
        module = self.fake_timer(operations)
        with patch.dict(sys.modules, {"playtime_service": module}), patch.object(pin, "checked"), \
             patch.object(sys, "path", list(sys.path)):
            pin.apply_request(data)
        return module.admin

    def test_bedtime_and_minutes_reach_the_timer_unchanged(self):
        admin = self.apply({"operation": "set-bedtime", "username": "game-alex", "start": "20:30", "end": "06:45"})
        args = admin.call_args.args[0]
        self.assertEqual((args.operation, args.username, args.minutes, args.bedtime),
                         ("set-bedtime", "game-alex", None, {"start": "20:30", "end": "06:45"}))
        admin = self.apply({"operation": "grant", "username": "game-robin", "minutes": 15})
        args = admin.call_args.args[0]
        self.assertEqual((args.operation, args.minutes, args.bedtime), ("grant", 15, None))

    def test_older_timer_is_never_sent_an_operation_it_would_misread(self):
        with self.assertRaisesRegex(ValueError, "Update the playtime timer"):
            self.apply({"operation": "set-weekday", "username": "game-alex", "minutes": 30}, operations=None)
        self.apply({"operation": "set-limit", "username": "game-alex", "minutes": 30}, operations=None).assert_called_once()

    def test_pin_request_authorizes_exactly_one_schedule_change(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch.object(pin, "ITERATIONS", 1000):
            store = pin.PinStore(Path(folder.name) / "parent-pin.json")
            store.configure("731926")
            data = {"pin": "731926", "operation": "set-bedtime", "username": "game-alex",
                    "start": "21:00", "end": "07:00"}
            applied = []
            def request(body):
                with patch.object(pin.os, "geteuid", return_value=0), patch.dict(os.environ, PKEXEC_UID="0"), \
                     patch.object(pin, "read_payload", return_value=body), patch.object(pin, "PinStore", return_value=store), \
                     patch.object(pin.signal, "signal"), patch.object(pin.signal, "alarm"), patch.object(pin.os, "umask"), \
                     patch.object(pin, "apply_request", side_effect=lambda d: applied.append(dict(d))), \
                     patch.object(pin, "checked"), patch.object(pin, "household", household.family), \
                     patch.object(pin.sys, "stdin", SimpleNamespace(buffer=None)):
                    pin.main(["request"])
            request(dict(data))
            self.assertEqual(applied, [data])
            with self.assertRaisesRegex(ValueError, "Incorrect"):
                request(dict(data, pin="000000"))
            self.assertEqual(len(applied), 1)

    def test_installed_operations_reads_the_root_owned_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "parent_controls.py"
            self.assertEqual(pin.installed_operations(path), ())
            path.write_text(Path(pin.__file__).read_text())
            with patch.object(pin.Path, "stat", return_value=SimpleNamespace(st_uid=0)):
                self.assertIn("set-bedtime", pin.installed_operations(path))
                path.write_text("old helper: set-limit and grant only")
                self.assertEqual(pin.installed_operations(path), ("set-limit", "grant"))
            self.assertEqual(pin.installed_operations(path), ())  # Not root-owned here.


parent_installer = importlib.import_module("game_room.install_parent_controls")


class ParentUpgradeOrderTests(unittest.TestCase):
    def test_upgrade_notes_an_older_timer(self):
        import hashlib
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = parent_installer.PACKAGE / "parent_controls.py"
            dest = root / "parent_controls.py"
            dest.write_bytes(b"previous helper")
            manifest = root / "install.json"
            manifest.write_text(json.dumps({"files": {str(dest): hashlib.sha256(b"previous helper").hexdigest()}}))
            timer = root / "playtime_service.py"
            files = {source: (dest, 0o644)}
            with patch.object(parent_installer, "FILES", files), patch.object(parent_installer, "MANIFEST", manifest), \
                 patch.object(parent_installer, "TIMER_SERVICE", timer), patch.object(parent_installer, "root_owned"), \
                 patch("game_room.playtime_service.root_owned"), patch.object(parent_installer.os, "geteuid", return_value=0):
                for body, noted in ((b"# old timer\n", True), (b"ADMIN_OPERATIONS = ()\n", False)):
                    timer.write_bytes(body)
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        parent_installer.upgrade()
                    self.assertEqual("install-playtime --upgrade" in output.getvalue(), noted)
            self.assertEqual(dest.read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
