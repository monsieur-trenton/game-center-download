"""Root-owned enforcement helper, copied outside user homes before deployment."""
import argparse
from datetime import datetime
import fcntl
import grp
import json
import math
import os
from pathlib import Path
import pwd
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time

if not __package__:
    # Installed with -I: trust only the root-owned directory containing this file.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from playtime import (CHILDREN_GROUP, FEATURES, Ledger, MAX_QUANTUM, POLICY_PATH, STATE_DIR, TICK_SECONDS,
                          TIMER_DOWN_MESSAGE, login_decision, read_history, read_status, validate_bedtime,
                          validate_policy, valid_minutes, children)
else:
    from .playtime import (CHILDREN_GROUP, FEATURES, Ledger, MAX_QUANTUM, POLICY_PATH, STATE_DIR, TICK_SECONDS,
                           TIMER_DOWN_MESSAGE, login_decision, read_history, read_status, validate_bedtime,
                           validate_policy, valid_minutes, children)

# Consecutive logind failures (about one minute) before exiting so systemd
# restarts the service with a fresh system-bus connection.
MAX_LOGIND_FAILURES = 12
COUNTED_STATES = {"active", "online"}
# Policy-changing admin operations. The PIN helper checks this tuple so a newer
# helper never sends an operation an older installed timer would misread.
MINUTE_OPERATIONS = ("set-limit", "grant", "set-weekday", "set-weekend")
ADMIN_OPERATIONS = MINUTE_OPERATIONS + ("set-bedtime", "clear-bedtime", "repair-day")
LOGIN_CHECK_SECONDS = 5


def log(message):
    print(message, file=sys.stderr, flush=True)


def root_owned(path, directory=False):
    path = Path(path)
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"Expected a root-owned, non-writable {'directory' if directory else 'file'}: {path}")


def atomic_json(path, data, mode=0o644):
    path = Path(path)
    root_owned(path.parent, directory=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_policy():
    root_owned(POLICY_PATH.parent, directory=True)
    root_owned(POLICY_PATH)
    return validate_policy(json.loads(POLICY_PATH.read_text()), bound=True)


def account_for(policy, username):
    if username not in children(policy):
        raise ValueError("Only the child accounts in the playtime policy can be timed.")
    account = pwd.getpwnam(username)
    if account.pw_uid != policy["children"][username]["uid"] or account.pw_uid < 1000:
        raise ValueError(f"UID changed for {username}; stop and inspect the account mapping.")
    if account.pw_dir != f"/home/{username}":
        raise ValueError(f"Unexpected home directory for {username}.")
    return account


class Logind:
    errors = ()  # D-Bus failures that one poll survives; set when connected.
    reported = frozenset()
    skipped = frozenset()  # Children whose account check failed on the last poll.

    def __init__(self):
        import dbus
        self.errors = (dbus.exceptions.DBusException,)
        self.bus = dbus.SystemBus()
        self.manager = dbus.Interface(self.bus.get_object("org.freedesktop.login1", "/org/freedesktop/login1"),
                                      "org.freedesktop.login1.Manager")

    def session_state(self, path):
        session = self.bus.get_object("org.freedesktop.login1", path)
        return str(session.Get("org.freedesktop.login1.Session", "State",
                               dbus_interface="org.freedesktop.DBus.Properties"))

    def active_children(self, policy):
        expected, skipped = {}, set()
        for name in children(policy):
            # One missing or changed account must not stop timing the other.
            try:
                expected[account_for(policy, name).pw_uid] = name
            except (KeyError, ValueError) as error:
                skipped.add(name)
                problem = f"Not timing {name}: {error or 'account missing'}"
                if problem not in self.reported:
                    self.reported = self.reported | {problem}
                    log(problem)
        self.skipped = frozenset(skipped)
        active = set()
        for session in self.manager.ListSessions():
            uid, user = int(session[1]), str(session[2])
            if expected.get(uid) != user or user in active:
                continue
            try:
                state = self.session_state(session[4])
            except self.errors:
                continue  # The session ended between listing and inspection.
            # A "closing" session is already logging out (e.g. lingering processes).
            if state in COUNTED_STATES:
                active.add(user)
        return active

    def terminate(self, policy, username):
        account = account_for(policy, username)
        self.manager.TerminateUser(account.pw_uid)


def notify(policy, warning):
    account = account_for(policy, warning["username"])
    seconds = warning["seconds"]
    bedtime = warning.get("reason") == "bedtime"
    if warning["kind"] == "save" and bedtime:
        message = f"It's bedtime. Save and quit now. You will be signed out in {seconds} seconds."
    elif warning["kind"] == "save":
        message = f"Daily playtime is up. Save and quit now. You will be signed out in {seconds} seconds."
    elif bedtime:
        message = f"Bedtime in {math.ceil(seconds / 60)} minute(s). Finish up and save your game."
    else:
        message = f"{math.ceil(seconds / 60)} minute(s) of playtime left today. Finish up and save your game."
    environment = {"PATH": "/usr/bin:/bin", "HOME": account.pw_dir,
                   "XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}",
                   "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{account.pw_uid}/bus"}
    subprocess.run(["/usr/bin/setpriv", "--reuid", str(account.pw_uid), "--regid", str(account.pw_gid),
                    "--clear-groups", "/usr/bin/notify-send", "--app-name=Game room", "--urgency=critical",
                    "--expire-time=0", "Daily playtime", message], env=environment,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True, timeout=3)


def publish(status, enforcing):
    status = {key: value for key, value in status.items() if key not in ("warnings", "terminate")}
    status["enforcing"] = enforcing
    atomic_json(STATE_DIR / "status.json", status)


def open_ledger():
    root_owned(STATE_DIR, directory=True)
    path = STATE_DIR / "usage.sqlite3"
    if path.exists() or path.is_symlink():
        root_owned(path)
    return Ledger(path)


class Enforcer:
    """One poll of the timer; separated from serve() so it can run with fakes."""
    def __init__(self, ledger, logind, clock=time.monotonic):
        self.ledger, self.logind, self.clock = ledger, logind, clock
        self.status = None
        self.previous_active = set()
        self.last_poll = None
        self.carry = 0.0
        self.failures = 0
        self.reported = set()

    def quantum(self):
        """Prepay the first poll; afterwards charge measured monotonic time,
        capped so a stalled poll cannot bill a long gap. Monotonic time does
        not advance during suspend."""
        now = self.clock()
        if self.last_poll is None:
            self.last_poll = now
            return TICK_SECONDS
        self.carry = min(self.carry + max(0.0, now - self.last_poll), float(MAX_QUANTUM))
        self.last_poll = now
        charged = int(self.carry)
        self.carry -= charged
        return charged

    def report(self, message):
        if message not in self.reported:
            self.reported.add(message)
            log(message)

    def step(self):
        policy = load_policy()
        try:
            active = self.logind.active_children(policy)
        except self.logind.errors as error:
            self.failures += 1
            log(f"Session lookup failed ({self.failures}): {error}")
            if self.failures >= MAX_LOGIND_FAILURES:
                sys.exit("logind remained unavailable; exiting so systemd restarts the timer.")
            return None
        self.failures = 0
        status = self.ledger.tick(policy, active, quantum=self.quantum(), mark_warnings=False)
        # Published so the launcher need not claim enforcement for a broken account.
        status["untimed"] = sorted(getattr(self.logind, "skipped", ()))
        status["features"] = list(FEATURES)
        # Family usage for the last week; status.json is world-readable by design.
        status["history"] = self.ledger.history(policy, status["updated_at"])
        if status.get("clock_anomaly"):
            anomaly = status["clock_anomaly"]
            self.report(f"Clock anomaly: ledger had {anomaly['stored_day']}, clock says {anomaly['current_day']}; "
                        "using the clock. Run 'game-room-time admin repair-day' once the clock is correct.")
        warned = {warning["username"] for warning in status["warnings"]}
        for username in active - self.previous_active - warned:
            child = status["children"][username]
            if child["exhausted"] and child["save_grace_remaining"] > 0:
                status["warnings"].append({"username": username, "kind": "save", "seconds": child["save_grace_remaining"],
                                           "reason": "bedtime" if child.get("reason") == "bedtime" else "allowance"})
        self.previous_active = active
        self.status = status
        publish(status, True)
        for warning in status["warnings"]:
            try:
                notify(policy, warning)
            except (subprocess.SubprocessError, OSError, KeyError, ValueError) as error:
                # Not marked as delivered, so the next poll retries it.
                self.report(f"Warning delivery failed for {warning['username']} "
                            f"({warning['kind']} {warning.get('thresholds', [])}): {error}; retrying")
                continue
            self.ledger.mark_warned(status["day"], warning["username"], warning.get("thresholds", ()))
        for username in status["terminate"]:
            try:
                # Honor a grant committed during warning delivery before logout.
                latest_policy = load_policy()
                latest = self.ledger.tick(latest_policy, quantum=0)
                child = latest["children"][username]
                if child["remaining_seconds"] > 0 or child["save_grace_remaining"] > 0:
                    continue
                self.logind.terminate(latest_policy, username)
                print(f"Daily allowance exhausted: signed out {username}", flush=True)
            except Exception as error:
                log(f"Logout failed for {username}: {error}")
        return status


def serve():
    root_owned(STATE_DIR, directory=True)
    lock = (STATE_DIR / "service.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    ledger = open_ledger()
    enforcer = None
    try:
        enforcer = Enforcer(ledger, Logind())
        while not stopped.is_set():
            enforcer.step()
            stopped.wait(TICK_SECONDS)
    finally:
        ledger.close()
        if enforcer and enforcer.status:
            publish(enforcer.status, False)


def admin(args):
    """One validated policy/ledger change. `args` has operation, username,
    minutes and (for set-bedtime) bedtime={"start": "HH:MM", "end": "HH:MM"}."""
    operation, username = args.operation, args.username
    minutes, bedtime = getattr(args, "minutes", None), getattr(args, "bedtime", None)
    if operation not in ADMIN_OPERATIONS:
        raise ValueError("Unknown playtime operation.")
    policy = load_policy()
    if operation == "repair-day":
        if username is not None or minutes is not None or bedtime is not None:
            raise ValueError("repair-day takes no child or minutes.")
    elif operation in MINUTE_OPERATIONS:
        if username is None or minutes is None or bedtime is not None:
            raise ValueError(f"{operation} needs a child and a number of minutes.")
        account_for(policy, username)
    elif username is None or minutes is not None or (bedtime is None) != (operation == "clear-bedtime"):
        raise ValueError("set-bedtime needs a child, a start and an end time; clear-bedtime needs only a child.")
    else:
        account_for(policy, username)
    ledger = open_ledger()
    try:
        if operation == "repair-day":
            # Only after confirming the system clock (timedatectl) is correct.
            print(json.dumps(ledger.repair_day(policy, datetime.now().timestamp())))
            return
        if operation == "grant":
            ledger.grant(policy, username, minutes, datetime.now().timestamp())
            print(json.dumps({"updated": username, "operation": operation, "minutes": minutes}))
            return
        child = policy["children"][username]
        if operation in MINUTE_OPERATIONS:
            if not valid_minutes(minutes):
                raise ValueError("Daily allowance must be 0 to 1440 minutes.")
            if operation == "set-limit":
                # One allowance for every day again, as before weekday/weekend values.
                child["daily_minutes"] = minutes
                child.pop("weekday_minutes", None)
                child.pop("weekend_minutes", None)
            else:
                child["weekday_minutes" if operation == "set-weekday" else "weekend_minutes"] = minutes
            result = {"updated": username, "operation": operation, "minutes": minutes}
        elif operation == "set-bedtime":
            validate_bedtime(bedtime)
            child["bedtime"] = {"start": bedtime["start"], "end": bedtime["end"]}
            result = {"updated": username, "operation": operation, "bedtime": child["bedtime"]}
        else:
            child.pop("bedtime", None)
            result = {"updated": username, "operation": operation, "bedtime": None}
        atomic_json(POLICY_PATH, validate_policy(policy, bound=True))
        # The running service publishes current usage within five seconds. Do
        # not claim enforcement is active just because a helper can write policy.
        print(json.dumps(result))
    finally:
        ledger.close()


def admin_arguments(args):
    """Strictly convert the CLI's trailing values for admin()."""
    values = args.values
    args.minutes = args.bedtime = None
    if args.operation in MINUTE_OPERATIONS and len(values) == 1:
        if not values[0].isascii() or not values[0].isdigit() or len(values[0]) > 4:
            raise ValueError("Minutes must be a whole number from 0 to 1440.")
        args.minutes = int(values[0])
    elif args.operation == "set-bedtime" and len(values) == 2:
        args.bedtime = {"start": values[0], "end": values[1]}
    elif values:
        raise ValueError(f"Unexpected values for {args.operation}.")
    return args


def is_child(username, policy_loader=None):
    """A member of the children group, or a child in the installed policy.

    The group is checked first and needs no file; the policy also counts so a
    child missing from the group is still timed. A policy that can't be read
    adds no one (the group still applies)."""
    try:
        if username in grp.getgrnam(CHILDREN_GROUP).gr_mem:
            return True
    except KeyError:
        pass
    try:
        return username in children((policy_loader or load_policy)())
    except Exception:
        return False


def login_check(username, path=None, now=None, policy_loader=None):
    """pam_exec account check. Adults return 0 without any status check.

    Children are refused (1) unless status.json is fresh, enforcing, root-owned
    and grants time now. Any error refuses a child: fail closed for children.
    """
    if not username or not is_child(username, policy_loader):
        return 0
    try:
        path = STATE_DIR / "status.json" if path is None else Path(path)
        root_owned(path.parent, directory=True)
        root_owned(path)
        allowed, message = login_decision(username, read_status(path, now), time.time() if now is None else now)
    except Exception:
        allowed, message = False, TIMER_DOWN_MESSAGE
    if not allowed:
        print(message, flush=True)
    return 0 if allowed else 1


def main():
    parser = argparse.ArgumentParser(description="Protected child-account daily playtime")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("status")
    commands.add_parser("history", help="Last 7 days of used/extra minutes per child (read-only)")
    gate = commands.add_parser("login-check", help="pam_exec account check; the user comes from PAM_USER")
    gate.add_argument("username", nargs="?", help="Account to check when not run by PAM (testing)")
    settings = commands.add_parser("admin")
    settings.add_argument("operation", choices=ADMIN_OPERATIONS)
    settings.add_argument("username", nargs="?", help="A child account from the playtime policy")
    settings.add_argument("values", nargs="*", help="minutes, or bedtime START END as HH:MM")
    args = parser.parse_args()
    if args.command == "login-check":
        # PAM_USER wins: pam_exec always sets it, and no argument is passed.
        signal.signal(signal.SIGALRM, lambda *_: os._exit(1))
        signal.alarm(LOGIN_CHECK_SECONDS)
        sys.exit(login_check(os.environ.get("PAM_USER") or args.username))
    if args.command == "status":
        print(json.dumps(read_status(), indent=2))
        return
    if args.command == "history":
        history = read_history(read_status())
        if history is None:
            sys.exit("No usage history published yet; is the timer upgraded and running?")
        print(json.dumps(history, indent=2))
        return
    if os.geteuid() != 0:
        sys.exit("Changing limits and enforcing logout require adult authentication through the installed helper.")
    os.umask(0o077)
    try:
        if args.command == "serve":
            serve()
        else:
            admin(admin_arguments(args))
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
