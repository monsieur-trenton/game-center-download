"""Reconnect to the same live host process that an actual viewer observed."""
import json
import os
from pathlib import Path
import re
import subprocess

from . import heroic, settings, stream_client
from .storage import load_json, save_json
from .display import display_lock_name

ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError)
PROBE = """
import json, os, sys
from pathlib import Path
keys = json.loads(sys.argv[1])
executables = json.loads(sys.argv[3])
workspace = Path('/run/user') / str(os.getuid()) / 'game-room-stream/ready.json'
private = json.loads(workspace.read_text()) if workspace.exists() and any(k.startswith('stream:') for k in keys) else {}
found = []
candidates = [Path('/proc') / sys.argv[2]] if sys.argv[2] else Path('/proc').glob('[0-9]*')
launchers = {'com.mojang.Minecraft':'minecraft', 'com.modrinth.ModrinthApp':'modrinth', 'com.overwolf.curseforge':'curseforge'}
for proc in candidates:
    try:
        if proc.stat().st_uid != os.getuid():
            continue
        env = dict(v.split(b'=', 1) for v in (proc / 'environ').read_bytes().split(b'\\0') if b'=' in v)
        key = 'steam:' + env.get(b'SteamAppId', b'').decode('ascii', 'ignore')
        if key in keys:
            args = (proc / 'cmdline').read_bytes().split(b'\\0')
            names = [os.fsdecode(arg).replace(chr(92), '/').rsplit('/', 1)[-1].casefold() for arg in args[:2]]
            expected = executables.get(key)
            if not expected or not (names[0] == expected or
                    (names[0] in ('wine', 'wine64', 'wine-preloader', 'wine64-preloader') and expected in names[1:])):
                continue
        else:
            if not private or (proc / 'comm').read_text().strip() != 'java':
                continue
            if env.get(b'DISPLAY', b'').decode() != private['display'] or env.get(b'PULSE_SERVER', b'').decode() != private['pulse_server']:
                continue
            args = (proc / 'cmdline').read_bytes().split(b'\\0')
            if not any(x in args for x in (b'net.minecraft.client.main.Main', b'net.fabricmc.loader.impl.launch.knot.KnotClient',
                                            b'cpw.mods.bootstraplauncher.BootstrapLauncher', b'cpw.mods.modlauncher.Launcher',
                                            b'net.neoforged.fml.startup.Client', b'--gameDir')):
                continue
            app = env.get(b'FLATPAK_ID', b'').decode()
            if app not in launchers:
                import configparser
                metadata = configparser.ConfigParser(interpolation=None)
                metadata.read(proc / 'root/.flatpak-info')
                app = metadata.get('Application', 'name', fallback='')
            key = 'stream:' + launchers.get(app, '')
            if key not in keys:
                continue
        start = int((proc/'stat').read_text().rsplit(')',1)[1].split()[19])
        found.append([key, int(proc.name), start])
    except (OSError, ValueError, IndexError):
        continue
boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
print(json.dumps([[k,p,s,boot] for k,p,s in sorted(found, key=lambda row:row[2])]))
"""


def path():
    return Path.home() / ".config/game-room" / ("resume-" + display_lock_name(os.environ.get("DISPLAY", "")) + ".json")


def steam_catalog():
    return settings.load_personal("steam-games.json", {"games": []})["games"]


def allowed(key):
    if not isinstance(key, str):
        return False
    if (key.startswith("stream:") and heroic.valid(key[7:])) or key in {"stream:" + name for name in stream_client.APPS}:
        return True
    if not re.fullmatch(r"steam:[1-9][0-9]*", key):
        return False
    return any(key == "steam:" + g["appid"] for g in steam_catalog())


def sessions(keys, pid=None):
    if not keys or not all(allowed(key) for key in keys):
        return []
    config = load_json(stream_client.CONFIG, {})
    if len(keys) == 1 and keys[0].startswith("stream:gog-"):
        live = json.loads(heroic.call(config, "status", keys[0][11:]))
        if not live or (pid and live["pid"] != pid):
            return []
        return [[keys[0], live["pid"], int(live["start"]), live["boot"]]]
    executables = {"steam:" + g["appid"]: g["windows_executable"].casefold() for g in steam_catalog()
                   if g.get("windows_executable") and "steam:" + g["appid"] in keys}
    rows = json.loads(stream_client.remote(config, "/usr/bin/python3", "-c", PROBE, json.dumps(keys),
                                           str(pid) if pid else "", json.dumps(executables), timeout=5))
    return [r for r in rows if isinstance(r, list) and len(r) == 4 and r[0] in keys
            and type(r[1]) is int and type(r[2]) is int and isinstance(r[3], str)]


def remember(keys):
    try:
        rows = sessions(keys)
        if rows and len({r[0] for r in rows}) == 1:
            save_json(path(), rows[0])
            return True
    except ERRORS:
        pass
    return False


def verified(key=None):
    record = load_json(path(), None)
    if not isinstance(record, list) or len(record) != 4 or not allowed(record[0]) or (key and record[0] != key):
        return None
    if type(record[1]) is not int or record[1] <= 0:
        return None
    return record[0] if record in sessions([record[0]], record[1]) else None
