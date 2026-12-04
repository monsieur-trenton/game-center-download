"""PIN authorization for bounded playtime operations; no general elevation.

The installed command runs through argument-scoped polkit actions. Only the
configure action requires system authentication. The request action checks a
root-only hash and persistent attempt limits before calling the existing timer.
"""
from contextlib import contextmanager
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import pwd
import re
import signal
import sqlite3
import stat
import sys
import tempfile
import time
import fcntl

HELPER = "/usr/local/bin/game-room-parent"
STORE = Path("/var/lib/game-room-playtime/parent-pin.json")
STATUS = STORE.with_name("parent-pin-status.json")
ITERATIONS = 600_000
ATTEMPTS = 5
LOCK_SECONDS = 300  # First lockout; each further lockout doubles it.
MAX_LOCK_SECONDS = 86400
# A last-seen time further ahead than this came from a clock that has since
# been corrected; do not let it extend a lockout indefinitely.
CLOCK_SKEW_SECONDS = 600
# Who may use the PIN, and whose playtime it changes, comes from the
# root-owned playtime policy written by game-room install-playtime.
POLICY = Path("/etc/game-room/playtime.json")
ACCOUNT_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
TIMER_CODE = Path("/opt/game-room-playtime")
INSTALLED_HELPER = Path("/opt/game-room-parent-controls/parent_controls.py")
# Operation -> minimum minutes. Each is a single, exact change for one child.
MINUTE_OPERATIONS = {"set-limit": 0, "grant": 1, "set-weekday": 0, "set-weekend": 0}
BEDTIME_OPERATIONS = ("set-bedtime", "clear-bedtime")
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def validate_pin(pin):
    if not isinstance(pin, str) or not 6 <= len(pin) <= 12 or not pin.isascii() or not pin.isdigit():
        raise ValueError("Choose a PIN containing 6 to 12 digits.")
    return pin


def household(path=POLICY):
    """{"owner", "adults", "children"} from the installed, root-owned playtime policy."""
    path = Path(path)
    checked(path.parent, directory=True)
    checked(path)
    policy = json.loads(path.read_text())
    if not isinstance(policy, dict) or not isinstance(policy.get("children"), dict):
        raise ValueError("The playtime policy is unreadable; reinstall parental controls.")
    owner, adults, children = policy.get("owner"), policy.get("adults", []), tuple(policy["children"])
    if not isinstance(owner, str):
        raise ValueError("Run game-room install-playtime --upgrade with sudo to record who owns Game Room; nothing was changed.")
    names = [owner, *adults, *children] if isinstance(adults, list) else None
    if not names or not all(isinstance(n, str) and ACCOUNT_NAME.fullmatch(n) for n in names):
        raise ValueError("The playtime policy is unreadable; reinstall parental controls.")
    return {"owner": owner, "adults": tuple(adults), "children": children}


def validate_request(data, children):
    """Exactly one of:
    {pin, operation: set-limit|grant|set-weekday|set-weekend, username, minutes}
    {pin, operation: set-bedtime, username, start: "HH:MM", end: "HH:MM"}
    {pin, operation: clear-bedtime, username}
    """
    if not isinstance(data, dict):
        raise ValueError("Invalid playtime request.")
    operation = data.get("operation")
    if operation in MINUTE_OPERATIONS:
        fields = {"pin", "operation", "username", "minutes"}
    elif operation == "set-bedtime":
        fields = {"pin", "operation", "username", "start", "end"}
    elif operation == "clear-bedtime":
        fields = {"pin", "operation", "username"}
    else:
        raise ValueError("Only a child's playtime can be changed.")
    if set(data) != fields:
        raise ValueError("Invalid playtime request.")
    if data["username"] not in children:
        raise ValueError("Only a child's playtime can be changed.")
    if operation in MINUTE_OPERATIONS and (type(data["minutes"]) is not int
                                           or not MINUTE_OPERATIONS[operation] <= data["minutes"] <= 1440):
        raise ValueError("Invalid number of minutes.")
    if operation == "set-bedtime":
        if not all(isinstance(data[k], str) and CLOCK.fullmatch(data[k]) for k in ("start", "end")):
            raise ValueError("Bedtime must use 24-hour HH:MM times.")
        if data["start"] == data["end"]:
            raise ValueError("Bedtime start and end must differ.")
    validate_pin(data["pin"])
    return data


def checked(path, directory=False, private=False):
    info = Path(path).lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError("Parent-control storage has unexpected ownership or permissions.")


def write_json(path, data, mode=0o600):
    checked(path.parent, directory=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".parent-")
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class PinStore:
    def __init__(self, path=STORE):
        self.path = Path(path)

    @contextmanager
    def locked(self):
        checked(self.path.parent, directory=True)
        path = self.path.with_suffix(".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            checked(path, private=True)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def configure(self, pin):
        validate_pin(pin)
        salt = os.urandom(32)
        digest = hashlib.pbkdf2_hmac("sha256", pin.encode("ascii"), salt, ITERATIONS)
        with self.locked():
            record = {"version": 1, "iterations": ITERATIONS, "salt": salt.hex(), "digest": digest.hex(),
                      "failures": 0, "locked_until": 0, "last_seen": time.time(),
                      "lockouts": 0, "failed_attempts": 0, "last_failure": 0}
            write_json(self.path, record)
            self.publish(record)

    def publish(self, record):
        """Public, non-secret summary for the launcher: no hash or salt."""
        write_json(self.path.with_name("parent-pin-status.json"), {
            "configured": True, "failed_attempts": record["failed_attempts"],
            "last_failure": record["last_failure"], "locked_until": record["locked_until"]}, 0o644)

    def authorize(self, pin, action, now=None):
        validate_pin(pin)
        with self.locked():
            if not self.path.exists():
                raise ValueError("Set up a parent PIN first.")
            checked(self.path, private=True)
            record = json.loads(self.path.read_text())
            # Records written before growing lockouts lack the newer counters.
            for key in ("lockouts", "failed_attempts", "last_failure"):
                record.setdefault(key, 0)
            if (record.get("version") != 1 or record.get("iterations") != ITERATIONS
                    or type(record.get("failures")) is not int or not 0 <= record["failures"] <= ATTEMPTS
                    or any(type(record[k]) is not int or record[k] < 0 for k in ("lockouts", "failed_attempts"))):
                raise ValueError("Reset the parent PIN using system authentication.")
            if any(type(record.get(k)) not in (int, float) or not math.isfinite(record[k]) or record[k] < 0
                   for k in ("last_seen", "locked_until", "last_failure")):
                raise ValueError("Reset the parent PIN using system authentication.")
            salt, digest = bytes.fromhex(record["salt"]), bytes.fromhex(record["digest"])
            if len(salt) != 32 or len(digest) != 32:
                raise ValueError("Reset the parent PIN using system authentication.")
            now = time.time() if now is None else now
            if record["last_seen"] > now + CLOCK_SKEW_SECONDS:
                # The clock was ahead and has been corrected (or was rolled
                # back). Trust it, but keep at most one full lock window.
                record["last_seen"] = now
                record["locked_until"] = min(record["locked_until"], now + lock_seconds(record["lockouts"]))
                write_json(self.path, record)
            # Within the skew bound, rolling the clock back never shortens a lockout.
            current = max(now, record["last_seen"])
            if current < record["locked_until"]:
                raise ValueError(f"Too many attempts. Try again in {math.ceil(record['locked_until'] - current)} seconds.")
            if record["failures"] >= ATTEMPTS:
                record["failures"] = 0
            record["last_seen"] = current
            # Reserve the attempt before hashing or performing an action. A
            # killed process cannot erase failures; flock serializes callers.
            record["failures"] += 1
            record["failed_attempts"] += 1
            record["last_failure"] = current
            if record["failures"] >= ATTEMPTS:
                record["lockouts"] += 1
                record["locked_until"] = current + lock_seconds(record["lockouts"])
            write_json(self.path, record)
            self.publish(record)
            actual = hashlib.pbkdf2_hmac("sha256", pin.encode("ascii"), salt, ITERATIONS)
            if not hmac.compare_digest(actual, digest):
                raise ValueError("Incorrect parent PIN.")
            # The PIN is proven: clear failures even if the action then fails.
            record.update(failures=0, locked_until=0, lockouts=0, failed_attempts=0)
            write_json(self.path, record)
            self.publish(record)
            # Authorize exactly this action. No reusable unlock token is issued.
            action()


def lock_seconds(lockouts):
    """5 minutes for the first lockout, doubling for each further one, up to a day."""
    return min(LOCK_SECONDS * 2 ** min(max(lockouts, 1) - 1, 20), MAX_LOCK_SECONDS)


def status(path=STATUS):
    """Public PIN state; failed_attempts counts attempts since the last success."""
    try:
        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict) or data.get("configured") is not True:
            raise ValueError
        attempts = data.get("failed_attempts", 0)
        times = {k: data.get(k, 0) if type(data.get(k, 0)) in (int, float) else 0 for k in ("last_failure", "locked_until")}
        return {"configured": True, "failed_attempts": attempts if type(attempts) is int and attempts >= 0 else 0, **times}
    except (OSError, ValueError, AttributeError):
        return {"configured": False, "failed_attempts": 0, "last_failure": 0, "locked_until": 0}


def configured(path=STATUS):
    return status(path)["configured"]


def read_payload(stream):
    data = stream.read(513)
    if len(data) > 512:
        raise ValueError("Parent-control request is too large.")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError):
        raise ValueError("Invalid parent-control request.") from None
    if not isinstance(value, dict):
        raise ValueError("Invalid parent-control request.")
    return value


def apply_request(data):
    # Import only the separately installed, root-owned timer code. Never import
    # Python code from a caller-controlled home or working directory as root.
    directory = TIMER_CODE
    checked(directory, directory=True)
    for name in ("playtime_service.py", "playtime.py"):
        checked(directory / name)
    sys.path.insert(0, str(directory))
    import playtime_service
    from types import SimpleNamespace
    # An older timer treats any unknown operation as "grant"; never send it one.
    if data["operation"] not in getattr(playtime_service, "ADMIN_OPERATIONS", ("set-limit", "grant", "repair-day")):
        raise ValueError("Update the playtime timer first (install-playtime.py --upgrade); nothing was changed.")
    bedtime = {"start": data["start"], "end": data["end"]} if data["operation"] == "set-bedtime" else None
    playtime_service.admin(SimpleNamespace(operation=data["operation"], username=data["username"],
                                           minutes=data.get("minutes"), bedtime=bedtime))


def installed_operations(path=INSTALLED_HELPER):
    """Operations the installed, root-owned helper accepts (for the launcher)."""
    try:
        info = Path(path).stat()
        text = Path(path).read_text() if info.st_uid == 0 else ""
    except OSError:
        return ()
    if '"set-bedtime"' in text:
        return tuple(MINUTE_OPERATIONS) + BEDTIME_OPERATIONS
    return ("set-limit", "grant") if text else ()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if os.geteuid() != 0:
        raise ValueError("Use the installed parent-controls helper.")
    if argv not in (["configure"], ["request"]):
        raise ValueError("Unknown parent-control operation.")
    caller = int(os.environ.get("PKEXEC_UID", "0"))
    family = household()
    callers = {family["owner"], *family["adults"], *family["children"]}
    if caller != 0 and (caller < 1000 or pwd.getpwuid(caller).pw_name not in callers):
        raise ValueError("This account cannot use Game room parent controls.")
    os.umask(0o077)
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(ValueError("Parent-control request timed out.")))
    signal.alarm(15)
    data = read_payload(sys.stdin.buffer)
    store = PinStore()
    if argv == ["configure"]:
        if set(data) != {"pin"}:
            raise ValueError("Invalid PIN setup request.")
        store.configure(data["pin"])
        print('{"configured": true}')
    elif data.get("operation") == "approve-restore":
        if (pwd.getpwuid(caller).pw_name != family["owner"]
                or set(data) != {"operation", "pin", "owner", "game", "version"}
                or type(data["owner"]) is not int or data["owner"] != caller
                or data["game"] not in ("super-mario-bros-3-state-0", "twilight-princess-gci", "minecraft-verification-world",
                                        "sands-of-time-profiles")
                or not isinstance(data["version"], str) or not re.fullmatch(r"[0-9]{20}-[0-9a-f]{32}", data["version"])):
            raise ValueError("Invalid restore approval.")
        approval = {k: data[k] for k in ("owner", "game", "version")}
        store.authorize(data["pin"], lambda: None)
        print(json.dumps(approval))
    else:
        validate_request(data, family["children"])
        store.authorize(data["pin"], lambda: apply_request(data))
    signal.alarm(0)


def run(argv=None):
    try:
        main(argv)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        # Errors use fixed messages, never the submitted PIN/request contents.
        sys.exit(str(error) if isinstance(error, ValueError) else "Parent controls failed; check installation and try again.")


if __name__ == "__main__":
    run()
