"""GOG games on the paired streaming PC, identified by numeric store ID."""
import base64
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import urllib.request

from . import heroic_host, settings, stream_client
from .storage import load_json, private_dir, save_json

BASE = Path.home() / ".config/game-room/heroic"
SANDS = "gog-" + heroic_host.SANDS
TWO_THRONES = "gog-" + heroic_host.TWO_THRONES
SERIES = {heroic_host.SANDS: "The Sands of Time", "1207659082": "Warrior Within",
          "1207659091": "The Two Thrones", "1207659109": "Prince of Persia (2008)"}
GUIDE = ["Left stick · move (W/A/S/D)", "Right stick · camera or menu pointer",
         "Bottom face · jump (Space)   Left face · dagger (E)", "Right trigger · sword or menu click",
         "Left trigger · special action / wall run", "Left shoulder · hold to rewind (R)",
         "Top face · confirm (Enter)   Right face · cancel (C)", "Start · pause (Esc)   D-pad · menus",
         "Hold Select for 1.5 seconds to disconnect. Save and quit in the game to finish."]
THRONES_GUIDE = ["Left stick · move   Right stick · camera or menu pointer",
                 "Bottom face · jump / roll   Right face · climb down / pick up weapon",
                 "Left face · speed kill / secondary attack   Top face · confirm",
                 "Right trigger · dagger attack or menu click   Left trigger · wall run / block",
                 "Left shoulder · hold to rewind, tap to slow time   Right shoulder · first-person view",
                 "Left stick press · reset camera   Right stick press · alternate view",
                 "Start · pause   D-pad · menus",
                 "Hold Select for 1.5 seconds to disconnect. Save and quit in the game to finish."]


def valid(name):
    return isinstance(name, str) and name.startswith("gog-") and heroic_host.game_id(name[4:])


def call(config, action, *args, timeout=8):
    script = str(Path(config["host_script"]).with_name("heroic_host.py"))
    return stream_client.remote(config, "/usr/bin/python3", script, action, *args, timeout=timeout)


def cached():
    games = load_json(BASE / "installed.json", {})
    return games if isinstance(games, dict) else {}


_refreshing = threading.Lock()


def known_games(refresh=threading.Thread):
    """The last list read from the streaming PC, immediately; a fresh read runs in the
    background so a sleeping or switched-off server never delays Browse or Find.
    Only the first use, with nothing cached yet, waits for the server."""
    games = cached()
    if not games:
        games = discover()
        fetch_art_later(games)
        return games
    def update():
        try:
            fetch_art(discover())
        except ValueError:
            pass  # Keep the last good list; the next visit tries again.
        finally:
            _refreshing.release()
    if _refreshing.acquire(blocking=False):
        refresh(target=update, name="game-room-gog-refresh", daemon=True).start()
    return games


ART_LIMIT = 8 * 1024 * 1024
_art_running = threading.Lock()


def cover_key(appid):
    return "stream:gog-" + appid


def fetch_art(games, opener=urllib.request.urlopen):
    """Save GOG's official cover for each installed game that has none yet.
    The streaming PC lists the links Heroic already holds; only images.gog.com is contacted."""
    from . import couch
    missing = [appid for appid in games if heroic_host.game_id(appid) and not couch.cover_path(cover_key(appid)).exists()]
    if not missing:
        return []
    try:
        links = json.loads(call(load_json(stream_client.CONFIG, {}), "art"))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return []
    saved = []
    for appid in missing:
        url = links.get(appid) if isinstance(links, dict) else None
        if not isinstance(url, str) or not heroic_host.ART_URL.fullmatch(url):
            continue
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "GameRoom-cover-fetch/1.0"})
            with opener(request, timeout=20) as response:
                data = response.read(ART_LIMIT + 1)
            if len(data) > ART_LIMIT:
                continue
            path = couch.cover_path(cover_key(appid))
            path.parent.mkdir(parents=True, exist_ok=True)
            couch.save_png(data, path)
            saved.append(appid)
        except (OSError, ValueError):
            continue  # Try again on a later visit.
    return saved


def fetch_art_later(games, thread=threading.Thread):
    """Download missing covers without delaying the page; tiles pick them up on the next visit."""
    if not _art_running.acquire(blocking=False):
        return
    def run():
        try:
            fetch_art(list(games))
        finally:
            _art_running.release()
    thread(target=run, name="game-room-gog-art", daemon=True).start()


def discover():
    config = load_json(stream_client.CONFIG, {})
    try:
        games = json.loads(call(config, "catalog"))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise ValueError(f"Could not read Heroic on {settings.server_name()}.") from error
    if not isinstance(games, dict) or not all(heroic_host.game_id(k) and isinstance(v, str) and v for k, v in games.items()):
        raise ValueError("Unexpected Heroic catalog.")
    save_json(BASE / "installed.json", games)
    return games


def manual_pages():
    config = load_json(stream_client.CONFIG, {})
    try:
        pdf = base64.b64decode(call(config, "manual", heroic_host.SANDS).strip(), validate=True)
    except (RuntimeError, subprocess.SubprocessError) as error:
        raise ValueError(f"Manual unavailable on {settings.server_name()}.") from error
    with tempfile.TemporaryDirectory(dir=private_dir(BASE)) as temp:
        root = Path(temp)
        (root / "manual.pdf").write_bytes(pdf)
        try:
            subprocess.run(["pdftoppm", "-scale-to", "1400", "-png", str(root / "manual.pdf"), str(root / "page")],
                           check=True, timeout=40, capture_output=True)
        except subprocess.SubprocessError as error:
            raise ValueError("Could not display the game manual.") from error
        return [p.read_bytes() for p in sorted(root.glob("page-*.png"), key=lambda p: int(p.stem.split("-")[-1]))]
