"""Download box art for the Game Room library into ~/.local/share/game-room/covers.

Retro, Dreamcast and PC covers come from libretro's public thumbnail collection,
GameCube and PS2 covers from GameTDB by disc ID. Only game names and disc IDs
are sent. Existing covers are kept; run again after adding games.
"""
import argparse
from pathlib import Path
import re
import sys
import time
import urllib.parse
import urllib.request

from . import couch, gamecube, local_games, pc_classics, ps2
from .storage import load_json

# libretro's thumbnail server listing is empty; the same images are on GitHub.
LIBRETRO = "https://raw.githubusercontent.com/libretro-thumbnails/{system}/master/Named_Boxarts/{name}.png"
GAMETDB = "https://art.gametdb.com/{platform}/cover/{region}/{id}.{ext}"
AGENT = {"User-Agent": "GameRoom-cover-fetch/1.0"}
SYSTEMS = {"fceumm": "Nintendo - Nintendo Entertainment System",
           "snes9x": "Nintendo - Super Nintendo Entertainment System",
           "mupen64plus_next": "Nintendo - Nintendo 64",
           "mednafen_pce_fast": "NEC - PC Engine - TurboGrafx 16",
           "gambatte": "Nintendo - Game Boy",
           "mgba": "Nintendo - Game Boy Advance",
           "genesis_plus_gx": "Sega - Mega Drive - Genesis",
           "flycast": "Sega - Dreamcast"}
# Catalog games whose file names differ from the published (No-Intro) names.
NAMES = {
    "super-mario-world": ["Super Mario World (USA)"],
    "yoshis-island": ["Super Mario World 2 - Yoshi's Island (USA, Europe) (Rev 1)",
                      "Super Mario World 2 - Yoshi's Island (USA)"],
    "zelda-link-to-the-past": ["Legend of Zelda, The - A Link to the Past (USA)"],
    "mega-man-x": ["Mega Man X (USA) (Rev 1)", "Mega Man X (USA)"],
    "tetris": ["Tetris (USA) (Unl)", "Tetris (USA) (Tengen) (Unl)"],
    "dungeon-explorer": ["Dungeon Explorer (USA)"],
    "nes-multicart": [],
    "anguna": ["Anguna - Warriors of Virtue (World)", "Anguna (World)"],
    "tobu-tobu-girl-deluxe": ["Tobu Tobu Girl Deluxe (World)", "Tobu Tobu Girl (World)"],
}


def clean(name):
    # libretro replaces these characters in file names.
    return re.sub(r'[&*/:`<>?\\|]', "_", name)


def candidates(stem):
    names = [stem]
    plain = re.sub(r"\s*\[[^\]]*\]", "", stem).strip()
    plain = re.sub(r"\((U|NA)\)", "(USA)", plain)
    plain = re.sub(r"\s*\(V\d\.\d\)", "", plain)
    names += [plain, re.sub(r"\s*\((Rev [^)]*|Tengen|Unl)\)", "", plain).strip()]
    if "(" not in plain:
        names += [plain + " (USA)", plain + " (World)"]
    return list(dict.fromkeys(n for n in names if n))


def fetch(url, timeout=20):
    request = urllib.request.Request(url, headers=AGENT)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(8 * 1024 * 1024)
            kind = response.headers.get("Content-Type", "")
            return data if response.status == 200 and kind.startswith("image/") and len(data) > 1000 else None
    except (OSError, ValueError):
        return None


def save(key, data, folder):
    target = couch.cover_path(key, folder)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_suffix(".part")
    temporary.write_bytes(data)
    temporary.replace(target)
    return target


def libretro(system, names):
    for name in names:
        data = fetch(LIBRETRO.format(system=urllib.parse.quote(system.replace(" ", "_")),
                                     name=urllib.parse.quote(clean(name))))
        if data:
            return data, name
        time.sleep(0.2)
    return None, None


def card_name(image):
    return Path(image.stem).stem if gamecube.has_nkit_suffix(image) else image.stem


def ps2_serial(image):
    with Path(image).open("rb") as stream:
        block = stream.read(4 * 1024 * 1024)
    match = re.search(rb"BOOT2\s*=\s*cdrom0:\\([A-Z]{4})_(\d{3})\.(\d{2})", block)
    return f"{match[1].decode()}-{match[2].decode()}{match[3].decode()}" if match else None


def gametdb(platform, game_id, regions):
    for region in regions:
        for ext in ("png", "jpg"):
            data = fetch(GAMETDB.format(platform=platform, region=region, id=game_id, ext=ext))
            if data:
                return data
    return None


def library(home):
    """(key, title, source) for every game Game Room can show."""
    for game in local_games.CATALOG:
        yield "local:" + game["id"], game["title"], ("catalog", game["id"])
    for filename in local_games.champion_games(home):
        yield "local:" + local_games.CHAMPION_PREFIX + filename, Path(filename).stem, ("champion", filename)
    for image in local_games.dreamcast_games(home):
        yield "local:" + local_games.DREAMCAST_PREFIX + str(image), image.stem, ("dreamcast", image)
    for image in gamecube.games():
        yield "gamecube:" + image.relative_to(gamecube.LIBRARY).as_posix(), image.stem, ("gamecube", image)
    for image in ps2.games():
        yield "ps2:" + image.relative_to(ps2.LIBRARY).as_posix(), image.stem, ("ps2", image)
    for sub, folder in pc_classics.games():
        yield f"pc:{sub}/{folder.name}", folder.name, ("pc", (sub, folder))


def main():
    parser = argparse.ArgumentParser(prog="game-room fetch-covers", description=__doc__.splitlines()[0])
    parser.add_argument("--refresh", action="store_true", help="Download again even if a cover exists")
    args = parser.parse_args()
    home = Path.home()
    folder = couch.COVERS
    found = missing = kept = 0
    for key, title, (kind, value) in library(home):
        if not args.refresh and (couch.cover_path(key, folder).is_file() or couch.bundled_cover(key)):
            kept += 1
            continue
        data = name = None
        if kind == "catalog" and value in local_games.ROM_GAMES:
            relative, core = local_games.ROM_GAMES[value]
            data, name = libretro(SYSTEMS[core], NAMES.get(value, candidates(Path(relative).stem)))
        elif kind == "champion":
            data, name = libretro(SYSTEMS["mednafen_pce_fast"], candidates(Path(value).stem))
        elif kind == "dreamcast":
            names = candidates(Path(value).stem) + ([value.parent.name] if value.parent.name else [])
            data, name = libretro(SYSTEMS["flycast"], names)
        elif kind == "gamecube":
            game_id = gamecube.disc_id(value).decode()
            if game_id:
                data = gametdb("wii", game_id, ("US", "EN", "EU"))
            if not data:
                data, name = libretro("Nintendo - GameCube", candidates(card_name(value)))
        elif kind == "ps2":
            # GameTDB has no PS2 covers; libretro names PS2 discs like these images.
            data, name = libretro("Sony - PlayStation 2", candidates(Path(value).stem))
        elif kind == "pc":
            sub, game = value
            data, name = libretro("ScummVM" if sub == "scummvm" else "DOS", candidates(game.name))
        if data:
            save(key, data, folder)
            found += 1
            print(f"cover   {title}" + (f"  ({name})" if name and name != title else ""))
        else:
            missing += 1
            print(f"no art  {title} · a title card will be shown")
    print(f"\n{found} downloaded, {kept} already present, {missing} without published art.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
