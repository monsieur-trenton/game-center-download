"""Searchable titles from the same catalogs and disc libraries as Browse."""
from dataclasses import dataclass
from pathlib import Path
import unicodedata

from . import gamecube, local_games, pc_classics, ps2, settings, stream_client
from .library import STREAM
from .storage import load_json


def title_key(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if c.isalnum())


@dataclass(frozen=True)
class Title:
    key: str
    name: str
    system: str

    @property
    def initial(self):
        first = title_key(self.name)[:1]
        return first.upper() if "a" <= first <= "z" else "#"


def catalog(stream_allowed):
    titles = []
    unavailable = []

    def collect(system, discover):
        try:
            titles.extend(discover())
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unavailable.append(system)

    systems = {"nes": "NES", "snes": "SNES", "n64": "Nintendo 64", "tg16": "TurboGrafx-16",
               "gb": "Game Boy Color", "gba": "Game Boy Advance", "megadrive": "Mega Drive"}

    def local_titles():
        for game in local_games.CATALOG:
            key = game["id"]
            rom = local_games.ROM_GAMES.get(key)
            system = systems.get(rom[0].partition("/")[0], "RetroArch") if rom else "PC"
            yield Title("local:" + key, game["title"], system)

    collect("Local games", local_titles)
    collect("TurboGrafx-16", lambda: (
        Title("local:" + local_games.CHAMPION_PREFIX + name, Path(name).stem, "TurboGrafx-16")
        for name in local_games.champion_games()))
    collect("Dreamcast", lambda: (
        Title("local:" + local_games.DREAMCAST_PREFIX + path.as_posix(), path.stem, "Dreamcast")
        for path in local_games.dreamcast_games()))
    def discs(adapter, kind, system):
        for path in adapter.games():
            name = Path(path.stem).stem if adapter is gamecube and gamecube.has_nkit_suffix(path) else path.stem
            yield Title(kind + ":" + path.relative_to(adapter.LIBRARY).as_posix(), name, system)

    collect("Classic PC", lambda: (
        Title(f"pc:{kind}/{folder.name}", folder.name, "Classic PC") for kind, folder in pc_classics.games()))
    collect("GameCube", lambda: discs(gamecube, "gamecube", "GameCube"))
    collect("PlayStation 2", lambda: discs(ps2, "ps2", "PlayStation 2"))
    if stream_allowed:
        collect("Steam", lambda: (
            Title("steam:" + game["appid"], game["title"], "Steam")
            for game in settings.steam_games()))
        from . import heroic
        if stream_client.configured():
            collect("GOG", lambda: (Title("stream:gog-" + k, v, "GOG") for k, v in heroic.known_games().items()))
        collect("Minecraft", lambda: (
            [Title("stream:" + key, name, "Minecraft & mods") for key, name in STREAM.items() if key != "steam"]
            if stream_client.configured() else []))
    titles.sort(key=lambda t: (title_key(t.name), t.system, t.key))
    return titles, unavailable


def matches(titles, query="", initial=""):
    needle = title_key(query)
    return [title for title in titles if (not initial or initial == title.initial)
            and needle in title_key(title.name)]


# Browse by system: computers and the streaming PC first, then consoles by maker and age.
SYSTEM_ORDER = ("PC", "Classic PC", "Steam", "GOG", "Minecraft & mods",
                "NES", "SNES", "Nintendo 64", "GameCube", "Game Boy Color", "Game Boy Advance",
                "Mega Drive", "Dreamcast", "TurboGrafx-16", "PlayStation 2", "RetroArch")


def systems(titles):
    """[(system, count)] in a stable couch-friendly order; unknown systems go last, A–Z."""
    counts = {}
    for title in titles:
        counts[title.system] = counts.get(title.system, 0) + 1
    rank = {name: i for i, name in enumerate(SYSTEM_ORDER)}
    return sorted(counts.items(), key=lambda item: (rank.get(item[0], len(rank)), item[0]))


def on_system(titles, system):
    return [title for title in titles if title.system == system]
