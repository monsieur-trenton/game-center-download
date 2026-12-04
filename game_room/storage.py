import configparser
from datetime import datetime
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


def private_dir(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"Private directory must not be a symbolic link: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_uid != os.getuid():
        raise PermissionError(f"Private directory belongs to another user: {path}")
    path.chmod(0o700)
    return path


def save_json(path, data):
    path = Path(path)
    private_dir(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def wait_lock(fd, seconds=15.0, message="Another Game Room task is still using this game. Try again in a moment."):
    """Take an exclusive flock, waiting briefly for a just-closed game or backup."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise BlockingIOError(message) from None
            time.sleep(0.2)


def quarantine(path):
    """Move an unreadable private file aside so the next write starts fresh."""
    path = Path(path)
    target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%dT%H%M%S')}")
    try:
        os.replace(path, target)
    except FileNotFoundError:
        return None
    return target


def load_json_or_default(path, default):
    """Like load_json, but quarantine a corrupt file instead of failing startup."""
    try:
        return load_json(path, default)
    except ValueError:
        quarantine(path)
        return default


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def load_backup_status(path):
    """Read the optional status shared by the backup jobs and Diagnostics."""
    record = load_json(path, {})
    if record == {}:
        return record
    stamp = record.get("time") if isinstance(record, dict) else None
    if type(stamp) not in (int, float):
        raise ValueError("Invalid backup timestamp")
    try:
        datetime.fromtimestamp(stamp)
    except (OverflowError, OSError) as error:
        raise ValueError("Invalid backup timestamp") from error
    return record


def retarget_ini(path, section, pattern, replacement):
    """Rewrite matching text in one section's values only (e.g. which controller a
    binding names). Comments, order and every other setting are kept byte for byte."""
    import re
    text = path.read_text()
    lines = text.splitlines(keepends=True)
    inside = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("["):
            inside = line.strip() == f"[{section}]"
        elif inside and "=" in line:
            key, separator, value = line.partition("=")
            lines[i] = key + separator + re.sub(pattern, replacement, value)
    new = "".join(lines)
    if new == text:
        return False
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".pending-", delete=False) as output:
        output.write(new)
    os.chmod(output.name, path.stat().st_mode & 0o777)
    os.replace(output.name, path)
    return True


def ensure_ini_default(path, section, key, value):
    """Add one setting to an existing INI only if it is absent. Everything else,
    including the user's own choice for this key, is kept byte for byte."""
    text = path.read_text()
    lines = text.splitlines(keepends=True)
    header = f"[{section}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
        if any(line.split("=", 1)[0].strip() == key for line in lines[start + 1:end] if "=" in line):
            return False
        lines.insert(start + 1, f"{key} = {value}\n")
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += ["\n", header + "\n", f"{key} = {value}\n"]
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".pending-", delete=False) as output:
        output.write("".join(lines))
    os.chmod(output.name, path.stat().st_mode & 0o777)
    os.replace(output.name, path)
    return True


def create_ini(path, sections):
    """Seed a private INI file once and preserve any existing settings."""
    if path.exists():
        return
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    config.read_dict(sections)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".pending-") as output:
        config.write(output)
        output.flush()
        try:
            os.link(output.name, path)
        except FileExistsError:
            pass
