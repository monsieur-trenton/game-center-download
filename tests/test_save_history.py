from dataclasses import replace
import json
import os
import shutil
import subprocess
from pathlib import Path
import tempfile
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import household

from game_room import recovery, save_history as store


class HistoryTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source = root / "state"
        self.source.write_bytes(b"one")
        self.base = root / "versions"
        self.base.mkdir()
        self.p = store.Profile(store.NES, self.source, "core-hash", (), root / "session.lock", os.getuid())
        pause = patch.object(store.time, "sleep")
        self.sleep = pause.start()
        self.addCleanup(pause.stop)

    def snap(self, kind="auto"):
        with store.locked(self.p):
            return store.snapshot(self.base, self.p, kind)

    def test_identical_retention_and_recoverable_checkpoint(self):
        manual = self.snap("manual")
        self.assertEqual(self.snap(), manual)
        for i in range(12):
            self.source.write_text(str(i))
            self.snap()
        self.assertEqual(len(store.versions(self.base)), 11)
        undo = store.restore(self.base, manual, self.p)
        self.assertEqual(self.source.read_bytes(), b"one")
        self.assertEqual((self.base / undo / "data/save").read_bytes(), b"11")
        self.assertEqual(store.verify(self.base, undo, self.p)["type"], "pre-restore")

    def test_corrupt_manifest_payload_and_incompatible_build(self):
        v = self.snap()
        with self.assertRaisesRegex(ValueError, "build"):
            store.restore(self.base, v, replace(self.p, build="new core"))
        with self.assertRaises(ValueError):
            store.verify(self.base, "../elsewhere", self.p)
        (self.base / v / "data/save").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "checksum"):
            store.restore(self.base, v, self.p)
        (self.base / v / "manifest.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "checksum"):
            store.restore(self.base, v, self.p)
        self.assertEqual(self.source.read_bytes(), b"one")

    def test_owner_links_changing_running_and_missing_sources_refused(self):
        with self.assertRaises(ValueError):
            store.snapshot(self.base, replace(self.p, owner=self.p.owner + 1))
        with patch.object(store, "closed", side_effect=ValueError("running")), self.assertRaises(ValueError):
            self.snap()
        self.sleep.side_effect = lambda _: self.source.write_bytes(b"two")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.snap()
        self.assertEqual(list(self.base.iterdir()), [])
        self.source.rename(self.source.with_suffix(".old"))
        with self.assertRaises(FileNotFoundError):
            self.snap()
        self.source.symlink_to(self.source.with_suffix(".old"))
        with self.assertRaises(ValueError):
            self.snap()
        self.source.unlink()
        os.link(self.source.with_suffix(".old"), self.source)
        with self.assertRaises(ValueError):
            self.snap()

    def test_restore_publish_failure_preserves_original_and_checkpoint(self):
        version = self.snap()
        self.source.write_bytes(b"original progress")
        with patch.object(os, "replace", side_effect=OSError("fixture")), self.assertRaises(OSError):
            store.restore(self.base, version, self.p)
        self.assertEqual(self.source.read_bytes(), b"original progress")
        undo = store.versions(self.base)[0]
        self.assertEqual(store.verify(self.base, undo, self.p)["type"], "pre-restore")

    def test_payload_symlink_and_absent_mount(self):
        version = self.snap()
        file = self.base / version / "data/save"
        file.unlink()
        file.symlink_to(self.source)
        with self.assertRaises(ValueError):
            store.verify(self.base, version, self.p)
        mount = self.base / "unmounted"
        with self.assertRaises(ValueError), store.history(self.p, mount):
            self.fail()
        self.assertFalse(mount.exists())

    def test_world_rejects_unreviewed_files_and_directory_escape(self):
        world = self.base.parent / "world"
        world.mkdir()
        (world / "level.dat").touch()
        (world / "accounts.json").touch()
        p = replace(self.p, game=store.WORLD, source=world)
        with self.assertRaises(ValueError):
            store.snapshot(self.base, p)
        (world / "accounts.json").unlink()
        (world / "data").symlink_to(self.base.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            store.snapshot(self.base, p)
        self.assertFalse(store.world_file("../../level.dat"))
        self.assertFalse(store.world_file("config/account-token.json"))

    def test_missing_slot_with_corrupt_neighbor(self):
        good = self.snap("manual")
        self.source.write_bytes(b"two")
        bad = self.snap()
        (self.base / bad / "data/save").write_bytes(b"damaged")
        self.source.unlink()
        rows = dict(store.entries(self.base, self.p))
        self.assertIsNone(rows[bad])
        self.assertEqual(rows[good]["type"], "manual")
        self.assertEqual(store.read_history(self.base, self.p, "latest"), rows[good])
        with store.locked(self.p, allow_missing=True):
            self.assertIsNone(store.restore(self.base, good, self.p))
        self.assertEqual(self.source.read_bytes(), b"one")

    def test_missing_gci_recovers_original_filename_only(self):
        self.source = self.source.with_name("01-GZ2E01-ZELDA.gci")
        data = store.GCI_ID + bytes(50) + bytes([0, 1]) + bytes(6 + 8192)
        self.source.write_bytes(data)
        self.p = replace(self.p, game=store.GCI, source=self.source)
        version = self.snap()
        self.source.unlink()
        missing = replace(self.p, source=self.source.with_name("GZ2E01.gci"), missing_gci=True)
        self.assertIsNone(store.restore(self.base, version, missing))
        self.assertEqual(self.source.read_bytes(), data)
        self.assertFalse(missing.source.exists())

    def test_missing_world_and_dangling_destination(self):
        self.source.unlink()
        self.source.mkdir()
        (self.source / "level.dat").write_bytes(b"disposable world")
        self.p = replace(self.p, game=store.WORLD)
        version = self.snap()
        (self.source / "level.dat").unlink()
        self.source.rmdir()
        self.source.symlink_to(self.source.with_name("elsewhere"))
        with self.assertRaises(ValueError):
            store.restore(self.base, version, self.p)
        self.source.unlink()
        self.assertIsNone(store.restore(self.base, version, self.p))
        self.assertEqual((self.source / "level.dat").read_bytes(), b"disposable world")

    def test_host_worker_recreates_missing_world_from_hdd(self):
        from game_room import world_recovery as world
        root = self.base.parent
        live = root / world.RELATIVE
        live.mkdir(parents=True)
        (live / "level.dat").write_bytes(b"disposable verification level")
        jar = root / ".var/app/com.mojang.Minecraft/.minecraft/versions/26.3/26.3.jar"
        jar.parent.mkdir(parents=True)
        jar.write_bytes(b"fixture build")
        account = SimpleNamespace(pw_name="sam", pw_uid=os.getuid(), pw_dir=str(root))

        def request(config, op, **fields):
            prelude = ("import uuid\nfrom types import SimpleNamespace\n"
                       "os.uname = lambda: SimpleNamespace(nodename='game-pc')\n"
                       f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_name='sam',pw_uid=uid,pw_dir={str(root)!r})\n"
                       "closed = lambda names: None\n")
            program = (Path(store.__file__).read_text() + "\n" + prelude +
                       f"RELATIVE = {world.RELATIVE!r}\nHOST = 'game-pc'\nACCOUNT = 'sam'\nargs = {dict(op=op, **fields)!r}\n" + world.WORKER)
            return json.loads(subprocess.check_output(["/usr/bin/python3", "-I", "-c", program], text=True))

        def transfer(config, files, local, remote, upload=False, game=store.WORLD):
            for name in files:
                a, b = local / name, Path(remote) / name
                src, dest = (a, b) if upload else (b, a)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)

        with household.configured(owner="sam"), patch.object(store.pwd, "getpwuid", return_value=account), \
             patch.object(store, "history", return_value=nullcontext(self.base)), \
             patch.object(world.stream_client, "load_json", return_value={"ssh_config": "test"}), \
             patch.object(world, "request", side_effect=request), patch.object(world, "transfer", side_effect=transfer):
            world.operate("manual")
            version = world.operate("list")[0][0]
            shutil.rmtree(live)
            self.assertIn("Missing world restored", world.operate("restore", version))
            self.assertEqual((live / "level.dat").read_bytes(), b"disposable verification level")

    def test_invalid_gci_and_wrong_game_id(self):
        p = replace(self.p, game=store.GCI)
        for data in (b"memory card", b"WRONG1" + bytes(58), b"GZ2E01" + bytes(50) + b"\0\2" + bytes(6)):
            self.source.write_bytes(data)
            with self.assertRaises(ValueError):
                store.snapshot(self.base, p)

    def test_denied_parent_does_not_stage_or_request_remote_restore(self):
        with patch.object(recovery, "approve", side_effect=ValueError("denied")), \
             patch.object(store, "profile") as profile, self.assertRaises(ValueError):
            recovery.perform(store.NES, "restore", "version", "000000")
        profile.assert_not_called()

    def test_admin_approval_is_required_even_for_a_verified_version(self):
        from types import SimpleNamespace
        with patch.object(recovery.subprocess, "run", return_value=SimpleNamespace(returncode=126)) as authenticate, \
             patch.object(store, "profile") as profile, self.assertRaisesRegex(ValueError, "authentication"):
            recovery.perform(store.NES, "restore", "version", system_auth=True)
        self.assertEqual(authenticate.call_args.args[0][-1], "/usr/bin/true")
        profile.assert_not_called()
