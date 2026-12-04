"""Install the bounded PIN helper; never restart or replace the timer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from . import DEPLOYMENT, PACKAGE, cli
from .playtime import STATE_DIR
from .playtime_service import root_owned, atomic_json

MANIFEST = STATE_DIR / "parent-controls-install.json"
TIMER_SERVICE = Path("/opt/game-room-playtime/playtime_service.py")
FILES = {
    PACKAGE / "parent_controls.py": (Path("/opt/game-room-parent-controls/parent_controls.py"), 0o644),
    DEPLOYMENT / "game-room-parent": (Path("/usr/local/bin/game-room-parent"), 0o755),
    DEPLOYMENT / "org.gameroom.parent.policy": (Path("/usr/share/polkit-1/actions/org.gameroom.parent.policy"), 0o644),
}


def install():
    if os.geteuid() != 0:
        raise ValueError("System authentication is required to install parent controls.")
    root_owned(STATE_DIR, directory=True)
    for path in (Path("/opt/game-room-playtime"),):
        root_owned(path, directory=True)
        for name in ("playtime.py", "playtime_service.py"):
            root_owned(path / name)
    for path in (MANIFEST, *(p for p, _ in FILES.values())):
        if path.exists() or path.is_symlink():
            raise ValueError(f"Existing parent-control file preserved; inspect before reinstalling: {path}")
    created = []
    try:
        # Install the policy last, after the complete helper is available.
        for source, (destination, mode) in FILES.items():
            if not destination.parent.exists():
                root_owned(destination.parent.parent, directory=True)
                destination.parent.mkdir(mode=0o755)
                created.append(destination.parent)
            root_owned(destination.parent, directory=True)
            with destination.open("xb") as output:
                created.append(destination)
                output.write(source.read_bytes())
            destination.chmod(mode)
        atomic_json(MANIFEST, {"files": {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                         for p, _ in FILES.values()}}, mode=0o600)
    except Exception:
        for path in reversed(created):
            path.rmdir() if path.is_dir() else path.unlink()
        raise
    print("Installed parent PIN helper. Timer policy, usage, accounts and sessions unchanged. Set your PIN in Game room.")


def upgrade():
    """Update the installed, recorded helper while preserving the PIN and policy."""
    import tempfile
    if os.geteuid() != 0:
        raise ValueError("System authentication is required to update parent controls.")
    root_owned(MANIFEST)
    manifest = json.loads(MANIFEST.read_text())
    source = PACKAGE / "parent_controls.py"
    dest, mode = FILES[source]
    root_owned(dest.parent, directory=True)
    root_owned(dest)
    old = hashlib.sha256(dest.read_bytes()).hexdigest()
    body = source.read_bytes()
    new = hashlib.sha256(body).hexdigest()
    if old not in (manifest["files"][str(dest)], new):
        raise ValueError("Installed helper was modified. Review it before updating.")
    if old != new:
        stage = tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".parent-upgrade-", delete=False)
        try:
            with stage:
                stage.write(body)
                stage.flush()
                os.fsync(stage.fileno())
                os.fchmod(stage.fileno(), mode)
            os.replace(stage.name, dest)
        finally:
            # A failed write or replace must not leave a staged copy behind.
            if os.path.exists(stage.name):
                os.unlink(stage.name)
    manifest["files"][str(dest)] = new
    atomic_json(MANIFEST, manifest, mode=0o600)
    print("Parent PIN helper is up to date." if old == new else
          "Updated parent PIN helper. PIN record, timer policy and usage unchanged.")
    try:
        current_timer = b"ADMIN_OPERATIONS" in TIMER_SERVICE.read_bytes()
    except OSError:
        current_timer = False
    if not current_timer:
        # The helper refuses weekday/weekend/bedtime requests until then.
        print("Note: the installed playtime timer predates weekday/weekend and bedtime settings; "
              "run " + cli.sudo_hint("install-playtime", "--upgrade") + ". Limits and extra time keep working meanwhile.")


def remove():
    if os.geteuid() != 0:
        raise ValueError("System authentication is required to remove parent controls.")
    root_owned(MANIFEST)
    manifest = json.loads(MANIFEST.read_text())
    if set(manifest["files"]) != {str(p) for p, _ in FILES.values()}:
        raise ValueError("Unexpected parent-control installation manifest.")
    for path, _ in FILES.values():
        root_owned(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["files"][str(path)]:
            raise ValueError("Installed files differ; inspect before removal.")
    for path, _ in reversed(tuple(FILES.values())):
        path.unlink()
    MANIFEST.unlink()
    print("Removed parent-controls helper and policy. PIN record and timer data preserved.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="game-room install-parent-controls", description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--upgrade", action="store_true")
    mode.add_argument("--remove", action="store_true")
    args = parser.parse_args(argv)
    try:
        install() if args.apply else upgrade() if args.upgrade else remove()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(str(error))
    return 0


if __name__ == "__main__":
    sys.exit(main())
