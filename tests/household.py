"""A made-up household for tests, so results never depend on the real settings file."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from unittest import mock

from game_room import local_games, settings


def configured(stream=True, owner=None, **extra):
    """Patch Game Room's settings for the duration of a `with` block (or start()/stop())."""
    owner = owner or settings.account()
    values = {"owner": owner, "player_name": "Sam", "computer_name": "living-room PC",
              "games_folder": "~/Games/GameRoom",
              "stream_pc": ({"name": "Game PC", "ssh_host": "game-pc", "hostname": "game-pc", "account": owner}
                            if stream else None)}
    values.update(extra)
    path = Path(tempfile.mkdtemp()) / "settings.json"
    path.write_text(json.dumps(values))
    settings._cache.clear()
    return mock.patch.dict(os.environ, {"GAME_ROOM_SETTINGS": str(path)})


def playtime_policy():
    """A made-up playtime policy: two children, the owner and one other adult."""
    return {
        "version": 1, "timezone": "Etc/GMT+7", "warning_seconds": [600, 300, 60], "save_grace_seconds": 60,
        "owner": "sam", "adults": ["game-sam", "game-jordan"],
        "children": {
            "game-alex": {"display_name": "Alex", "daily_minutes": 60, "uid": None},
            "game-robin": {"display_name": "Robin", "daily_minutes": 60, "uid": None},
        },
    }


def family():
    """What parent_controls.household() reads from the installed policy, for playtime_policy()."""
    policy = playtime_policy()
    return {"owner": policy["owner"], "adults": tuple(policy["adults"]), "children": tuple(policy["children"])}


def installed_playtime_policy():
    """playtime_policy() as the installer binds it to accounts."""
    policy = playtime_policy()
    for uid, child in enumerate(policy["children"].values(), 1003):
        child["uid"] = uid
    return policy


# Made-up games a household might own, in ~/.config/game-room/local-games.json.
OWN_GAMES = [
    {"id": "tetris", "title": "Tetris", "rom": "nes/Tetris.nes", "core": "fceumm"},
    {"id": "snes-sample", "title": "SNES Sample", "rom": "snes/SNES Sample.sfc", "core": "snes9x"},
    {"id": "nes-two-player", "title": "Two Player", "rom": "nes/Two Player.nes", "core": "fceumm"},
    {"id": "nes-multicart", "title": "Multicart", "rom": "nes/Sample Multicart [p1].nes", "core": "fceumm"},
]


@contextmanager
def own_games():
    """Add OWN_GAMES to the loaded catalogue in place (other modules hold the same objects), then take them out."""
    added = [g for g in OWN_GAMES if g["id"] not in local_games.ROM_GAMES]
    local_games.CATALOG.extend(added)
    local_games.ROM_GAMES.update({g["id"]: (g["rom"], g["core"]) for g in added})
    local_games.IDS.update(g["id"] for g in added)
    try:
        yield
    finally:
        for game in added:
            local_games.CATALOG.remove(game)
            local_games.ROM_GAMES.pop(game["id"])
            local_games.IDS.discard(game["id"])


def use_own_games(test):
    """own_games() for one test, undone by its cleanup."""
    own = own_games()
    own.__enter__()
    test.addCleanup(own.__exit__, None, None, None)
