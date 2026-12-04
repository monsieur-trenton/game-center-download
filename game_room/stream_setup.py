"""game-room setup-streaming: stream Steam games from a more powerful PC on your network.

    game-room setup-streaming HOST [--user ACCOUNT] [--name "Game PC"]
    game-room setup-streaming --check          is it still reachable, with Steam?
    game-room setup-streaming --refresh-games  update the Steam shelf from the PC
    game-room setup-streaming --remove         turn streaming off (the PC is not touched)

Run it in a terminal on this computer. The first time, it asks once for the PC
account's password to put Game Room's own SSH key on the PC; after that Game Room
reaches the PC without a password and only ever runs its own small status and
start-Steam scripts there. Both computers need Steam, signed in to the same account.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time

from . import settings
from .storage import load_json, private_dir, save_json

ALIAS = "game-room-pc"   # The name Game Room's own SSH config gives the streaming PC.
HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}")  # A name, IPv4 or IPv6 address.
ACCOUNT = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")
# Steam's own runtimes and redistributables, never shown as games.
NOT_GAMES = re.compile(r"^(Proton|Steam Linux Runtime|Steamworks Common Redistributables|Steam Runtime)\b")

# Runs on the streaming PC with its own python3: lists installed Steam games only.
# Reads Steam's library manifests; never reads sign-in data or starts anything.
INVENTORY = r"""
import json, os, re, socket
from pathlib import Path
home = Path.home()
roots = [home / '.var/app/com.valvesoftware.Steam/.local/share/Steam', home / '.local/share/Steam',
         home / '.steam/steam', home / '.steam/debian-installation']
def values(text, key):
    return re.findall(r'"' + key + r'"\s+"([^"]*)"', text)
libraries, flatpak = [], (roots[0] / 'steamapps').is_dir()
for root in roots:
    folders = root / 'steamapps/libraryfolders.vdf'
    candidates = [root / 'steamapps']
    if folders.is_file():
        candidates += [Path(p) / 'steamapps' for p in values(folders.read_text(errors='replace'), 'path')]
    for folder in candidates:
        if folder.is_dir() and folder.resolve() not in libraries:
            libraries.append(folder.resolve())
games = {}
for folder in libraries:
    for manifest in folder.glob('appmanifest_*.acf'):
        text = manifest.read_text(errors='replace')
        appid, name, directory, flags = (values(text, k)[:1] for k in ('appid', 'name', 'installdir', 'StateFlags'))
        if appid and name and flags and int(flags[0]) & 4:
            games[appid[0]] = {'appid': appid[0], 'title': name[0], 'install_directory': (directory or [''])[0]}
client = os.environ.get('SSH_CONNECTION', '').split()
print(json.dumps({'hostname': socket.gethostname(), 'address': client[2] if len(client) > 2 else '',
                  'steam': bool(libraries), 'flatpak_steam': flatpak, 'games': sorted(games.values(), key=lambda g: g['title'].casefold())}))
"""


def folder():
    return settings.CONFIG / "ssh"


def ssh_config_text(host, account, base):
    return (f"# Game Room's own way to reach the streaming PC; written by game-room setup-streaming.\n"
            f"Host {ALIAS}\n    HostName {host}\n    User {account}\n"
            f"    IdentityFile {base / 'id_ed25519'}\n    IdentitiesOnly yes\n"
            f"    UserKnownHostsFile {base / 'known_hosts'}\n    StrictHostKeyChecking accept-new\n"
            f"    ConnectTimeout 8\n    ServerAliveInterval 15\n")


def check_names(host, account):
    host = host.strip()
    if not HOST_NAME.fullmatch(host) or host.startswith("-"):
        raise ValueError(f"{host!r} doesn't look like a computer name or address.")
    if not ACCOUNT.fullmatch(account):
        raise ValueError(f"{account!r} isn't a valid account name.")
    return host, account


def stream_config():
    try:
        return load_json(Path(settings.CONFIG / "stream.json"), {})
    except ValueError:
        return {}


def ours(config):
    return config.get("ssh_config") in (None, str(folder() / "config"))


def ssh(config_path, *args, batch=True, stdin=None, timeout=30):
    argv = ["ssh", "-T", "-F", str(config_path), *(["-o", "BatchMode=yes"] if batch else []), ALIAS, *args]
    return subprocess.run(argv, input=stdin, capture_output=batch, text=True, timeout=timeout)


def make_key(base):
    key = base / "id_ed25519"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"game-room@{socket.gethostname()}",
                        "-f", str(key)], check=True, timeout=30)
    return key.with_suffix(".pub").read_text().strip()


def authorize(config_path, public_key):
    """Add Game Room's key to the PC account once, asking for its password in this terminal.

    `restrict` turns off forwarding and terminals for this key; Game Room only runs commands.
    """
    line = "restrict " + public_key
    script = ('umask 077; mkdir -p "$HOME/.ssh"; IFS= read -r key; touch "$HOME/.ssh/authorized_keys"; '
              'grep -qxF "$key" "$HOME/.ssh/authorized_keys" || printf "%s\\n" "$key" >> "$HOME/.ssh/authorized_keys"')
    print(f"Adding Game Room's key on the streaming PC. Enter that account's password if asked.", flush=True)
    result = ssh(config_path, "sh -c " + shlex.quote(script), batch=False, stdin=line + "\n", timeout=180)
    if result.returncode:
        raise RuntimeError("Couldn't add the key on the streaming PC (wrong password, or SSH isn't running there).")


def inventory(config_path):
    result = ssh(config_path, "/usr/bin/python3 -I -", stdin=INVENTORY, timeout=60)
    if result.returncode:
        raise RuntimeError("The streaming PC answered, but couldn't list its games (does it have python3?).")
    data = json.loads(result.stdout)
    data["games"] = [g for g in data["games"] if re.fullmatch(r"[1-9][0-9]*", g["appid"])
                     and not NOT_GAMES.match(g["title"])]
    return data


def merge_games(existing, found):
    """The Steam shelf after a refresh: games kept with any notes already recorded about them;
    games no longer installed stay listed but hidden, so their records aren't lost."""
    installed = {g["appid"]: g for g in found}
    games = []
    for game in existing:
        record = dict(game)
        if record.get("appid") in installed:
            record.setdefault("install_directory", installed[record["appid"]]["install_directory"])
            record["installed"] = True
        elif record.get("source") == "streaming PC":
            record["installed"] = False
        games.append(record)
    known = {g.get("appid") for g in existing}
    games += [{**g, "source": "streaming PC", "installed": True} for g in found if g["appid"] not in known]
    return games


def refresh_games(config_path):
    data = inventory(config_path)
    if not data["steam"]:
        raise RuntimeError("Steam isn't installed for that account on the streaming PC.")
    path = settings.CONFIG / "steam-games.json"
    existing = load_json(path, {"version": 1, "games": []}) if path.is_file() else {"version": 1, "games": []}
    existing["games"] = merge_games(existing.get("games", []), data["games"])
    save_json(path, existing)
    return data, [g for g in existing["games"] if g.get("installed", True)]


def record_verified(account, host_account):
    path = settings.CONFIG / "streaming.json"
    config = load_json(path, {}) if path.is_file() else {}
    config.setdefault("version", 1)
    config["steam_setup"] = {"verified": True, "client_os_user": account, "host_os_user": host_account,
                             "checked_at": int(time.time())}
    save_json(path, config)


def setup(host, account, name):
    host, account = check_names(host, account)
    current = stream_config()
    if not ours(current):
        raise RuntimeError("Streaming is already set up with another SSH configuration "
                           f"({current['ssh_config']}); nothing was changed.")
    base = private_dir(folder())
    config_path = base / "config"
    config_path.write_text(ssh_config_text(host, account, base))
    config_path.chmod(0o600)
    public_key = make_key(base)
    if ssh(config_path, "true", timeout=20).returncode:
        authorize(config_path, public_key)
        if ssh(config_path, "true", timeout=20).returncode:
            raise RuntimeError("The key was added, but the streaming PC still asks for a password. "
                               "Check that its SSH server allows key sign-in.")
    data, games = refresh_games(config_path)
    save_json(settings.CONFIG / "stream.json", {**current, "ssh_config": str(config_path), "address": data["address"]})
    settings.save({"stream_pc": {"name": name or data["hostname"], "ssh_host": ALIAS,
                                 "hostname": data["hostname"], "account": account}})
    record_verified(settings.account(), account)
    return data, games


def check():
    pc, config = settings.stream_pc(), stream_config()
    if not pc or not config.get("ssh_config"):
        return 1, "Streaming isn't set up. Run: game-room setup-streaming HOST"
    result = subprocess.run(["ssh", "-T", "-F", config["ssh_config"], "-o", "BatchMode=yes", pc["ssh_host"], "true"],
                            capture_output=True, text=True, timeout=20)
    if result.returncode:
        return 2, f"Couldn't reach {pc['name']}. Check that it's on and awake."
    return 0, f"{pc['name']} answers."


def remove():
    """Forget the streaming PC here. The PC itself and Game Room's key file stay as they are."""
    settings.save({"stream_pc": None})
    path = settings.CONFIG / "streaming.json"
    if path.is_file():
        config = load_json(path, {})
        config.pop("steam_setup", None)
        save_json(path, config)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="game-room setup-streaming", description=__doc__.split("\n\n")[0],
                                     epilog="Run without sudo, as the account that plays Game Room.")
    parser.add_argument("host", nargs="?", help="The streaming PC's name or address on your network")
    parser.add_argument("--user", help="The account on the streaming PC that runs Steam (default: same name as here)")
    parser.add_argument("--name", help="What Game Room calls it on screen (default: its computer name)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--refresh-games", action="store_true")
    mode.add_argument("--remove", action="store_true")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        sys.exit("Run this without sudo, as the account that plays Game Room.")
    if settings.exists() and not settings.is_owner():
        sys.exit(f"Game Room on this computer belongs to the {settings.owner()} account.")
    try:
        if args.check:
            code, text = check()
            print(text)
            return code
        if args.remove:
            remove()
            print("Streaming is off. The streaming PC wasn't changed.")
            return 0
        if args.refresh_games:
            config = stream_config()
            if not settings.stream_pc() or not config.get("ssh_config"):
                sys.exit("Streaming isn't set up. Run: game-room setup-streaming HOST")
            _, games = refresh_games(Path(config["ssh_config"]))
            print(f"The Steam shelf lists {len(games)} games from {settings.server_name()}.")
            return 0
        if not args.host:
            parser.error("name the streaming PC, e.g. game-room setup-streaming game-pc.local")
        data, games = setup(args.host, args.user or settings.account(), args.name)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
    pc = settings.stream_pc()
    print(f"Ready: {pc['name']} streams {len(games)} Steam games to Game Room.")
    if not data.get("flatpak_steam") and not games:
        print("No installed Steam games were found there yet; install some, then run --refresh-games.")
    print("Sign in to the same Steam account on this computer, then open Game Room → Browse → Steam.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
