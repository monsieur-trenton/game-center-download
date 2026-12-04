"""Which controller is player 1, in each emulator's own numbering.

Just before a game starts, Game Room records the connected controllers with the
preferred or explicitly assigned player first. Emulator launchers run as separate processes
and read that record. Button numbers come from SDL's map of each controller
model, the same map Steam, Moonlight and the emulators use.
"""
import os
from pathlib import Path
import re
import time

from .storage import load_json_or_default, save_json

RECORD = Path.home() / ".config/game-room/players.json"
SYS_INPUT = Path("/sys/class/input")
UDEV_DATA = Path("/run/udev/data")
EVENT = re.compile(r"/dev/input/event(\d+)")


def fields(mapping):
    """SDL map "guid,name,a:b0,..." → {"a": "b0", ...}."""
    result = {}
    for part in (mapping or "").split(",")[2:]:
        key, separator, value = part.partition(":")
        if separator and key not in result:
            result[key] = value
    return result


def describe(device):
    return {"name": device.name, "guid": device.guid, "path": device.path, "mapping": device.mapping,
            "vendor": device.vendor, "product": device.product, "joystick_link": device.joystick_link}


def assignment_key(device):
    return (device.guid, device.joystick_link) if device.joystick_link else device.instance


def primary_preference():
    data = load_json_or_default(Path.home() / ".config/game-room/primary-controller.json", {})
    return data if isinstance(data, dict) else {}


def preferred(devices, preference):
    """Match the receiver's stable joystick symlink even when its event number changes."""
    name = preference.get("by_id")
    if not isinstance(name, str) or Path(name).name != name or not name.endswith("-event-joystick"):
        return None
    path = Path("/dev/input/by-id") / name
    if path.is_symlink():
        target = str(path.resolve())
        return next((d for d in devices if d.path == target and d.guid == preference.get("guid")), None)
    return None


def player_order(devices, last, preference, assignments):
    primary = preferred(devices, preference)
    ordered = sorted(devices, key=lambda device: (device != primary, device != last))
    for slot in (1, 2):
        assigned = next((d for d in ordered if assignment_key(d) == assignments.get(slot)), None)
        if assigned:
            ordered.remove(assigned)
            ordered.insert(slot - 1, assigned)
    return ordered


def remember(devices, first, path=RECORD):
    """Publish the chosen player order for the game launchers."""
    ordered = ([first] if first in devices else []) + [device for device in devices if device != first]
    save_json(path, {"time": time.time(), "players": [describe(device) for device in ordered]})


def _ids(event, sys_input):
    try:
        ids = sys_input / event / "device/id"
        return int((ids / "vendor").read_text(), 16), int((ids / "product").read_text(), 16)
    except (OSError, ValueError):
        return None


def players(path=RECORD, sys_input=SYS_INPUT, udev_data=UDEV_DATA):
    """Resolve launch-time player order against the currently connected gamepads."""
    if os.environ.get("XRDP_SESSION") == "1":
        return []
    data = load_json_or_default(path, {})
    connected = joysticks(sys_input, udev_data)
    links = {}
    for event in connected:
        link = joystick_link(event, sys_input, udev_data)
        if link:
            links.setdefault(link, []).append(event)
    result = []
    recorded = data.get("players") if isinstance(data, dict) else None
    for player in recorded if isinstance(recorded, list) else []:
        if not isinstance(player, dict):
            continue
        event, link = player.get("path"), player.get("joystick_link")
        if link:
            matches = links.get(link, []) if isinstance(link, str) else []
            if len(matches) != 1:
                continue
            event = matches[0]
        if not isinstance(event, str) or event not in connected:
            continue
        if _ids(Path(event).name, sys_input) == (player.get("vendor"), player.get("product")):
            result.append(dict(player, path=event))
    return result


def _udev_lines(node, udev_data):
    try:
        number = (node / "dev").read_text().strip()
        return (udev_data / ("c" + number)).read_text().splitlines()
    except OSError:
        return []


def joystick_link(path, sys_input=SYS_INPUT, udev_data=UDEV_DATA):
    """Use a serialized receiver's udev ID, or the USB port for pads without serials."""
    if not EVENT.fullmatch(path):
        return ""
    lines = _udev_lines(sys_input / Path(path).name, udev_data)
    if "E:ID_INPUT_JOYSTICK=1" not in lines:
        return ""
    links = sorted(line.removeprefix("S:input/") for line in lines
                   if line.startswith("S:input/") and line.endswith("-event-joystick"))
    if any(line.startswith("E:ID_SERIAL_SHORT=") and line.split("=", 1)[1] for line in lines):
        receiver = next((link for link in links if link.startswith("by-id/")), None)
        if receiver:
            return receiver
    return next((link for link in links if link.startswith("by-path/")), "")


def joysticks(sys_input=SYS_INPUT, udev_data=UDEV_DATA):
    """Every gamepad event device as {path: sysfs location}."""
    found = {}
    for node in sys_input.glob("event*"):
        if "E:ID_INPUT_JOYSTICK=1" in _udev_lines(node, udev_data):
            found["/dev/input/" + node.name] = os.path.realpath(node)
    return found


def udev_index(path, sys_input=SYS_INPUT, udev_data=UDEV_DATA):
    """RetroArch's udev driver numbers pads in udev's order: sorted by sysfs path."""
    pads = joysticks(sys_input, udev_data)
    order = sorted(pads, key=lambda p: pads[p])
    return order.index(path) if path in order else None


def sdl_index(path, sys_input=SYS_INPUT, udev_data=UDEV_DATA):
    """SDL inside a Flatpak scans /dev/input itself and numbers pads by event number."""
    order = sorted(joysticks(sys_input, udev_data), key=lambda p: int(EVENT.fullmatch(p)[1]))
    return order.index(path) if path in order else None


def same_name_index(player, everyone):
    """Dolphin tells identical controllers apart as SDL/0/<name>, SDL/1/<name> in event order."""
    twins = sorted((p["path"] for p in everyone if p.get("name") == player["name"]),
                   key=lambda p: int(EVENT.fullmatch(p)[1]))
    return twins.index(player["path"]) if player["path"] in twins else 0


# RetroPad control ← SDL control. Bottom-B cores put RetroPad B on the bottom face.
_RETRO = {"up": "dpup", "down": "dpdown", "left": "dpleft", "right": "dpright",
          "start": "start", "select": "back", "l": "leftshoulder", "r": "rightshoulder"}
_HAT = {"1": "up", "2": "right", "4": "down", "8": "left"}


def _retro_value(sdl):
    """("btn", "7") / ("btn", "h0up") / ("axis", "+2"), or None for unusable values."""
    button = re.fullmatch(r"b(\d+)", sdl or "")
    if button:
        return "btn", button[1]
    hat = re.fullmatch(r"h(\d+)\.([1248])", sdl or "")
    if hat:
        return "btn", f"h{hat[1]}{_HAT[hat[2]]}"
    axis = re.fullmatch(r"([+-]?)a(\d+)", sdl or "")
    if axis:
        return "axis", (axis[1] or "+") + axis[2]
    return None


def retroarch_binds(player, number, core, index, bottom_b_cores):
    """RetroArch settings giving this controller the same layout the Logitech has always had."""
    sdl = fields(player.get("mapping"))
    if not {"a", "b", "start"} <= set(sdl):
        return {}
    wanted = dict(_RETRO)
    wanted.update({"a": "b", "b": "a"} if core in bottom_b_cores else {"a": "a", "b": "b"})
    wanted.update({"x": "x", "y": "y"} if core == "flycast" else {"x": "y", "y": "x"})
    if core in ("mupen64plus_next", "flycast"):
        wanted["l2"] = "lefttrigger"
    if core == "flycast":
        wanted["r2"] = "righttrigger"
    prefix = f"input_player{number}_"
    values = {prefix + "joypad_index": str(index)}
    for control, source in wanted.items():
        found = _retro_value(sdl.get(source))
        # Clear the other kind so an old button number can't double up with an axis.
        values[prefix + control + "_btn"] = found[1] if found and found[0] == "btn" else "nul"
        values[prefix + control + "_axis"] = found[1] if found and found[0] == "axis" else "nul"
    sticks = [("l", "leftx", "lefty")] if core in ("mupen64plus_next", "flycast") else []
    if core == "mupen64plus_next":
        sticks.append(("r", "rightx", "righty"))
    for stick, x, y in sticks:
        for axis, source in (("x", x), ("y", y)):
            found = re.fullmatch(r"a(\d+)", sdl.get(source, ""))
            values[f"{prefix}{stick}_{axis}_plus_axis"] = "+" + found[1] if found else "nul"
            values[f"{prefix}{stick}_{axis}_minus_axis"] = "-" + found[1] if found else "nul"
    return values


def retroarch_players(core, bottom_b_cores, path=RECORD, sys_input=SYS_INPUT, udev_data=UDEV_DATA):
    """Settings for players 1 and 2, or {} when no controller was recorded."""
    values = {}
    for number, player in enumerate(players(path, sys_input, udev_data)[:2], 1):
        index = udev_index(player["path"], sys_input, udev_data)
        if index is not None:
            values.update(retroarch_binds(player, number, core, index, bottom_b_cores))
    return values
