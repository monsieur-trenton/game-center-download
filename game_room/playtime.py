"""Daily child-account quotas. No GTK, authentication, or process termination here."""
from datetime import date, datetime, time, timedelta
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

# Which accounts are children comes from the household's policy, never the code.
# The installer also puts them in this group so the login gate can skip
# everyone else without reading any file.
CHILDREN_GROUP = "gameroom-children"
ACCOUNT_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
MAX_CHILDREN = 8
MAX_ADULTS = 16
TICK_SECONDS = 5
# The service charges measured monotonic time between polls, never more than
# this per poll, so a stalled or slow poll cannot bill a long gap.
MAX_QUANTUM = 2 * TICK_SECONDS
POLICY_PATH = Path("/etc/game-room/playtime.json")
STATE_DIR = Path("/var/lib/game-room-playtime")
HELPER_PATH = "/usr/local/bin/game-room-time"


# Optional per-child keys added for child-account readiness. Policies written
# before them (display_name, daily_minutes, uid only) keep their meaning:
# daily_minutes is the allowance on every day and there is no bedtime.
# owner: the account that set up Game Room (approves verified save restores).
# adults: other accounts that may use the parent PIN. Both optional, for
# policies written before they existed.
POLICY_KEYS = {"version", "timezone", "warning_seconds", "save_grace_seconds", "children", "owner", "adults"}
CHILD_KEYS = {"display_name", "daily_minutes", "uid", "weekday_minutes", "weekend_minutes", "bedtime"}
CLOCK_PATTERN = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
HISTORY_DAYS = 7
# Reasons published in status.json when a child cannot play right now.
NO_TIME_LEFT = "no time left"
BEDTIME = "bedtime"
# Advertised in status.json so the launcher knows the running timer's abilities.
FEATURES = ("weekday-weekend", "bedtime", "history", "login-check")


def valid_minutes(value, minimum=0):
    return type(value) is int and minimum <= value <= 1440


def parse_clock(text):
    """Strict 24-hour HH:MM (00:00-23:59) to a time; anything else is refused."""
    if not isinstance(text, str) or not CLOCK_PATTERN.fullmatch(text):
        raise ValueError("Bedtime must use 24-hour HH:MM times, for example 21:00 and 07:00.")
    hours, minutes = text.split(":")
    return time(int(hours), int(minutes))


def validate_bedtime(bedtime):
    """A bedtime is {"start": "HH:MM", "end": "HH:MM"}; it may cross midnight."""
    if not isinstance(bedtime, dict) or set(bedtime) != {"start", "end"}:
        raise ValueError("Bedtime needs exactly a start and an end time.")
    if parse_clock(bedtime["start"]) == parse_clock(bedtime["end"]):
        raise ValueError("Bedtime start and end must differ; use a 0-minute allowance to block a whole day.")
    return bedtime


def validate_policy(policy, bound=False):
    if not isinstance(policy, dict) or set(policy) - POLICY_KEYS:
        raise ValueError("Playtime policy contains unknown settings.")
    children = policy.get("children")
    if policy.get("version") != 1 or not isinstance(children, dict) or not 0 < len(children) <= MAX_CHILDREN:
        raise ValueError(f"Playtime policy needs 1 to {MAX_CHILDREN} child accounts.")
    if not all(isinstance(name, str) and ACCOUNT_NAME.fullmatch(name) for name in children):
        raise ValueError("Each child must be named by their Linux account name.")
    owner, adults = policy.get("owner"), policy.get("adults", [])
    if owner is not None and not (isinstance(owner, str) and ACCOUNT_NAME.fullmatch(owner)):
        raise ValueError("The owner must be a Linux account name.")
    if (not isinstance(adults, list) or len(adults) > MAX_ADULTS or len(set(adults)) != len(adults)
            or not all(isinstance(name, str) and ACCOUNT_NAME.fullmatch(name) for name in adults)):
        raise ValueError(f"Adults must be a list of up to {MAX_ADULTS} Linux account names.")
    if ({owner} | set(adults)) & set(children):
        raise ValueError("An account can't be both a child and an adult.")
    if not isinstance(policy.get("timezone"), str):
        raise ValueError("Playtime policy needs a timezone name.")
    ZoneInfo(policy["timezone"])
    if policy.get("warning_seconds") != [600, 300, 60] or policy.get("save_grace_seconds") != 60:
        raise ValueError("Expected 10/5/1-minute warnings and a 60-second save grace.")
    uids = []
    for child in children.values():
        if not isinstance(child, dict) or set(child) - CHILD_KEYS:
            raise ValueError("Child playtime settings contain unknown fields.")
        name = child.get("display_name")
        if not isinstance(name, str) or not 0 < len(name) <= 40:
            raise ValueError("Each child needs a display name.")
        if not valid_minutes(child.get("daily_minutes")):
            raise ValueError("Daily allowance must be a whole number from 0 to 1440 minutes.")
        for key in ("weekday_minutes", "weekend_minutes"):
            if key in child and not valid_minutes(child[key]):
                raise ValueError("Weekday and weekend allowances must be whole numbers from 0 to 1440 minutes.")
        if "bedtime" in child:
            validate_bedtime(child["bedtime"])
        uid = child.get("uid")
        if bound and (type(uid) is not int or uid < 1000):
            raise ValueError("Installed policy must bind each child to their actual Linux UID.")
        if uid is not None:
            if type(uid) is not int:
                raise ValueError("A child's UID must be a number.")
            uids.append(uid)
    if len(uids) != len(set(uids)):
        raise ValueError("Children must have separate Linux UIDs.")
    return policy


def children(policy):
    """The policy's child accounts, in the order the household listed them."""
    return tuple(policy["children"])


def is_weekend(day):
    """Saturday and Sunday of the ledger day (a date in the policy timezone)."""
    return day.weekday() >= 5


def minutes_for(child, day):
    """The allowance for a ledger day: weekday/weekend value, else daily_minutes."""
    return child.get("weekend_minutes" if is_weekend(day) else "weekday_minutes", child["daily_minutes"])


def bedtime_state(bedtime, timezone, now):
    """Where `now` sits relative to a child's bedtime window, or None without one.

    Returns {"inside": bool, "start": ts, "end": ts}: the current window when
    inside it, otherwise the next one. Local wall-clock times in the policy
    timezone; a window whose end is not after its start crosses midnight.
    """
    if not bedtime:
        return None
    validate_bedtime(bedtime)
    zone = ZoneInfo(timezone)
    start, end = parse_clock(bedtime["start"]), parse_clock(bedtime["end"])
    today = datetime.fromtimestamp(now, zone).date()
    upcoming = []
    for offset in (-1, 0, 1):
        day = today + timedelta(days=offset)
        begin = datetime.combine(day, start, zone).timestamp()
        finish = datetime.combine(day + timedelta(days=1 if end < start else 0), end, zone).timestamp()
        if begin <= now < finish:
            return {"inside": True, "start": begin, "end": finish}
        if begin > now:
            upcoming.append((begin, finish))
    begin, finish = min(upcoming)
    return {"inside": False, "start": begin, "end": finish}


class Ledger:
    """Charged session time survives logout, service restart and reboot.

    Each active account is charged once per tick, irrespective of its number of
    sessions: the first poll prepays five seconds, later polls charge measured
    monotonic time (at most MAX_QUANTUM). Suspended time is not charged.
    A short session may round up to five seconds. Adults never enter this ledger.
    """
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), timeout=5)
        if str(path) != ":memory:":
            os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS usage (
                day TEXT NOT NULL, username TEXT NOT NULL,
                used_seconds INTEGER NOT NULL DEFAULT 0,
                bonus_seconds INTEGER NOT NULL DEFAULT 0,
                grace_used_seconds INTEGER NOT NULL DEFAULT 0,
                warned TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (day, username));
        """)

    def today(self, policy, now):
        return datetime.fromtimestamp(now, ZoneInfo(policy["timezone"])).date()

    def day(self, policy, now):
        day = self.today(policy, now)
        previous = self.db.execute("SELECT value FROM metadata WHERE key='latest_day'").fetchone()
        try:
            latest = date.fromisoformat(previous[0]) if previous else day
        except (TypeError, ValueError):
            latest = None
        if latest is None or latest > day + timedelta(days=1):
            # A stored day further ahead came from a bogus forward clock jump.
            # Trust the current clock so the ledger cannot freeze on it.
            anomaly = {"stored_day": previous[0], "current_day": day.isoformat(), "detected_at": now}
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('clock_anomaly', ?)", (json.dumps(anomaly),))
        elif latest > day:
            # Rolling the wall clock back a day never creates a fresh allowance.
            day = latest
        day = day.isoformat()
        self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('latest_day', ?)", (day,))
        return day

    def current_day(self, policy, now):
        """The ledger day day() would use, without recording anything."""
        day = self.today(policy, now)
        row = self.db.execute("SELECT value FROM metadata WHERE key='latest_day'").fetchone()
        try:
            latest = date.fromisoformat(row[0]) if row else day
        except (TypeError, ValueError):
            return day
        return latest if day < latest <= day + timedelta(days=1) else day

    def history(self, policy, now, days=HISTORY_DAYS):
        """Used and extra (bonus) minutes per child for the last `days` ledger
        days, oldest first and ending today. Days without a record are zero.
        Read-only; used minutes are rounded to the nearest minute."""
        validate_policy(policy)
        last = self.current_day(policy, now)
        dates = [(last - timedelta(days=offset)).isoformat() for offset in range(days - 1, -1, -1)]
        found = {(row["day"], row["username"]): row for row in self.db.execute(
            "SELECT day, username, used_seconds, bonus_seconds FROM usage WHERE day >= ? AND day <= ?",
            (dates[0], dates[-1]))}
        result = {}
        for name in children(policy):
            entries = []
            for day in dates:
                row = found.get((day, name))
                used, bonus = (row["used_seconds"], row["bonus_seconds"]) if row else (0, 0)
                entries.append({"day": day, "used_minutes": (used + 30) // 60, "bonus_minutes": bonus // 60})
            result[name] = entries
        return {"days": dates, "children": result}

    def clock_anomaly(self):
        row = self.db.execute("SELECT value FROM metadata WHERE key='clock_anomaly'").fetchone()
        return json.loads(row[0]) if row else None

    def repair_day(self, policy, now):
        """Administrator repair after a corrected clock: trust today and drop
        usage recorded on days that have not happened yet."""
        validate_policy(policy)
        today = self.today(policy, now).isoformat()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            future = [row[0] for row in self.db.execute(
                "SELECT DISTINCT day FROM usage WHERE day > ? ORDER BY day", (today,))]
            self.db.execute("DELETE FROM usage WHERE day > ?", (today,))
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('latest_day', ?)", (today,))
            self.db.execute("DELETE FROM metadata WHERE key='clock_anomaly'")
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return {"day": today, "removed_future_days": future}

    def tick(self, policy, active=(), now=None, quantum=TICK_SECONDS, mark_warnings=True):
        """Charge active children. With mark_warnings=False, returned warnings
        are not recorded as delivered; call mark_warned() once delivery succeeds."""
        validate_policy(policy)
        if type(quantum) is not int or not 0 <= quantum <= MAX_QUANTUM:
            raise ValueError("Invalid accounting quantum.")
        if now is None:
            now = datetime.now().timestamp()
        active = set(active) & set(children(policy))
        result = {"day": None, "timezone": policy["timezone"], "updated_at": now,
                  "children": {}, "warnings": [], "terminate": []}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            day = self.day(policy, now)
            result["day"] = day
            ledger_day = date.fromisoformat(day)
            for name in children(policy):
                child = policy["children"][name]
                self.db.execute("INSERT OR IGNORE INTO usage(day, username) VALUES (?, ?)", (day, name))
                row = self.db.execute("SELECT * FROM usage WHERE day=? AND username=?", (day, name)).fetchone()
                used = row["used_seconds"] + (quantum if name in active else 0)
                minutes = minutes_for(child, ledger_day)
                allowance = minutes * 60 + row["bonus_seconds"]
                allowance_left = remaining = allowance - used
                # Bedtime counts like an allowance that runs out at its start:
                # time inside the window is negative remaining time, so the
                # usual warnings, save grace and logout apply unchanged.
                bedtime = bedtime_state(child.get("bedtime"), policy["timezone"], now)
                limit = "allowance"
                if bedtime:
                    until = -math.floor(now - bedtime["start"]) if bedtime["inside"] else math.ceil(bedtime["start"] - now)
                    if until < remaining:
                        remaining, limit = until, "bedtime"
                reason = None
                if remaining <= 0:
                    reason = NO_TIME_LEFT if allowance_left <= 0 else BEDTIME
                    limit = "allowance" if reason == NO_TIME_LEFT else "bedtime"
                grace_used = row["grace_used_seconds"]
                if remaining > 0:
                    grace_used = 0
                elif name in active:
                    grace_used += min(quantum, max(0, -remaining))
                grace = max(0, policy["save_grace_seconds"] - grace_used)
                warned = set(json.loads(row["warned"]))
                for threshold in policy["warning_seconds"] + [0]:
                    if remaining > threshold:
                        warned.discard(threshold)
                marks = set()
                if name in active:
                    if remaining <= 0 and grace_used >= policy["save_grace_seconds"]:
                        result["terminate"].append(name)
                    elif remaining <= 0:
                        if 0 not in warned:
                            result["warnings"].append({"username": name, "kind": "save", "seconds": grace,
                                                       "reason": limit})
                            marks = {0}
                    else:
                        eligible = [s for s in policy["warning_seconds"] if remaining <= s and s not in warned]
                        if eligible:
                            threshold = min(eligible)
                            result["warnings"].append({"username": name, "kind": "remaining", "seconds": remaining,
                                                       "reason": limit})
                            marks = {s for s in policy["warning_seconds"] if s >= threshold}
                if marks:
                    result["warnings"][-1]["thresholds"] = sorted(marks)
                    if mark_warnings:
                        warned |= marks
                self.db.execute("UPDATE usage SET used_seconds=?, grace_used_seconds=?, warned=? WHERE day=? AND username=?",
                                (used, grace_used, json.dumps(sorted(warned)), day, name))
                result["children"][name] = {
                    # daily_minutes is today's allowance (weekday or weekend).
                    "display_name": child["display_name"], "daily_minutes": minutes,
                    "default_minutes": child["daily_minutes"],
                    "weekday_minutes": child.get("weekday_minutes", child["daily_minutes"]),
                    "weekend_minutes": child.get("weekend_minutes", child["daily_minutes"]),
                    "weekend": is_weekend(ledger_day),
                    "bedtime": dict(child["bedtime"]) if child.get("bedtime") else None,
                    "in_bedtime": bool(bedtime and bedtime["inside"]),
                    "bonus_minutes": row["bonus_seconds"] // 60, "used_seconds": used,
                    "allowance_remaining_seconds": max(0, allowance_left),
                    "remaining_seconds": max(0, remaining), "save_grace_remaining": grace if remaining <= 0 else 0,
                    "exhausted": remaining <= 0, "signed_in": name in active, "reason": reason,
                }
            result["clock_anomaly"] = self.clock_anomaly()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return result

    def mark_warned(self, day, username, thresholds):
        """Record a delivered warning so it is not repeated; undelivered ones retry."""
        if not isinstance(username, str) or not ACCOUNT_NAME.fullmatch(username) or not thresholds:
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT warned FROM usage WHERE day=? AND username=?", (day, username)).fetchone()
            if row:
                warned = set(json.loads(row["warned"])) | {int(t) for t in thresholds}
                self.db.execute("UPDATE usage SET warned=? WHERE day=? AND username=?",
                                (json.dumps(sorted(warned)), day, username))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def grant(self, policy, username, minutes, now):
        if username not in children(policy) or type(minutes) is not int or not 1 <= minutes <= 1440:
            raise ValueError("Choose a child and 1 to 1440 extra minutes.")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            day = self.day(policy, now)
            self.db.execute("INSERT OR IGNORE INTO usage(day, username) VALUES (?, ?)", (day, username))
            self.db.execute("UPDATE usage SET bonus_seconds=bonus_seconds+?, warned='[]' WHERE day=? AND username=?",
                            (minutes * 60, day, username))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def close(self):
        self.db.close()


STATUS_MAX_AGE = 20


def read_status(path=STATE_DIR / "status.json", now=None):
    try:
        status = json.loads(Path(path).read_text())
        age = (datetime.now().timestamp() if now is None else now) - status["updated_at"]
        status["available"] = 0 <= age <= STATUS_MAX_AGE and status.get("enforcing") is True
        return status
    except (OSError, ValueError, KeyError, TypeError):
        return {"available": False, "children": {}}


def read_history(status):
    """The published 7-day history ({"days": [...], "children": {name: [...]}})
    from a read_status() result, or None if this timer does not publish one.
    It is the last published copy; check status["available"] for freshness."""
    history = status.get("history") if isinstance(status, dict) else None
    if (not isinstance(history, dict) or not isinstance(history.get("days"), list)
            or not isinstance(history.get("children"), dict)):
        return None
    return history


def describe(child):
    """One short line for a child's published status, e.g. for the launcher."""
    reason = child.get("reason")
    bedtime = child.get("bedtime") or {}
    if reason == BEDTIME or child.get("in_bedtime"):
        return f"Bedtime until {bedtime.get('end', 'morning')}"
    if reason == NO_TIME_LEFT:
        return "No time left today"
    text = f"{(child.get('remaining_seconds', 0) + 59) // 60} min left today"
    if bedtime:
        text += f" · bedtime {bedtime.get('start')}–{bedtime.get('end')}"
    return text


TIMER_DOWN_MESSAGE = "The playtime timer is not running, so kids can't sign in right now. Ask a parent."


def login_decision(username, status, now):
    """(allowed, message) for a child's login attempt; the caller decides who
    is a child (adults never reach this).

    A child is refused unless the timer's published status is fresh and
    enforcing, tracks that child, has allowance left and it is not bedtime.
    Bedtime is re-checked at `now` because the status may be up to 20 s old.
    """
    try:
        if not status.get("available"):
            return False, TIMER_DOWN_MESSAGE
        child = status["children"][username]
        if username in (status.get("untimed") or ()) or not isinstance(child, dict):
            return False, TIMER_DOWN_MESSAGE
        remaining = child.get("allowance_remaining_seconds", child["remaining_seconds"])
        if type(remaining) is not int:
            return False, TIMER_DOWN_MESSAGE
        if remaining <= 0 or child.get("reason") == NO_TIME_LEFT:
            return False, "No playtime left today. Ask a parent if you need extra time."
        bedtime = child.get("bedtime")
        if bedtime and bedtime_state(bedtime, status["timezone"], now)["inside"]:
            return False, f"It's bedtime. Playtime starts again at {bedtime['end']}."
        return True, ""
    except (KeyError, TypeError, ValueError, AttributeError):
        return False, TIMER_DOWN_MESSAGE
