"""Read Steam's SDL hardware layout; never read or edit per-game Steam actions."""
import os
from pathlib import Path
import re
import uuid

from .storage import load_json, save_json


def read_layouts(path):
    """Extract only SDL_GamepadBind, including Steam's multiline VDF value."""
    if path.stat().st_uid != os.getuid() or path.stat().st_size > 8 * 1024 * 1024:
        return []
    value, capturing, escaped = [], False, False
    with path.open() as stream:
        for line in stream:
            if not capturing:
                match = re.match(r'\s*"SDL_GamepadBind"\s*"', line)
                if not match:
                    continue
                line, capturing = line[match.end():], True
            for char in line:
                if escaped:
                    value.append({"n": "\n", "t": "\t"}.get(char, char))
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    return "".join(value).splitlines()
                else:
                    value.append(char)
                if len(value) > 65536:
                    return []
    return []


def guid_matches(steam_guid, device_guid):
    if not all(re.fullmatch(r"[0-9a-fA-F]{32}", guid) for guid in (steam_guid, device_guid)):
        return False
    steam_guid, device_guid = steam_guid.lower(), device_guid.lower()
    # SDL added a mapping CRC in bytes 2-3. Older Steam exports omit that CRC;
    # keep bus, vendor, product and version exact, including USB vs Bluetooth.
    return steam_guid == device_guid or (steam_guid[4:8] == "0000" and
           steam_guid == device_guid[:4] + "0000" + device_guid[8:])


def navigation_layout(record, device):
    parts = record.strip().split(",")
    if len(parts) < 3 or not guid_matches(parts[0], device.guid):
        return None
    fields = {}
    for part in parts[2:]:
        if not part:
            continue
        key, separator, value = part.partition(":")
        if not separator or key in fields:
            return None
        fields[key] = value
    if fields.get("platform", "Linux") != "Linux":
        return None
    bindings = {}
    for action, key in {"up": "dpup", "down": "dpdown", "left": "dpleft", "right": "dpright",
                        "select": "a", "back": "b", "menu": "start"}.items():
        value = fields.get(key, "")
        button = re.fullmatch(r"b(\d+)", value)
        hat = re.fullmatch(r"h(\d+)\.([1248])", value)
        axis = re.fullmatch(r"([+-])a(\d+)", value)
        if button and int(button[1]) < device.buttons:
            bindings[action] = ["button", int(button[1]), 1]
        elif hat and action in ("up", "down", "left", "right") and int(hat[1]) < device.hats:
            bindings[action] = ["hat", int(hat[1]), int(hat[2])]
        elif axis and action in ("up", "down", "left", "right") and int(axis[2]) < device.axes:
            bindings[action] = ["axis", int(axis[2]), 1 if axis[1] == "+" else -1]
        else:
            return None  # Unsupported layouts keep the existing visual calibration.
    if len({tuple(binding) for binding in bindings.values()}) != len(bindings):
        return None
    return {"name": parts[1], "steam_guid": parts[0], "bindings": bindings}


def find_layout(device, home=None):
    home = Path(home) if home else Path.home()
    seen = set()
    for relative in (".steam/steam/config/config.vdf", ".steam/debian-installation/config/config.vdf",
                     ".local/share/Steam/config/config.vdf",
                     ".var/app/com.valvesoftware.Steam/.local/share/Steam/config/config.vdf"):
        path = home / relative
        try:
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            for record in read_layouts(path):
                layout = navigation_layout(record, device)
                if layout:
                    return dict(layout, source_file=str(path))
        except (OSError, UnicodeError):
            continue
    return None


def save_layout(base, device, layout):
    path = base / "controllers.json"
    mappings = load_json(path, {})
    if mappings.get(device.guid) != layout["bindings"]:
        save_json(base / f"controllers-before-steam-{uuid.uuid4().hex[:10]}.json", mappings)
        mappings[device.guid] = layout["bindings"]
        save_json(path, mappings)
    sources = load_json(base / "controller-layout-sources.json", {})
    sources[device.guid] = dict({"source": "Steam SDL hardware layout"}, **layout)
    save_json(base / "controller-layout-sources.json", sources)
    return mappings
