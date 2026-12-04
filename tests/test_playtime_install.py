import contextlib
import importlib
import importlib.util
import io
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest

import household
from unittest.mock import patch

installer = importlib.import_module("game_room.install_playtime")


class InstallationFixture(unittest.TestCase):
    """Exercise packaging/rollback in a temporary tree, never the real system."""
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.policy = household.playtime_policy()
        self.policy["children"]["game-alex"]["uid"] = 1103
        self.policy["children"]["game-robin"]["uid"] = 1104
        files = {source: (self.root / str(destination).lstrip("/"), mode)
                 for source, (destination, mode) in installer.FILES.items()}
        for name, value in (("FILES", files), ("STATE_DIR", self.root / "state"),
                            ("POLICY_PATH", self.root / "etc/game-room/playtime.json"),
                            ("MANIFEST", self.root / "state/install.json"),
                            # Not every test computer has polkit or libnotify installed.
                            ("REQUIRED_EXECUTABLES", (sys.executable,))):
            change = patch.object(installer, name, value)
            change.start()
            self.addCleanup(change.stop)
        change = patch.object(installer, "root_owned")
        change.start()
        self.addCleanup(change.stop)
        change = patch("game_room.playtime_service.root_owned")
        change.start()
        self.addCleanup(change.stop)
        change = patch.object(installer, "policy_for_accounts", return_value=(self.policy, []))
        change.start()
        self.addCleanup(change.stop)
        self.commands = []
        change = patch.object(installer, "run", side_effect=lambda *argv: self.commands.append(argv))
        change.start()
        self.addCleanup(change.stop)
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)

    def install(self):
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install()


class InstallationFixtureTests(InstallationFixture):
    def test_install_and_remove_preserve_policy_and_ledger(self):
        self.install()
        policy = installer.POLICY_PATH.read_bytes()
        ledger = installer.STATE_DIR / "usage.sqlite3"
        ledger.write_bytes(b"untouched usage fixture")
        for path, mode in installer.FILES.values():
            self.assertEqual(path.stat().st_mode & 0o777, mode)
        self.assertIn(("/usr/bin/systemctl", "enable", "--now", "game-room-playtime.service"), self.commands)
        with contextlib.redirect_stdout(io.StringIO()):
            installer.remove()
        self.assertEqual(installer.POLICY_PATH.read_bytes(), policy)
        self.assertEqual(ledger.read_bytes(), b"untouched usage fixture")
        self.assertTrue(installer.MANIFEST.exists())
        self.assertFalse(any(path.exists() for path, mode in installer.FILES.values()))
        self.assertIn(("/usr/bin/systemctl", "disable", "--now", "game-room-playtime.service"), self.commands)

    def test_modified_installation_file_is_not_deleted(self):
        self.install()
        path, mode = next(iter(installer.FILES.values()))
        path.write_text("locally modified fixture")
        with contextlib.redirect_stdout(io.StringIO()):
            installer.remove()
        self.assertEqual(path.read_text(), "locally modified fixture")

    def test_existing_installation_is_not_overwritten(self):
        self.install()
        before = installer.POLICY_PATH.read_bytes()
        with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
            installer.install()
        self.assertEqual(installer.POLICY_PATH.read_bytes(), before)


class NotificationRepairTests(InstallationFixture):
    def setUp(self):
        super().setUp()
        self.install()
        self.unit = installer.FILES[installer.DEPLOYMENT / installer.SERVICE][0]
        self.replacement = self.unit.read_bytes()
        self.previous = self.replacement.replace(installer.NOTIFICATION_SANDBOX, b"ProtectHome=true\n")
        self.unit.write_bytes(self.previous)
        manifest = json.loads(installer.MANIFEST.read_text())
        manifest["files"][str(self.unit)] = hashlib.sha256(self.previous).hexdigest()
        installer.MANIFEST.write_text(json.dumps(manifest))
        self.original_manifest = installer.MANIFEST.read_bytes()
        self.policy_bytes = installer.POLICY_PATH.read_bytes()
        self.ledger = installer.STATE_DIR / "usage.sqlite3"
        self.ledger.write_bytes(b"existing child usage and bonuses")
        for name, value in (("load_policy", self.policy),):
            change = patch.object(installer, name, return_value=value)
            change.start()
            self.addCleanup(change.stop)
        change = patch.object(installer, "Logind")
        self.logind = change.start()
        self.addCleanup(change.stop)
        self.logind.return_value.active_children.return_value = set()
        self.commands.clear()

    def repair(self):
        with contextlib.redirect_stdout(io.StringIO()):
            installer.repair_notifications()

    def test_repair_updates_only_unit_and_manifest_without_resetting_data(self):
        old_files = {p: p.read_bytes() for p, _ in installer.FILES.values() if p != self.unit}
        self.repair()
        self.assertEqual(self.unit.read_bytes(), self.replacement)
        self.assertEqual(installer.POLICY_PATH.read_bytes(), self.policy_bytes)
        self.assertEqual(self.ledger.read_bytes(), b"existing child usage and bonuses")
        self.assertTrue(all(p.read_bytes() == value for p, value in old_files.items()))
        manifest = json.loads(installer.MANIFEST.read_text())
        self.assertEqual(manifest["files"][str(self.unit)], hashlib.sha256(self.replacement).hexdigest())
        self.assertIn(("/usr/bin/systemctl", "restart", installer.SERVICE), self.commands)

    def test_failed_restart_restores_original_unit_and_manifest(self):
        attempts = []
        def run(*argv):
            attempts.append(argv)
            if argv[1] == "restart" and attempts.count(argv) == 1:
                raise subprocess.CalledProcessError(1, argv)
        with patch.object(installer, "run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                self.repair()
        self.assertEqual(self.unit.read_bytes(), self.previous)
        self.assertEqual(installer.MANIFEST.read_bytes(), self.original_manifest)
        self.assertEqual(self.ledger.read_bytes(), b"existing child usage and bonuses")
        self.assertEqual(attempts.count(("/usr/bin/systemctl", "restart", installer.SERVICE)), 2)

    def test_repair_refuses_a_locally_modified_installation(self):
        self.unit.write_bytes(self.previous + b"# local change\n")
        with self.assertRaisesRegex(ValueError, "differs from its manifest"):
            self.repair()
        self.assertEqual(self.unit.read_bytes(), self.previous + b"# local change\n")
        self.assertFalse(self.commands)

    def test_repair_refuses_unknown_manifested_configuration(self):
        self.unit.write_bytes(self.previous + b"# local change\n")
        manifest = json.loads(installer.MANIFEST.read_text())
        manifest["files"][str(self.unit)] = hashlib.sha256(self.unit.read_bytes()).hexdigest()
        installer.MANIFEST.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "Unknown service configuration"):
            self.repair()
        self.assertFalse(self.commands)

    def test_repair_refuses_an_active_child_session(self):
        self.logind.return_value.active_children.return_value = {"game-alex"}
        with self.assertRaisesRegex(ValueError, "Log out child"):
            self.repair()
        self.assertEqual(self.unit.read_bytes(), self.previous)
        self.assertFalse(self.commands)

    def test_repair_is_idempotent_and_does_not_restart_again(self):
        self.repair()
        self.commands.clear()
        before = installer.MANIFEST.read_bytes()
        self.repair()
        self.assertEqual(installer.MANIFEST.read_bytes(), before)
        self.assertNotIn(("/usr/bin/systemctl", "restart", installer.SERVICE), self.commands)


class UpgradeTests(InstallationFixture):
    def setUp(self):
        super().setUp()
        self.install()
        self.unit = installer.FILES[installer.DEPLOYMENT / installer.SERVICE][0]
        self.code = installer.FILES[installer.PACKAGE / "playtime_service.py"][0]
        self.old = {self.unit: b"[Service]\nRestartSec=2\n", self.code: b"# previous service code\n"}
        manifest = json.loads(installer.MANIFEST.read_text())
        for path, body in self.old.items():
            path.write_bytes(body)
            manifest["files"][str(path)] = hashlib.sha256(body).hexdigest()
        installer.MANIFEST.write_text(json.dumps(manifest))
        self.original_manifest = installer.MANIFEST.read_bytes()
        self.policy_bytes = installer.POLICY_PATH.read_bytes()
        self.ledger = installer.STATE_DIR / "usage.sqlite3"
        self.ledger.write_bytes(b"existing child usage and bonuses")
        change = patch.object(installer, "load_policy", return_value=self.policy)
        change.start()
        self.addCleanup(change.stop)
        change = patch.object(installer, "Logind")
        self.logind = change.start()
        self.addCleanup(change.stop)
        self.logind.return_value.active_children.return_value = set()
        self.commands.clear()

    def upgrade(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            installer.upgrade()
        return output.getvalue()

    def test_upgrade_replaces_changed_files_and_restarts_without_touching_data(self):
        self.assertIn("Upgraded playtime", self.upgrade())
        for source, (path, mode) in installer.FILES.items():
            self.assertEqual(path.read_bytes(), source.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o777, mode)
        manifest = json.loads(installer.MANIFEST.read_text())
        self.assertEqual(manifest["files"][str(self.unit)], hashlib.sha256(self.unit.read_bytes()).hexdigest())
        self.assertEqual(installer.POLICY_PATH.read_bytes(), self.policy_bytes)
        self.assertEqual(self.ledger.read_bytes(), b"existing child usage and bonuses")
        self.assertIn(("/usr/bin/systemctl", "restart", installer.SERVICE), self.commands)
        self.commands.clear()
        self.assertIn("already up to date", self.upgrade())
        self.assertFalse([argv for argv in self.commands if "systemctl" in argv[0]])  # Nothing restarted.

    def test_failed_restart_restores_previous_files_and_manifest(self):
        attempts = []
        def run(*argv):
            attempts.append(argv)
            if argv[1] == "restart" and attempts.count(argv) == 1:
                raise subprocess.CalledProcessError(1, argv)
        with patch.object(installer, "run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                self.upgrade()
        for path, body in self.old.items():
            self.assertEqual(path.read_bytes(), body)
        self.assertEqual(installer.MANIFEST.read_bytes(), self.original_manifest)
        self.assertEqual(attempts.count(("/usr/bin/systemctl", "restart", installer.SERVICE)), 2)

    def test_owner_and_adults_are_recorded_only_after_the_new_code_is_in_place(self):
        seen = []
        def record():
            seen.append(self.code.read_bytes())
            installer.POLICY_PATH.write_bytes(self.policy_bytes + b" ")
            return True
        with patch.object(installer, "record_household", side_effect=record):
            output = self.upgrade()
        self.assertEqual(seen, [(installer.PACKAGE / "playtime_service.py").read_bytes()])
        self.assertIn("Recorded the Game Room owner", output)

    def test_failed_restart_also_restores_the_policy(self):
        def record():
            installer.POLICY_PATH.write_bytes(b'{"owner": "sam"}')
            return True
        def run(*argv):
            if argv[1:] == ("restart", installer.SERVICE) and not getattr(run, "failed", False):
                run.failed = True
                raise subprocess.CalledProcessError(1, argv)
        mode = installer.POLICY_PATH.stat().st_mode & 0o777
        with patch.object(installer, "record_household", side_effect=record), \
             patch.object(installer, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(subprocess.CalledProcessError):
                installer.upgrade()
        self.assertEqual(installer.POLICY_PATH.read_bytes(), self.policy_bytes)
        self.assertEqual(installer.POLICY_PATH.stat().st_mode & 0o777, mode)
        self.assertNotIn("Recorded", output.getvalue())

    def test_upgrade_refuses_modified_files_and_active_children(self):
        self.code.write_bytes(b"# local edit\n")
        with self.assertRaisesRegex(ValueError, "differs from its manifest"):
            self.upgrade()
        self.assertEqual(self.code.read_bytes(), b"# local edit\n")
        self.code.write_bytes(self.old[self.code])
        self.logind.return_value.active_children.return_value = {"game-robin"}
        with self.assertRaisesRegex(ValueError, "Log out child"):
            self.upgrade()
        self.assertEqual(self.unit.read_bytes(), self.old[self.unit])
        self.assertFalse(self.commands)

    def test_shipped_unit_keeps_restarting_and_is_hardened(self):
        unit = (installer.DEPLOYMENT / installer.SERVICE).read_text()
        self.assertEqual(unit.encode().count(installer.NOTIFICATION_SANDBOX), 1)
        sections = unit.split("[Service]")
        self.assertIn("StartLimitIntervalSec=0", sections[0])
        for line in ("Restart=on-failure", "NoNewPrivileges=true", "RestrictAddressFamilies=AF_UNIX",
                     "ReadWritePaths=/var/lib/game-room-playtime", "ProtectControlGroups=yes", "LockPersonality=yes"):
            self.assertIn(line + "\n", sections[1])
        # Notifications need setpriv/notify-send and a readable /run/user; logout uses the system bus.
        for forbidden in ("CapabilityBoundingSet", "PrivateUsers", "PrivateNetwork", "ProtectProc", "InaccessiblePaths"):
            self.assertNotIn(forbidden, unit)


class HouseholdPolicyTests(unittest.TestCase):
    """The installer reads children and adults from the household's own file, never the code."""
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / ".config/game-room").mkdir(parents=True)
        account = type("Account", (), {"pw_name": "sam", "pw_dir": str(self.home), "pw_uid": 1000})
        change = patch.object(installer, "invoking_account", return_value=account)
        change.start()
        self.addCleanup(change.stop)

    def write(self, name, value):
        (self.home / ".config/game-room" / name).write_text(json.dumps(value))

    def test_draft_comes_from_the_household_and_the_owner_from_settings(self):
        draft = household.playtime_policy()
        del draft["owner"], draft["adults"]
        self.write("playtime.json", draft)
        self.write("settings.json", {"owner": "parent"})
        policy = installer.household_policy()
        self.assertEqual((policy["owner"], policy["adults"]), ("parent", []))
        self.assertEqual(installer.adults(policy), ["parent"])
        (self.home / ".config/game-room/settings.json").unlink()
        self.assertEqual(installer.household_policy()["owner"], "sam")  # Whoever ran sudo.

    def test_children_and_adults_must_be_separate_accounts(self):
        for change in ({"owner": "game-alex"}, {"adults": ["game-robin"]}, {"adults": "game-sam"},
                       {"children": {}}, {"children": {"Not A Name": {"display_name": "X", "daily_minutes": 1}}}):
            self.write("playtime.json", dict(household.playtime_policy(), **change))
            with self.subTest(change=change), self.assertRaises(ValueError):
                installer.household_policy()

    def test_older_installed_policy_gains_owner_and_adults_only(self):
        self.write("playtime.json", household.playtime_policy())
        installed = household.installed_playtime_policy()
        del installed["owner"], installed["adults"]
        written = []
        with patch.object(installer, "load_policy", return_value=json.loads(json.dumps(installed))), \
             patch.object(installer, "atomic_json", side_effect=lambda path, value: written.append(value)):
            self.assertTrue(installer.record_household())
        self.assertEqual(written[0], dict(installed, owner="sam", adults=["game-sam", "game-jordan"]))
        with patch.object(installer, "load_policy", return_value=written[0]), \
             patch.object(installer, "atomic_json", side_effect=AssertionError("rewrote")):
            self.assertFalse(installer.record_household())



class GateLineTests(unittest.TestCase):
    def test_gates_written_by_the_old_script_are_still_recognised_and_removed(self):
        plain = b"auth optional pam_x.so\n@include common-account\n"
        older = plain.replace(b"@include", installer.OLDER_GATE_BLOCKS[0] + b"@include")
        self.assertIn(b"tools/install-playtime.py", older)
        self.assertEqual(installer.ungated(older), plain)
        new = installer.gated(plain)
        self.assertIn(b"(game-room install-playtime --remove-login-gate)", new)
        self.assertEqual(installer.ungated(new), plain)
        with self.assertRaises(ValueError):
            installer.ungated(new.replace(b"account substack", b"account required"))
