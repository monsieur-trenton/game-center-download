"""Real user-service namespace checks; no root access or child session needed."""
import configparser
import errno
import json
import os
from pathlib import Path
import subprocess
import unittest

UNIT = Path(__file__).resolve().parent.parent / "game_room/deployment/game-room-playtime.service"
PROBE = r'''
import dbus,errno,json,os,uuid
from pathlib import Path
bus=dbus.SessionBus()
bus.get_object('org.freedesktop.DBus','/org/freedesktop/DBus').GetId(dbus_interface='org.freedesktop.DBus')
runtime=Path(os.environ['XDG_RUNTIME_DIR'])
target=runtime/('game-room-readonly-probe-'+uuid.uuid4().hex)
try:
    target.write_text('temporary test')
    readonly=False
except OSError as error:
    readonly=error.errno==errno.EROFS
finally:
    if target.exists(): target.unlink()
print(json.dumps(dict(bus_connected=True,homes_hidden=not list(Path('/home').iterdir()) and not list(Path('/root').iterdir()),runtime_readonly=readonly)))
'''


class NotificationSandboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime = f"/run/user/{os.getuid()}"
        if not Path(runtime, "bus").exists():
            raise unittest.SkipTest("No local user bus for the real namespace check")
        check = subprocess.run(["/usr/bin/systemctl", "--user", "show-environment"],
                               capture_output=True, timeout=5)
        if check.returncode:
            raise unittest.SkipTest("No user systemd manager for the real namespace check")

    def probe(self, properties):
        runtime = f"/run/user/{os.getuid()}"
        argv = ["/usr/bin/systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet",
                f"--setenv=XDG_RUNTIME_DIR={runtime}",
                f"--setenv=DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus"]
        argv += [f"--property={p}" for p in properties]
        return subprocess.run([*argv, "/usr/bin/python3", "-I", "-c", PROBE],
                              capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)

    def test_old_sandbox_reproduces_bus_permission_failure(self):
        result = self.probe(("ProtectSystem=strict", "ProtectHome=true", "PrivateTmp=true", "NoNewPrivileges=true"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Failed to connect to socket", result.stderr)
        self.assertIn("Permission denied", result.stderr)

    def test_shipped_sandbox_connects_to_bus_hides_homes_and_prevents_runtime_writes(self):
        unit = configparser.ConfigParser(interpolation=None)
        unit.read(UNIT)
        keys = ("ProtectSystem", "ProtectHome", "BindReadOnlyPaths", "PrivateTmp", "NoNewPrivileges",
                "RestrictAddressFamilies", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
                "ProtectControlGroups", "ProtectHostname", "LockPersonality", "RestrictRealtime",
                "RestrictSUIDSGID", "RestrictNamespaces", "SystemCallArchitectures")
        result = self.probe(tuple(f"{key}={unit['Service'][key]}" for key in keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"bus_connected": True, "homes_hidden": True, "runtime_readonly": True})
