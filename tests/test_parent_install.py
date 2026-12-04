import contextlib
import importlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

installer = importlib.import_module("game_room.install_parent_controls")


class ParentInstallationTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.state = root / "state"
        self.state.mkdir()
        self.manifest = self.state / "install.json"
        self.files = {source: (root / str(path).lstrip("/"), mode)
                      for source, (path, mode) in installer.FILES.items()}
        for destination, _ in self.files.values():
            destination.parent.mkdir(parents=True, exist_ok=True)
        for attr, value in (("FILES", self.files), ("STATE_DIR", self.state), ("MANIFEST", self.manifest)):
            p = patch.object(installer, attr, value)
            p.start(); self.addCleanup(p.stop)
        for target in ("root_owned",):
            p = patch.object(installer, target)
            p.start(); self.addCleanup(p.stop)
        p = patch("game_room.playtime_service.root_owned")
        p.start(); self.addCleanup(p.stop)
        p = patch.object(installer.os, "geteuid", return_value=0)
        p.start(); self.addCleanup(p.stop)

    def test_install_remove_preserves_existing_policy_usage_and_pin(self):
        preserved = {name: b"untouched fixture" for name in ("playtime.json", "usage.sqlite3", "parent-pin.json")}
        for name, value in preserved.items():
            (self.state / name).write_bytes(value)
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install()
        self.assertEqual(set(json.loads(self.manifest.read_text())["files"]), {str(p) for p, _ in self.files.values()})
        for path, mode in self.files.values():
            self.assertEqual(path.stat().st_mode & 0o777, mode)
        with contextlib.redirect_stdout(io.StringIO()):
            installer.remove()
        for name, value in preserved.items():
            self.assertEqual((self.state / name).read_bytes(), value)
        self.assertFalse(any(path.exists() for path, _ in self.files.values()))

    def test_upgrade_checks_recorded_helper_and_preserves_pin_store(self):
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install()
        protected = self.state / "parent-pin.json"
        protected.write_bytes(b"existing protected data")
        source = installer.PACKAGE / "parent_controls.py"
        dest, _ = self.files[source]
        dest.write_bytes(b"previous installed helper")
        import hashlib
        manifest = json.loads(self.manifest.read_text())
        manifest["files"][str(dest)] = hashlib.sha256(dest.read_bytes()).hexdigest()
        self.manifest.write_text(json.dumps(manifest))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            installer.upgrade()
        self.assertIn("Updated parent PIN helper", output.getvalue())
        self.assertEqual(dest.read_bytes(), source.read_bytes())
        self.assertEqual(protected.read_bytes(), b"existing protected data")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            installer.upgrade()
        self.assertIn("up to date", output.getvalue())
        dest.write_text("unexpected edit")
        with self.assertRaises(ValueError):
            installer.upgrade()

    def test_failed_upgrade_removes_staged_copy_and_keeps_helper(self):
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install()
        source = installer.PACKAGE / "parent_controls.py"
        dest, _ = self.files[source]
        dest.write_bytes(b"previous installed helper")
        import hashlib
        manifest = json.loads(self.manifest.read_text())
        manifest["files"][str(dest)] = hashlib.sha256(dest.read_bytes()).hexdigest()
        self.manifest.write_text(json.dumps(manifest))
        with patch.object(installer.os, "replace", side_effect=OSError("fixture failure")):
            with self.assertRaises(OSError):
                installer.upgrade()
        self.assertEqual(dest.read_bytes(), b"previous installed helper")
        self.assertEqual(sorted(p.name for p in dest.parent.iterdir()), [dest.name])
        self.assertEqual(json.loads(self.manifest.read_text()), manifest)

    def test_existing_file_is_not_overwritten(self):
        path = next(iter(self.files.values()))[0]
        path.write_text("preserve")
        with self.assertRaisesRegex(ValueError, "preserved"):
            installer.install()
        self.assertEqual(path.read_text(), "preserve")

    def test_failed_install_removes_partial_deployment(self):
        with patch.object(installer, "atomic_json", side_effect=OSError("fixture failure")):
            with self.assertRaises(OSError):
                installer.install()
        self.assertFalse(any(path.exists() for path, _ in self.files.values()))

    def test_removal_refuses_modified_helper_before_removing_policy(self):
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install()
        path = next(iter(self.files.values()))[0]
        path.write_text("local modification")
        with self.assertRaisesRegex(ValueError, "differ"):
            installer.remove()
        self.assertTrue(all(path.exists() for path, _ in self.files.values()))


if __name__ == "__main__":
    unittest.main()
