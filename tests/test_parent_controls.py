import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import household
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from game_room import parent_controls as pin


class ParentControlsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "parent-pin.json"
        self.store = pin.PinStore(self.path)
        self.secret = "731926"

    def test_hash_has_random_salt_and_no_plaintext_and_private_permissions(self):
        self.store.configure(self.secret)
        first = json.loads(self.path.read_text())
        self.assertNotIn(self.secret, self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.store.configure(self.secret)
        second = json.loads(self.path.read_text())
        self.assertNotEqual(first["salt"], second["salt"])
        self.assertNotEqual(first["digest"], second["digest"])
        self.assertTrue(pin.configured(self.path.with_name("parent-pin-status.json")))

    def test_correct_pin_authorizes_only_supplied_action_and_no_unlock_token(self):
        self.store.configure(self.secret)
        action = Mock()
        self.store.authorize(self.secret, action)
        action.assert_called_once_with()
        with self.assertRaisesRegex(ValueError, "Incorrect"):
            self.store.authorize("000000", action)
        action.assert_called_once_with()

    def test_lockout_survives_new_instance_clock_rollback_and_allows_after_cooldown(self):
        self.store.configure(self.secret)
        record = json.loads(self.path.read_text())
        now = record["last_seen"] + 1
        action = Mock()
        for _ in range(pin.ATTEMPTS):
            with self.assertRaisesRegex(ValueError, "Incorrect"):
                self.store.authorize("000000", action, now=now)
        for current in (now + 1, now - 1000):
            with self.assertRaisesRegex(ValueError, "Too many attempts"):
                pin.PinStore(self.path).authorize(self.secret, action, now=current)
        action.assert_not_called()
        pin.PinStore(self.path).authorize(self.secret, action, now=now + pin.LOCK_SECONDS + 1)
        action.assert_called_once_with()

    def test_correct_pin_clears_failures_even_if_action_fails(self):
        self.fast()
        self.store.configure(self.secret)
        with self.assertRaisesRegex(ValueError, "Incorrect"):
            self.store.authorize("000000", Mock())
        with self.assertRaises(RuntimeError):
            self.store.authorize(self.secret, Mock(side_effect=RuntimeError("fixture")))
        record = json.loads(self.path.read_text())
        self.assertEqual((record["failures"], record["failed_attempts"], record["locked_until"]), (0, 0, 0))

    def test_failed_attempts_are_public_without_secrets_and_reset_on_success(self):
        self.fast()
        status_path = self.path.with_name("parent-pin-status.json")
        self.store.configure(self.secret)
        self.assertEqual(pin.status(status_path)["failed_attempts"], 0)
        for _ in range(3):
            with self.assertRaisesRegex(ValueError, "Incorrect"):
                self.store.authorize("000000", Mock(), now=1e9)
        public = pin.status(status_path)
        self.assertEqual((public["failed_attempts"], public["last_failure"]), (3, 1e9))
        self.assertNotIn("digest", status_path.read_text())
        self.assertEqual(status_path.stat().st_mode & 0o777, 0o644)
        self.store.authorize(self.secret, Mock(), now=1e9 + 1)
        self.assertEqual(pin.status(status_path)["failed_attempts"], 0)
        self.assertTrue(pin.configured(status_path))
        status_path.write_text("[]")
        self.assertFalse(pin.configured(status_path))
        self.assertEqual(pin.status(status_path)["failed_attempts"], 0)

    def test_old_record_without_new_counters_still_authorizes(self):
        self.fast()
        self.store.configure(self.secret)
        record = json.loads(self.path.read_text())
        for key in ("lockouts", "failed_attempts", "last_failure"):
            del record[key]
        pin.write_json(self.path, record)
        action = Mock()
        self.store.authorize(self.secret, action)
        action.assert_called_once_with()

    def fast(self):
        # The lockout arithmetic, not the work factor, is under test here.
        change = patch.object(pin, "ITERATIONS", 1000)
        change.start()
        self.addCleanup(change.stop)

    def lock_out(self, now):
        for _ in range(pin.ATTEMPTS):
            with self.assertRaisesRegex(ValueError, "Incorrect"):
                self.store.authorize("000000", Mock(), now=now)

    def test_lockout_grows_per_lockout_and_resets_after_success(self):
        self.fast()
        self.store.configure(self.secret)
        now = json.loads(self.path.read_text())["last_seen"] + 1
        for expected in (300, 600, 1200):
            self.lock_out(now)
            self.assertEqual(json.loads(self.path.read_text())["locked_until"], now + expected)
            now += expected
        self.assertEqual(pin.lock_seconds(20), pin.MAX_LOCK_SECONDS)
        self.store.authorize(self.secret, Mock(), now=now)
        self.lock_out(now)
        self.assertEqual(json.loads(self.path.read_text())["locked_until"], now + pin.LOCK_SECONDS)

    def test_forward_clock_skew_cannot_make_lockout_permanent(self):
        self.fast()
        self.store.configure(self.secret)
        real = json.loads(self.path.read_text())["last_seen"] + 1
        future = real + 30 * 86400
        self.lock_out(future)
        action = Mock()
        with self.assertRaisesRegex(ValueError, "Too many attempts"):
            self.store.authorize(self.secret, action, now=real)
        record = json.loads(self.path.read_text())
        self.assertEqual((record["last_seen"], record["locked_until"]), (real, real + pin.LOCK_SECONDS))
        self.store.authorize(self.secret, action, now=real + pin.LOCK_SECONDS + 1)
        action.assert_called_once_with()

    def test_sqlite_error_from_action_gets_fixed_message(self):
        import sqlite3
        with patch.object(pin, "main", side_effect=sqlite3.OperationalError("database is locked /var/lib/x")):
            with self.assertRaises(SystemExit) as exit:
                pin.run([])
        self.assertEqual(exit.exception.code, "Parent controls failed; check installation and try again.")

    def test_missing_private_record_does_not_authorize_even_with_public_status(self):
        self.path.with_name("parent-pin-status.json").write_text('{"configured": true}')
        action = Mock()
        with self.assertRaisesRegex(ValueError, "Set up"):
            self.store.authorize(self.secret, action)
        action.assert_not_called()

    def test_publicly_readable_record_rejected(self):
        self.store.configure(self.secret)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "permissions"):
            self.store.authorize(self.secret, Mock())

    def test_symlinked_lock_and_record_rejected(self):
        target = self.path.parent / "untouched"
        target.write_text("fixture")
        lock = self.path.with_suffix(".lock")
        lock.symlink_to(target)
        with self.assertRaises(OSError):
            self.store.configure(self.secret)
        self.assertEqual(target.read_text(), "fixture")
        lock.unlink()
        self.store.configure(self.secret)
        self.path.unlink()
        self.path.symlink_to(target)
        with self.assertRaises(ValueError):
            self.store.authorize(self.secret, Mock())

    def test_pin_format_and_action_scope(self):
        for bad in ("12345", "x" * 6, "１２３４５６", 123456, "1" * 13):
            with self.assertRaises(ValueError):
                pin.validate_pin(bad)
        valid = dict(pin=self.secret, operation="grant", username="game-alex", minutes=15)
        self.assertEqual(pin.validate_request(valid, household.family()["children"]), valid)
        for change in ({"operation": "shell"}, {"username": "sam"}, {"username": "game-sam"},
                       {"minutes": True}, {"minutes": 1441}, {"minutes": 0}, {"path": "/tmp/no"}):
            with self.assertRaises(ValueError):
                pin.validate_request(dict(valid, **change), household.family()["children"])

    def test_payload_errors_do_not_echo_secret_and_input_is_bounded(self):
        for value in (b"x" * 513, b'"secret content"', b'{not-json-secret}'):
            with self.assertRaises(ValueError) as error:
                pin.read_payload(io.BytesIO(value))
            self.assertNotIn("secret", str(error.exception))
        self.assertEqual(pin.read_payload(io.BytesIO(b'{"pin":"731926"}')), {"pin": self.secret})

    def test_command_and_caller_rejected_before_reading_stdin(self):
        with patch.object(pin.os, "geteuid", return_value=0), patch.dict(os.environ, {"PKEXEC_UID": "0"}):
            with self.assertRaisesRegex(ValueError, "Unknown"):
                pin.main(["request", "configure"])
        with patch.object(pin.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(ValueError, "installed"):
                pin.main(["configure"])

    def test_restore_approval_binds_caller_game_and_version(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        self.store.configure(self.secret)
        data = dict(operation="approve-restore", owner=1000, game="super-mario-bros-3-state-0",
                    version="1"*20 + "-" + "a"*32, pin=self.secret)
        def request(body, caller):
            out = io.StringIO()
            with patch.object(pin.os, "geteuid", return_value=0), patch.dict(os.environ, PKEXEC_UID=str(caller)), \
                 patch.object(pin, "read_payload", return_value=body), patch.object(pin, "PinStore", return_value=self.store), \
                 patch.object(pin.signal, "signal"), patch.object(pin.signal, "alarm"), patch.object(pin.os, "umask"), \
                 patch.object(pin, "checked"), patch.object(pin, "household", household.family), \
                 patch.object(pin.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="sam" if caller == 1000 else "game-alex")), \
                 patch.object(pin.sys, "stdin", SimpleNamespace(buffer=None)), redirect_stdout(out):
                pin.main(["request"])
            return json.loads(out.getvalue())
        self.assertEqual(request(data, 1000), {k: data[k] for k in ("owner", "game", "version")})
        for change in ({"owner": 1}, {"game": "../escape"}, {"pin": "111111"}, {"version": "../escape"}):
            with self.assertRaises(ValueError):
                request(dict(data, **change), 1000)

    def test_policy_separates_authenticated_configuration_from_pin_requests(self):
        root = Path(__file__).resolve().parent.parent
        actions = ET.parse(root / "game_room/deployment/org.gameroom.parent.policy").getroot().findall("action")
        self.assertEqual(len(actions), 2)
        for action in actions:
            mode = action.get("id").split(".")[-1]
            required = "auth_admin" if mode == "configure" else "yes"
            self.assertTrue(all(v.text == required for v in action.find("defaults")))
            annotations = {v.get("key"): v.text for v in action.findall("annotate")}
            self.assertEqual(annotations["org.freedesktop.policykit.exec.path"], pin.HELPER)
            self.assertEqual(annotations["org.freedesktop.policykit.exec.argv1"], mode)


if __name__ == "__main__":
    unittest.main()


class HouseholdTests(unittest.TestCase):
    def test_callers_and_children_come_from_the_installed_policy(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "playtime.json"
        path.write_text(json.dumps(household.playtime_policy()))
        with patch.object(pin, "checked"):
            self.assertEqual(pin.household(path), household.family())
            legacy = household.playtime_policy()
            del legacy["owner"]
            path.write_text(json.dumps(legacy))
            with self.assertRaisesRegex(ValueError, "--upgrade"):
                pin.household(path)
            path.write_text(json.dumps(dict(household.playtime_policy(), adults=["bad name"])))
            with self.assertRaisesRegex(ValueError, "unreadable"):
                pin.household(path)
        path.write_text(json.dumps(household.playtime_policy()))
        with patch.object(pin.os, "geteuid", return_value=0), \
                self.assertRaisesRegex(ValueError, "ownership or permissions"):
            pin.household(path)  # The helper runs as root; this file isn't root's.

    def test_an_account_outside_the_household_is_refused(self):
        with patch.object(pin.os, "geteuid", return_value=0), patch.dict(os.environ, PKEXEC_UID="1005"), \
             patch.object(pin, "household", household.family), \
             patch.object(pin.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="visitor")):
            with self.assertRaisesRegex(ValueError, "cannot use"):
                pin.main(["request"])
