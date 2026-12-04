"""Read the launch profile without preparing or writing emulator configuration."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from . import local_games, pads
from .settings import server_name
from .steam_layout import guid_matches, read_layouts
from .stream_controls import profile_text

PAD = ("B", "Y", "Select", "Start", "Up", "Down", "Left", "Right", "A", "X", "L", "R", "L2", "R2", "L3", "R3")
CORE = {"fceumm": "FCEUmm", "snes9x": "Snes9x", "mgba": "mGBA", "gambatte": "Gambatte",
        "mednafen_pce_fast": "Beetle PCE Fast", "flycast": "Flycast", "mupen64plus_next": "Mupen64Plus-Next",
        "genesis_plus_gx": "Genesis Plus GX"}
PHYSICAL = {"a": "Bottom face", "b": "Right face", "x": "Left face", "y": "Top face",
            "start": "Start", "back": "Back / Select", "dpup": "D-pad up", "dpdown": "D-pad down",
            "dpleft": "D-pad left", "dpright": "D-pad right"}


def cfg(path):
    if not path.is_file():
        return {}
    text = path.read_text()
    if re.search(r"^\s*#include\b", text, re.M):
        raise ValueError("Profile includes another file. Verify these controls in the emulator.")
    return dict(re.findall(r'^\s*(\w+)\s*=\s*"([^"]*)"\s*$', text, re.M))


def hardware(home, device):
    if not device:
        return {}
    path = home / ".steam/steam/config/config.vdf"
    for record in read_layouts(path) if path.is_file() else []:
        parts = record.split(",")
        if not guid_matches(parts[0], device.guid):
            continue
        bindings = dict(item.split(":", 1) for item in parts[2:] if ":" in item)
        if bindings.get("platform", "Linux") != "Linux":
            continue
        return {bindings[key]: label for key, label in PHYSICAL.items() if key in bindings}
    bindings = pads.fields(getattr(device, "mapping", ""))  # SDL's own map of this controller model.
    return {bindings[key]: label for key, label in PHYSICAL.items() if key in bindings}


def retro_profile(name, home, device=None):
    folder = home / ".local/share/game-room/local-data" / name
    if name.startswith(local_games.DREAMCAST_PREFIX):
        relative = name.removeprefix(local_games.DREAMCAST_PREFIX)
        core = "flycast"
        folder = home / ".local/share/game-room/local-data" / local_games.dreamcast_storage_key(relative)
    elif name.startswith(local_games.CHAMPION_PREFIX):
        relative = str(local_games.CHAMPION_DIRECTORY / name.removeprefix(local_games.CHAMPION_PREFIX))
        core = "mednafen_pce_fast"
    else:
        relative, core = local_games.ROM_GAMES[name]
    settings = cfg(folder / "retroarch.cfg")
    initial = not settings
    if initial:
        settings = local_games.pad_defaults(core)
    settings.update(cfg(local_games.PERFORMANCE_CONFIG))
    settings.update(cfg(folder / "game-room-menu.cfg"))
    if getattr(device, "mapping", ""):
        # The controller showing this guide is the one that will be player 1.
        settings.update(pads.retroarch_binds(pads.describe(device), 1, core, 0, local_games.BOTTOM_B_CORES))
    default = home / ".var/app/org.libretro.RetroArch/config/retroarch/config"
    def directory(key, fallback):
        value = settings.get(key, "default")
        if value in ("", "default"):
            return fallback
        return home / value[2:] if value.startswith("~/") else Path(value)
    core_name = CORE[core]
    layers = [core_name, Path(relative).parent.name, Path(relative).stem]
    if settings.get("auto_overrides_enable", "true") == "true":
        base = directory("rgui_config_directory", default) / core_name
        for layer in layers:
            settings.update(cfg(base / (layer + ".cfg")))
    remap = {}
    if settings.get("auto_remaps_enable", "true") == "true":
        base = directory("input_remapping_directory", default / "remaps") / core_name
        for layer in reversed(layers):
            path = base / (layer + ".rmp")
            if path.exists():
                remap = cfg(path)
                break
    return core, initial, settings, remap


def retro(name, home, device):
    core, initial, settings, remap = retro_profile(name, home, device)
    positions = hardware(home, device)
    def physical(value):
        raw = "b" + value if value.isdecimal() else value
        for direction, bit in (("up", 1), ("right", 2), ("down", 4), ("left", 8)):
            if value == "h0" + direction:
                raw = f"h0.{bit}"
        return positions.get(raw, "input " + value + " (unverified)")
    result = ["Initial profile for the first launch."] if initial else []
    for button in ("up", "down", "left", "right", "a", "b", "x", "y", "start"):
        if core == "fceumm" and button in ("x", "y"):
            continue
        raw = settings.get("input_player1_" + button + "_btn", "unknown")
        index = remap.get("input_player1_btn_" + button, str(PAD.index(button.title() if len(button) > 1 else button.upper())))
        target = PAD[int(index)] if index.isdecimal() and int(index) < len(PAD) else "unmapped"
        result.append(physical(raw) + " → " + target)
    if name == "super-mario-bros-3":
        result.append("NES A jumps. B runs or uses a power-up. Start pauses.")
    elif name == "super-mario-world":
        result.append("SNES B jumps. A spin-jumps. Y runs or carries. Start pauses.")
    combo = settings.get("input_menu_toggle_gamepad_combo")
    result.append("Hold Start for two seconds for the quick menu (10 on the Logitech). Save, go Back and choose Quit."
                  if combo == "7" else f"Menu shortcut {combo or 'unknown'} · verify in RetroArch. Save before Quit.")
    return result


def ini(paths):
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True, delimiters=("=",))
    parser.optionxform = str
    parser.read(paths)
    return parser


def dolphin(image, home, device):
    user = home / ".local/share/game-room/gamecube/User"
    pad = ini([user / "Config/GCPadNew.ini"])
    from .gamecube import disc_header
    header = disc_header(image, 8)
    if not re.fullmatch(rb"[A-Z0-9]{6}", header[:6]) or len(header) < 8:
        return ["Disc-specific controls unverified for this image format. Check Dolphin’s game properties."]
    game = header[:6].decode()
    bundled = home / ".local/share/flatpak/app/org.DolphinEmu.dolphin-emu/current/active/files/share/dolphin-emu/Sys"
    variants = (game[:1], game[:3], game, game + "r" + str(header[7]))
    overrides = ini([root / "GameSettings" / (stem + ".ini") for root in (bundled, user) for stem in variants])
    profile = overrides.get("Controls", "PadProfile1", fallback="")
    section = "GCPad1"
    if profile:
        if not re.fullmatch(r"[\w .-]+", profile):
            raise ValueError("Unsupported Dolphin controller profile.")
        pad = ini([user / "Config/Profiles/GCPad" / (profile + ".ini")])
        section = "Profile"
    if not pad.has_section(section):
        return ["Dolphin controller profile unavailable."]
    labels = {"Button S": "Bottom face", "Button E": "Right face", "Button W": "Left face",
              "Button N": "Top face", "Left Y+": "Left stick up", "Right Y+": "Right stick up",
              "Start": "Start", "Shoulder R": "Right shoulder"}
    rows = []
    for key in ("Main Stick/Up", "C-Stick/Up", "Buttons/A", "Buttons/B", "Buttons/X", "Buttons/Y", "Buttons/Z", "Buttons/Start"):
        raw = pad.get(section, key, fallback="unassigned").strip("`")
        rows.append(labels.get(raw, raw + " (unverified)") + " → " + key.split("/")[-1 if key.startswith("Buttons") else 0])
    target = pad.get(section, "Device", fallback="unknown")
    if not device or not target.endswith("/" + device.name):
        rows.insert(0, "Port 1 device unverified · " + target)
    exit_key = ini([user / "Config/Hotkeys.ini"]).get("Hotkeys", "General/Exit", fallback="unverified")
    rows.append("Save in the game. " + ("Hold Select (9 on the Logitech) for two seconds to return." if exit_key == "hold(`Back`, 2)"
                                         else "Dolphin exit binding · " + exit_key))
    return rows


def streamed(home, host_keys=None):
    directory = home / ".config/game-room/stream-controls"
    def profile(mode, name):
        path = directory / (name + ".gamecontroller.xml")
        xml = path.read_text() if path.exists() else profile_text(mode)
        return ET.fromstring(xml).find("./sets/set")
    minecraft, menus = profile(2, "minecraft"), profile(1, "menus")
    def slots(item, query):
        return [(s.findtext("mode"), s.findtext("code")) for s in item.findall(query + "/slots/slot")]
    def action(item, query):
        values = slots(item, query)
        names = {("keyboard", "0x20"): "Space", ("keyboard", "0x45"): "E",
                 ("keyboard", "0x1000000"): "Esc / pause", ("keyboard", "0x5a"): "Z",
                 ("mousebutton", "1"): "left click"}
        for code, key in (("0x20", "space"), ("0x45", "e"), ("0x5a", "z")):
            actions = [action for action, binding in (host_keys or {}).items() if binding == "key.keyboard." + key]
            if actions:
                names["keyboard", code] += " / " + ", ".join(actions)
        return " + ".join(names.get(pair, " ".join(pair)) for pair in values) or "unassigned"
    rows = ["Menu bottom face → " + action(menus, "button[@index='1']")]
    for index, label in ((1, "Bottom face"), (2, "Right face"), (3, "Left face"), (7, "Start"), (9, "Right stick press")):
        rows.append(label + " → " + action(minecraft, f"button[@index='{index}']"))
    directions = [1, 3, 5, 7]
    move = [slots(minecraft, f"stick[@index='1']/stickbutton[@index='{i}']") for i in directions]
    look = [slots(minecraft, f"stick[@index='2']/stickbutton[@index='{i}']") for i in directions]
    rows.append("Left stick → WASD" if move == [[("keyboard", hex(k))] for k in (87, 68, 83, 65)] else "Left stick movement unverified")
    rows.append("Right stick → look" if look == [[("mousemovement", str(k))] for k in (1, 4, 2, 3)] else "Right stick look unverified")
    recovery = slots(minecraft, "button[@index='5']")
    rows.append("Save and quit the world. " + ("Hold Back / Select for 1.5 seconds to disconnect."
                if recovery == [("hold", "1500")] + [("keyboard", hex(k)) for k in (0x1000021, 0x1000023, 0x1000020, 0x51)]
                else "Stream return shortcut unverified."))
    return rows


def loconautics_keys():
    from . import stream_client
    code = """import json
from pathlib import Path
path = Path.home() / 'Documents/curseforge/minecraft/Instances/Loconautics/options.txt'
wanted = {'jump','inventory','attack','use','forward','back','left','right','sneak'}
keys = {}
for line in path.read_text().splitlines():
    key, _, value = line.partition(':')
    if key.startswith('key_key.') and key[8:] in wanted:
        keys[key[8:]] = value
print(json.dumps(keys))
"""
    return json.loads(stream_client.remote(stream_client.load_json(stream_client.CONFIG, {}),
                                           "/usr/bin/python3", "-c", code, timeout=4))


def guide(key, entry, device, home=None):
    home = home or Path.home()
    kind, name = key.split(":", 1)
    bus = {"0300": "USB", "0500": "Bluetooth"}.get(device.guid[:4], "Unknown connection") if device else ""
    heading = f"{bus} · {device.name} · physical inputs unverified" if device else "Controller unverified · no active device identified"
    if kind == "steam" or key == "stream:steam":
        rows = [f"Steam Input manages movement, actions and pause. Save and quit on {server_name()} to return."]
    elif kind == "stream" and name.startswith("gog-"):
        from . import heroic
        profiles = {heroic.SANDS: heroic.GUIDE, heroic.TWO_THRONES: heroic.THRONES_GUIDE}
        rows = list(profiles.get(name, ["Menu pointer and click available. Game-specific controller layout unverified."]))
    elif kind == "stream":
        rows = streamed(home)
        if os.environ.get("XRDP_SESSION") == "1":
            heading = "RDP uses keyboard and mouse · TV controller profile shown"
        else:
            from .storage import load_json
            if not device or device.guid not in load_json(home / ".config/game-room/controllers.json", {}):
                heading += " · stream mapper requires a calibrated device"
    elif kind == "gamecube":
        rows = dolphin(Path(entry.argv[-1]), home, device)
    elif kind == "local" and (name in local_games.ROM_GAMES or name.startswith((local_games.DREAMCAST_PREFIX, local_games.CHAMPION_PREFIX))):
        rows = retro(name, home, device)
    elif kind == "ps2":
        settings = ini([home / ".local/share/game-room/ps2/PCSX2/inis/PCSX2.ini"])
        pause = settings.get("Hotkeys", "OpenPauseMenu", fallback="unverified")
        rows = ["Per-disc bindings unverified.",
                ("Pause menu · Select + Start together (9 + 10 on the Logitech)"
                 if pause == "SDL-0/Back & SDL-0/Start" else "Pause menu · " + pause),
                "Save in the game. Choose Close Game in the pause menu."]
    else:
        rows = ["Game-specific mapping unverified. Open Controls in the game’s settings. Save and quit from its menu."]
    return heading, rows
