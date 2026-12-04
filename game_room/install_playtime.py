"""Install or remove only the dedicated playtime component; preserve its ledger."""
import argparse
import difflib
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import sysconfig
import tempfile

from . import DEPLOYMENT, PACKAGE, cli
from .playtime import CHILDREN_GROUP, POLICY_PATH, STATE_DIR, children, read_status, validate_policy
from .playtime_service import Logind, atomic_json, load_policy, root_owned

MANIFEST = STATE_DIR / "install.json"
FILES = {
    PACKAGE / "playtime.py": (Path("/opt/game-room-playtime/playtime.py"), 0o644),
    PACKAGE / "playtime_service.py": (Path("/opt/game-room-playtime/playtime_service.py"), 0o644),
    DEPLOYMENT / "game-room-time": (Path("/usr/local/bin/game-room-time"), 0o755),
    DEPLOYMENT / "game-room-playtime.service": (Path("/etc/systemd/system/game-room-playtime.service"), 0o644),
    DEPLOYMENT / "org.gameroom.playtime.policy": (Path("/usr/share/polkit-1/actions/org.gameroom.playtime.policy"), 0o644),
    DEPLOYMENT / "60-game-room-playtime.rules": (Path("/etc/polkit-1/rules.d/60-game-room-playtime.rules"), 0o644),
}
SERVICE = "game-room-playtime.service"
NOTIFICATION_SANDBOX = (b"# Hide saves and account homes while permitting child-UID notification IPC.\n"
                        b"ProtectHome=tmpfs\nBindReadOnlyPaths=/run/user\n")

# Child login gate: a dedicated PAM file plus one substack line in LightDM's
# own service files. common-account is deliberately left alone: sudo, su,
# pkexec, sshd, cron, xrdp and the "other" fallback all include it, so a
# mistake there could break the owner's administrator recovery paths. LightDM is
# where children sign in; console, SSH and RDP stay ungated recovery routes
# (the timer still signs a child out of those within five seconds).
GATE_MANIFEST = STATE_DIR / "login-gate.json"
GATE_FILES = {
    DEPLOYMENT / "game-room-login-gate": (Path("/usr/local/sbin/game-room-login-gate"), 0o755),
    DEPLOYMENT / "game-room-child-gate.pam": (Path("/etc/pam.d/game-room-child-gate"), 0o644),
}
GATE_SERVICES = (Path("/etc/pam.d/lightdm"), Path("/etc/pam.d/lightdm-autologin"))
GATE_REQUIRED_SERVICE = Path("/etc/pam.d/lightdm")
GATE_MARKER = b"game-room-child-gate"
# Inserted immediately before "@include common-account": common-account ends
# the stack early ("done") for an expired password, which would skip a gate
# placed after it. A failure here still lets the rest of the stack run.
GATE_BLOCK = (b"# game-room-child-gate: refuse child logins with no playtime left or at bedtime"
              b" (game-room install-playtime --remove-login-gate)\n"
              b"account substack game-room-child-gate\n")
# Gates installed before the package named the old script; they are still recognised and removed.
OLDER_GATE_BLOCKS = (GATE_BLOCK.replace(b"game-room install-playtime", b"tools/install-playtime.py"),)
GATE_ANCHOR = b"@include common-account"
PAM_MODULES = ("pam_exec.so", "pam_succeed_if.so")
GROUPADD, GPASSWD = "/usr/sbin/groupadd", "/usr/bin/gpasswd"
# The timer drops privileges with setpriv, warns with notify-send and parents approve with pkexec.
REQUIRED_EXECUTABLES = ("/usr/bin/setpriv", "/usr/bin/notify-send", "/usr/bin/pkexec")
# The live end-to-end test needs real child accounts, so it ships only with development copies.
LIVE_TEST = PACKAGE.parent / "tools/household/test-playtime-live.py"


def invoking_account():
    """The adult who ran sudo or pkexec: their Game Room files describe the household."""
    try:
        if os.environ.get("PKEXEC_UID"):
            return pwd.getpwuid(int(os.environ["PKEXEC_UID"]))
        if os.environ.get("SUDO_USER") not in (None, "", "root"):
            return pwd.getpwnam(os.environ["SUDO_USER"])
        if os.geteuid() != 0:
            return pwd.getpwuid(os.geteuid())
    except (KeyError, ValueError):
        pass
    return None


def household_policy():
    """The household's playtime file (children, allowances, timezone, adults),
    with the owner filled in from their Game Room settings.

    Read from ~/.config/game-room/playtime.json of whoever ran sudo.
    """
    account = invoking_account()
    config = Path(account.pw_dir) / ".config/game-room" if account else None
    if config and (config / "playtime.json").is_file():
        policy = json.loads((config / "playtime.json").read_text())
    else:
        raise ValueError("Describe your children in ~/.config/game-room/playtime.json first (see docs/PLAYTIME.md).")
    if not isinstance(policy, dict):
        raise ValueError("The playtime file must hold a JSON object.")
    if "owner" not in policy and account:
        try:
            owner = json.loads((config / "settings.json").read_text()).get("owner")
        except (OSError, ValueError, AttributeError):
            owner = None
        policy["owner"] = owner if isinstance(owner, str) else account.pw_name
    policy.setdefault("adults", [])
    return validate_policy(policy)


def adults(policy):
    return [name for name in [policy.get("owner"), *policy.get("adults", [])] if name]


def policy_for_accounts():
    policy = household_policy()
    problems = []
    adult_uids = {0}
    for name in adults(policy):
        try:
            adult_uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            problems.append(f"The adult account {name} does not exist.")
    privileged = {"sudo", "wheel", "admin", "adm", "docker", "lxd", "gameroom-adults"}
    groups = grp.getgrall()
    for name in children(policy):
        try:
            account = pwd.getpwnam(name)
        except KeyError:
            problems.append(f"Create the {name} account first.")
            continue
        memberships = {g.gr_name for g in groups if name in g.gr_mem or account.pw_gid == g.gr_gid}
        if account.pw_uid in adult_uids or account.pw_uid < 1000 or account.pw_dir != f"/home/{name}":
            problems.append(f"Unexpected account identity for {name}; inspect before installation.")
        elif memberships & privileged:
            problems.append(f"{name} has adult/system administration access; inspect before enabling its timer.")
        else:
            policy["children"][name]["uid"] = account.pw_uid
    if not problems:
        validate_policy(policy, bound=True)
    return policy, problems


def run(*argv):
    subprocess.run(argv, check=True, stdin=subprocess.DEVNULL)


def children_group(policy):
    """Exactly the policy's children in the group the login gate checks."""
    wanted = children(policy)
    try:
        if sorted(grp.getgrnam(CHILDREN_GROUP).gr_mem) == sorted(wanted):
            return
    except KeyError:
        run(GROUPADD, "--system", "-f", CHILDREN_GROUP)
    run(GPASSWD, "-M", ",".join(wanted), CHILDREN_GROUP)


def record_household():
    """Policies installed before owner/adults existed: add them, change nothing else."""
    installed = load_policy()
    if "owner" in installed:
        return False
    draft = household_policy()
    installed.update(owner=draft["owner"], adults=draft["adults"])
    atomic_json(POLICY_PATH, validate_policy(installed, bound=True))
    return True


def ensure_directory(path):
    path = Path(path)
    if not path.exists():
        ensure_directory(path.parent)
        path.mkdir(mode=0o755)
        path.chmod(0o755)
    root_owned(path, directory=True)


def install():
    policy, problems = policy_for_accounts()
    if problems:
        raise ValueError(" ".join(problems))
    for destination, mode in FILES.values():
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Refusing to overwrite an existing installation/file: {destination}")
    if POLICY_PATH.exists() or POLICY_PATH.is_symlink() or MANIFEST.exists():
        raise ValueError("Existing playtime policy/installation found; preserve it and inspect before replacing it.")
    for executable in REQUIRED_EXECUTABLES:
        if not Path(executable).is_file():
            raise ValueError(f"Required installed component is missing: {executable}")
    import dbus  # Check the actual system dependency before writing files.
    os.umask(0o077)
    ensure_directory(STATE_DIR)
    ensure_directory(POLICY_PATH.parent)
    manifest = {}
    for source, (destination, mode) in FILES.items():
        ensure_directory(destination.parent)
        # 'xb' guarantees a concurrent file creation cannot be overwritten.
        with destination.open("xb") as target:
            target.write(source.read_bytes())
        destination.chmod(mode)
        manifest[str(destination)] = hashlib.sha256(destination.read_bytes()).hexdigest()
    atomic_json(POLICY_PATH, policy)
    atomic_json(MANIFEST, {"version": 1, "files": manifest}, mode=0o600)
    children_group(policy)
    run("/usr/bin/systemctl", "daemon-reload")
    run("/usr/bin/systemctl", "enable", "--now", "game-room-playtime.service")
    names = ", ".join(f"{c['display_name']} ({c['daily_minutes']} min)" for c in policy["children"].values())
    print(f"Installed daily playtime: {names}; the day resets at midnight, {policy['timezone']}.")
    print("Check service status and warning delivery in a child test session before relying on enforcement.")


def remove():
    if GATE_MANIFEST.exists():
        print("Note: the child login gate is still installed; children cannot sign in while the timer is "
              "removed. Use --remove-login-gate to remove it. Adults are unaffected.", flush=True)
    root_owned(MANIFEST)
    manifest = json.loads(MANIFEST.read_text())
    allowed = {str(destination) for destination, _ in FILES.values()}
    if set(manifest["files"]) != allowed:
        raise ValueError("Installation manifest does not match this component; inspect before removing anything.")
    run("/usr/bin/systemctl", "disable", "--now", "game-room-playtime.service")
    for name, checksum in manifest["files"].items():
        path = Path(name)
        if path.exists():
            root_owned(path)
            if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
                print(f"Preserving modified file: {path}")
                continue
            path.unlink()
    run("/usr/bin/systemctl", "daemon-reload")
    print("Stopped playtime enforcement. Policy, usage ledger and installation record were preserved.")


def atomic_bytes(path, content, mode):
    root_owned(path.parent, directory=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def repair_notifications():
    """Replace only the known notification-blocking unit; never reset accounts/data."""
    root_owned(MANIFEST)
    manifest_bytes = MANIFEST.read_bytes()
    manifest = json.loads(manifest_bytes)
    if set(manifest["files"]) != {str(path) for path, _ in FILES.values()}:
        raise ValueError("Installation manifest does not match this component; inspect before repair.")
    unit_source = DEPLOYMENT / SERVICE
    unit_path, mode = FILES[unit_source]
    replacement = unit_source.read_bytes()
    if replacement.count(NOTIFICATION_SANDBOX) != 1:
        raise ValueError("Unexpected replacement unit; this repair only changes notification bus visibility.")
    previous = replacement.replace(NOTIFICATION_SANDBOX, b"ProtectHome=true\n")
    for name, checksum in manifest["files"].items():
        path = Path(name)
        root_owned(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
            raise ValueError(f"Installed file differs from its manifest; preserving it: {path}")
    original = unit_path.read_bytes()
    if original not in (previous, replacement):
        raise ValueError("Unknown service configuration; refusing to overwrite it.")
    root_owned(unit_path.parent, directory=True)
    if Logind().active_children(load_policy()):
        raise ValueError("Log out child accounts before repairing/restarting the timer.")
    run("/usr/bin/systemctl", "is-active", "--quiet", SERVICE)
    run("/usr/bin/systemd-analyze", "verify", str(unit_source))
    if original == replacement:
        print("Notification sandbox repair is already installed; policy and usage unchanged.", flush=True)
        return
    try:
        atomic_bytes(unit_path, replacement, mode)
        manifest["files"][str(unit_path)] = hashlib.sha256(replacement).hexdigest()
        atomic_json(MANIFEST, manifest, mode=0o600)
        run("/usr/bin/systemctl", "daemon-reload")
        run("/usr/bin/systemctl", "restart", SERVICE)
        run("/usr/bin/systemctl", "is-active", "--quiet", SERVICE)
    except BaseException:
        # Restore both packaging metadata and the known working production unit.
        atomic_bytes(unit_path, original, mode)
        atomic_bytes(MANIFEST, manifest_bytes, 0o600)
        run("/usr/bin/systemctl", "daemon-reload")
        run("/usr/bin/systemctl", "restart", SERVICE)
        raise
    print("Repaired notification bus visibility and restarted the timer. Homes remain hidden; policy and usage unchanged.", flush=True)


def upgrade():
    """Replace recorded, unmodified files with this checkout's versions and restart.

    Policy, usage ledger, accounts and sessions are untouched. Any failure
    restores the previous files and manifest and restarts the previous timer.
    """
    root_owned(MANIFEST)
    manifest_bytes = MANIFEST.read_bytes()
    manifest = json.loads(manifest_bytes)
    if set(manifest["files"]) != {str(path) for path, _ in FILES.values()}:
        raise ValueError("Installation manifest does not match this component; inspect before upgrading.")
    changes = []
    for source, (path, mode) in FILES.items():
        root_owned(path)
        installed = path.read_bytes()
        if hashlib.sha256(installed).hexdigest() != manifest["files"][str(path)]:
            raise ValueError(f"Installed file differs from its manifest; preserving it: {path}")
        replacement = source.read_bytes()
        if replacement != installed:
            changes.append((path, mode, installed, replacement))
    if changes and Logind().active_children(load_policy()):
        raise ValueError("Log out child accounts before upgrading/restarting the timer.")
    if not changes:
        # The installed code is this checkout's, so it already accepts owner/adults.
        if record_household():
            print("Recorded the Game Room owner and adults in the playtime policy.", flush=True)
        children_group(load_policy())
        print("Playtime code is already up to date.", flush=True)
        return
    run("/usr/bin/systemd-analyze", "verify", str(DEPLOYMENT / SERVICE))
    # Older timers refuse a policy with owner/adults, so those are recorded only once the new
    # code is in place, and the policy is part of the rollback.
    policy_bytes, policy_mode = POLICY_PATH.read_bytes(), stat.S_IMODE(POLICY_PATH.stat().st_mode)
    recorded = False
    try:
        for path, mode, _, replacement in changes:
            atomic_bytes(path, replacement, mode)
            manifest["files"][str(path)] = hashlib.sha256(replacement).hexdigest()
        atomic_json(MANIFEST, manifest, mode=0o600)
        recorded = record_household()
        run("/usr/bin/systemctl", "daemon-reload")
        run("/usr/bin/systemctl", "restart", SERVICE)
        run("/usr/bin/systemctl", "is-active", "--quiet", SERVICE)
    except BaseException:
        for path, mode, installed, _ in changes:
            atomic_bytes(path, installed, mode)
        atomic_bytes(MANIFEST, manifest_bytes, 0o600)
        atomic_bytes(POLICY_PATH, policy_bytes, policy_mode)
        run("/usr/bin/systemctl", "daemon-reload")
        run("/usr/bin/systemctl", "restart", SERVICE)
        raise
    if recorded:
        print("Recorded the Game Room owner and adults in the playtime policy.", flush=True)
    children_group(load_policy())
    print("Upgraded playtime: " + ", ".join(str(path) for path, *_ in changes)
          + ". Usage and sessions unchanged.", flush=True)


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def gated(content):
    """LightDM PAM text with the gate block before its common-account include."""
    if GATE_MARKER in content:
        raise ValueError("The login gate line is already present; inspect before installing again.")
    lines = content.splitlines(keepends=True)
    anchors = [index for index, line in enumerate(lines) if line.strip() == GATE_ANCHOR]
    if len(anchors) != 1 or not lines[anchors[0]].endswith(b"\n"):
        raise ValueError("Expected exactly one '@include common-account' line; refusing to edit an unfamiliar PAM file.")
    return b"".join(lines[:anchors[0]]) + GATE_BLOCK + b"".join(lines[anchors[0]:])


def ungated(content):
    """The text without our gate block, None if absent; refuses partial edits."""
    for block in (GATE_BLOCK, *OLDER_GATE_BLOCKS):
        if content.count(block) == 1:
            result = content.replace(block, b"")
            if GATE_MARKER not in result:
                return result
            break
    else:
        if GATE_MARKER not in content:
            return None
    raise ValueError("The login gate line was changed by hand; remove the 'game-room-child-gate' lines manually.")


def pam_module_directories():
    triplet = sysconfig.get_config_var("MULTIARCH") or "x86_64-linux-gnu"
    return [Path(f"/usr/lib/{triplet}/security"), Path(f"/lib/{triplet}/security"),
            Path("/usr/lib64/security"), Path("/lib64/security"),  # Fedora, openSUSE
            Path("/usr/lib/security"), Path("/lib/security")]


def installed_service_code():
    return FILES[PACKAGE / "playtime_service.py"][0]


def gate_services():
    return [path for path in GATE_SERVICES if path == GATE_REQUIRED_SERVICE or path.exists()]


def login_gate_problems():
    """Read-only preconditions; an empty list means the gate can be installed."""
    problems = []
    if GATE_MANIFEST.exists() or any(path.exists() or path.is_symlink() for path, _ in GATE_FILES.values()):
        problems.append("The login gate is already installed (or partly present); use --remove-login-gate first.")
    try:
        if b"def login_check" not in installed_service_code().read_bytes():
            problems.append("The installed timer predates the login check; run --upgrade first.")
    except OSError:
        problems.append("The playtime timer is not installed; install and upgrade it first.")
    if not read_status(STATE_DIR / "status.json").get("available"):
        problems.append("The playtime timer is not running/enforcing; children would be refused. Fix the timer first.")
    for module in PAM_MODULES:
        if not any((directory / module).is_file() for directory in pam_module_directories()):
            problems.append(f"PAM module {module} was not found.")
    for path in gate_services():
        try:
            gated(path.read_bytes())
        except (OSError, ValueError) as error:
            problems.append(f"{path}: {error}")
    return problems


def login_gate_plan():
    services = {}
    for path in gate_services():
        try:
            before = path.read_bytes()
            after = gated(before)
        except (OSError, ValueError) as error:
            services[str(path)] = f"cannot edit: {error}"
            continue
        services[str(path)] = "".join(difflib.unified_diff(
            before.decode().splitlines(keepends=True), after.decode().splitlines(keepends=True),
            fromfile=str(path), tofile=f"{path} (with gate)"))
    return {"ready": not login_gate_problems(), "prerequisites": login_gate_problems(),
            "creates": {str(destination): source.read_text() for source, (destination, _) in GATE_FILES.items()},
            "edits": services, "record": str(GATE_MANIFEST)}


def print_login_gate_plan():
    plan = login_gate_plan()
    print("Child login gate plan (nothing is changed by --plan-login-gate).")
    print("Ready." if plan["ready"] else "Not ready:\n  - " + "\n  - ".join(plan["prerequisites"]))
    for path, body in plan["creates"].items():
        print(f"\n=== create {path} ===\n{body}", end="")
    for path, diff in plan["edits"].items():
        print(f"\n=== edit {path} ===\n{diff}", end="")
    print(f"\nOriginal PAM files are recorded in {plan['record']} (root-only) for rollback.")


def probe_gate(wrapper, username):
    """Run the installed gate exactly as pam_exec would, for one account."""
    return subprocess.run([str(wrapper)], env={"PAM_USER": username, "PAM_TYPE": "account",
                                               "PAM_SERVICE": "lightdm", "PATH": "/usr/bin:/bin"},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)


def install_login_gate():
    problems = login_gate_problems()
    if problems:
        raise ValueError(" ".join(problems))
    root_owned(STATE_DIR, directory=True)
    services = []
    for path in gate_services():
        root_owned(path.parent, directory=True)
        root_owned(path)
        original = path.read_bytes()
        services.append((path, stat.S_IMODE(path.stat().st_mode), original, gated(original)))
    created, edited = [], []
    try:
        # The gate program and its PAM file exist before anything refers to them.
        for source, (destination, mode) in GATE_FILES.items():
            root_owned(destination.parent, directory=True)
            with destination.open("xb") as output:
                created.append(destination)
                output.write(source.read_bytes())
            destination.chmod(mode)
        wrapper = GATE_FILES[DEPLOYMENT / "game-room-login-gate"][0]
        policy = load_policy()
        children_group(policy)
        for adult in ["root", *adults(policy)]:
            if probe_gate(wrapper, adult).returncode != 0:
                raise ValueError(f"The gate did not allow {adult}; nothing was left installed.")
        outcomes = {}
        for child in children(policy):
            result = probe_gate(wrapper, child)
            if result.returncode not in (0, 1) or (result.returncode and (not result.stdout.strip() or result.stderr.strip())):
                raise ValueError(f"The gate failed unexpectedly for {child}: {result.stderr.strip()[:200]}")
            outcomes[child] = "allowed now" if result.returncode == 0 else "refused now: " + result.stdout.strip()
        atomic_json(GATE_MANIFEST, {
            "version": 1, "files": {str(path): sha256(path.read_bytes()) for path in created},
            "services": {str(path): {"original": original.decode(), "original_sha256": sha256(original),
                                     "gated_sha256": sha256(updated), "mode": mode}
                         for path, mode, original, updated in services}}, mode=0o600)
        created.append(GATE_MANIFEST)
        for path, mode, original, updated in services:
            edited.append((path, mode, original))
            atomic_bytes(path, updated, mode)
            if path.read_bytes() != updated:
                raise ValueError(f"Could not verify the edit of {path}.")
    except BaseException:
        # References first, then the files they point to.
        for path, mode, original in reversed(edited):
            atomic_bytes(path, original, mode)
        for path in reversed(created):
            if path.exists():
                path.unlink()
        raise
    print("Installed the child login gate in " + ", ".join(str(p) for p, *_ in services) + ".", flush=True)
    for child, outcome in outcomes.items():
        print(f"  {child}: {outcome}")
    print("Adults skip it. Test now: keep this terminal open, then sign out and back in to your own desktop. "
          "To undo: " + cli.sudo_hint("install-playtime", "--remove-login-gate"), flush=True)


def remove_login_gate():
    """Remove our substack lines first, then the files they referred to."""
    root_owned(GATE_MANIFEST)
    manifest = json.loads(GATE_MANIFEST.read_text())
    allowed_files = {str(path) for path, _ in GATE_FILES.values()}
    if set(manifest["files"]) - allowed_files or set(manifest["services"]) - {str(p) for p in GATE_SERVICES}:
        raise ValueError("Login-gate record does not match this component; inspect before removing anything.")
    for name, record in manifest["services"].items():
        path = Path(name)
        if not path.exists():
            continue
        root_owned(path)
        current = path.read_bytes()
        restored = ungated(current)
        if restored is None:
            print(f"{path}: gate line already absent.")
            continue
        atomic_bytes(path, restored, stat.S_IMODE(path.stat().st_mode))
        if sha256(restored) == record["original_sha256"]:
            print(f"{path}: restored to its original content.")
        else:
            print(f"{path}: removed only the gate lines (the file was otherwise updated since installation).")
    for name, checksum in manifest["files"].items():
        path = Path(name)
        if not path.exists():
            continue
        root_owned(path)
        if sha256(path.read_bytes()) != checksum:
            print(f"Preserving modified file (no longer referenced): {path}")
            continue
        path.unlink()
    os.replace(GATE_MANIFEST, GATE_MANIFEST.with_name("login-gate.removed.json"))
    print("Removed the child login gate. Timer, policy and usage unchanged.", flush=True)


def main():
    parser = argparse.ArgumentParser(prog="game-room install-playtime", description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--remove", action="store_true")
    mode.add_argument("--upgrade", action="store_true", help="Update installed code/unit, keeping policy and usage")
    mode.add_argument("--repair-notifications", action="store_true")
    mode.add_argument("--plan-login-gate", action="store_true",
                      help="Show the exact PAM files and LightDM edits of the child login gate; changes nothing")
    mode.add_argument("--install-login-gate", action="store_true",
                      help="Refuse child logins when the timer is down, no time is left, or at bedtime")
    mode.add_argument("--remove-login-gate", action="store_true", help="Undo --install-login-gate")
    parser.add_argument("--test", action="store_true", help="Run the guarded live test after notification repair")
    args = parser.parse_args()
    if args.test and not args.repair_notifications:
        parser.error("--test requires --repair-notifications")
    if not (args.plan or args.plan_login_gate) and os.geteuid() != 0:
        sys.exit("Installation/removal requires sudo in your terminal; no system change was made.")
    try:
        if args.plan:
            policy, problems = policy_for_accounts()
            print(json.dumps({"ready": not problems, "prerequisites": problems, "policy": policy,
                              "files": [str(path) for path, _ in FILES.values()],
                              "login_or_bootloader_changes": False,
                              "login_gate": "separate and optional; see --plan-login-gate"}, indent=2))
        elif args.plan_login_gate:
            print_login_gate_plan()
        elif args.install_login_gate:
            install_login_gate()
        elif args.remove_login_gate:
            remove_login_gate()
        elif args.apply:
            install()
        elif args.upgrade:
            upgrade()
        elif args.repair_notifications:
            repair_notifications()
            if args.test:
                # A separate process keeps the existing bounded recovery harness.
                if not LIVE_TEST.is_file():
                    sys.exit("The guarded live test is only in a development copy of Game Room (tools/household).")
                result = subprocess.run(["/usr/bin/python3", str(LIVE_TEST), "--run"],
                                        stdin=subprocess.DEVNULL)
                return result.returncode
        else:
            remove()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
