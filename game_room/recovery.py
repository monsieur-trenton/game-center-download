"""User-level operations for individually accepted save profiles."""
import json
import os
from pathlib import Path
import subprocess

from . import save_history as store, settings
from .parent_controls import HELPER

ENABLED = {store.NES: "Super Mario Bros. 3 · NES state slot 0",
           store.GCI: "Twilight Princess USA · individual GameCube save",
           store.WORLD: "Streaming PC · Minecraft verification world",
           store.SANDS: "The Sands of Time · streaming PC profiles"}


def pin_restore_installed(game=None):
    # The previous root-owned helper supports playtime only.
    path = Path("/opt/game-room-parent-controls/parent_controls.py")
    try:
        code = path.read_text()
        return path.stat().st_uid == 0 and '"approve-restore"' in code and (game != store.SANDS or store.SANDS in code)
    except OSError:
        return False


def approve_admin():
    # Mint's standard pkexec policy requires auth_admin on each invocation.
    # All file operations stay in the authenticated player's process.
    job = subprocess.run(["/usr/bin/pkexec", "--disable-internal-agent", "/usr/bin/true"],
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    if job.returncode:
        raise ValueError("Administrator authentication was canceled or denied.")


def approve(game, version, pin):
    approval = dict(owner=os.getuid(), game=game, version=version)
    job = subprocess.run(["/usr/bin/pkexec", "--disable-internal-agent", HELPER, "request"],
                         input=json.dumps(dict(approval, operation="approve-restore", pin=pin)),
                         capture_output=True, text=True, timeout=30)
    if job.returncode or json.loads(job.stdout) != approval:
        raise ValueError(job.stderr.strip() or "Parent authorization failed.")


def perform(game, action, version=None, pin=None, system_auth=False):
    if game not in ENABLED:
        raise ValueError("Restore testing is pending for this save profile.")
    if action == "restore":
        if not settings.is_owner():
            raise ValueError("This account is awaiting save-isolation verification.")
        if system_auth:
            approve_admin()
        else:
            approve(game, version, pin)
    if game in (store.WORLD, store.SANDS):
        from .world_recovery import operate
        return operate(action, version, game)
    p = store.profile(game)
    with store.history(p) as base:
        if action in ("list", "latest"):
            return store.read_history(base, p, action)
        if action == "restore" and p.missing_gci and not p.source.parent.exists():
            parent = p.source.parent.parent
            if parent.stat().st_uid != p.owner or not store.unlinked_path(parent):
                raise ValueError("Unexpected memory card directory.")
            p.source.parent.mkdir(mode=0o700, exist_ok=True)
        with store.locked(p, allow_missing=action == "restore"):
            if action == "restore":
                previous = store.restore(base, version, p)
                return ("Save restored. Previous progress was checkpointed." if previous else
                        "Missing save restored from the verified backup.")
            if action in ("manual", "auto"):
                store.snapshot(base, p, action)
                return "Verified save on the backup HDD."
            raise ValueError("Unknown save operation.")
