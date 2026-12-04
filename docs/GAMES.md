# Games

Game Room finds games in three places:

- **Steam:** the games installed in Steam on this computer, or on a [streaming PC](STREAMING.md).
- **Your games folder:** PS2, GameCube, Dreamcast, ScummVM and DOS games, one
  folder per system (see the [README](../README.md#where-games-go)).
- **Local games:** ten free games, plus any cartridge games (ROMs) you add yourself.
  These run with a private copy of the emulator's settings and their own saves.

Emulators come from [Flathub](https://flathub.org). Install only the ones you need:

```sh
flatpak install flathub org.libretro.RetroArch   # NES, SNES, Game Boy, GBA, Mega Drive, TurboGrafx-16, N64, Dreamcast
flatpak install flathub net.pcsx2.PCSX2          # PlayStation 2 (needs a BIOS dumped from your own console)
flatpak install flathub org.DolphinEmu.dolphin   # GameCube
flatpak install flathub org.scummvm.ScummVM      # classic adventure games
flatpak install flathub io.github.dosbox         # DOS games
```

`game-room doctor` lists the ones it finds.

## The free games

Their authors give these games away. Download each one from the author's page.
Then put it where Game Room looks for it, and install the RetroArch core it needs
(in RetroArch: **Main Menu → Online Updater → Core Downloader**).

| Game | Author's page | Put the file at `~/.local/share/game-room/…` | RetroArch core |
| --- | --- | --- | --- |
| Apotris | [akouzoukos.com](https://akouzoukos.com/apotris/downloads) | `apps/apotris-4.2.0/Apotris` (the Linux build) | none |
| SuperTux | [supertux.org](https://www.supertux.org/download.html) | none: `flatpak install flathub org.supertuxproject.SuperTux` | none |
| SuperTuxKart | [supertuxkart.net](https://supertuxkart.net/Download) | none: `flatpak install flathub net.supertuxkart.SuperTuxKart` | none |
| From Below | [mhughson](https://mhughson.itch.io/from-below) | `content/nes/From Below.nes` | FCEUmm |
| Reflectron | [Aetherbyte](https://aetherbyte.itch.io/reflectron) | `content/tg16/Reflectron.pce` | Beetle PCE Fast |
| Kex | [newsdee](https://newsdee.itch.io/kex) | `content/tg16/Kex.pce` | Beetle PCE Fast |
| Mai Nurse | [lunoka](https://lunoka.itch.io/mai-nurse) | `content/tg16/Mai Nurse.pce` | Beetle PCE Fast |
| Tobu Tobu Girl Deluxe | [Tangram Games](https://tangramgames.itch.io/tobu-tobu-girl-deluxe) | `content/gb/Tobu Tobu Girl Deluxe.gb` | Gambatte |
| Anguna | [gauauu](https://gauauu.itch.io/anguna) | `content/gba/Anguna.gba` | mGBA |
| Miniplanets | [Sik](https://sik.itch.io/miniplanets) | `content/megadrive/Miniplanets Remix.bin` | Genesis Plus GX |

A game whose file is missing stays on its shelf. Starting it shows what is missing.

## Adding cartridge games you own

List them in `~/.config/game-room/local-games.json`, and put each file under
`~/.local/share/game-room/content/`:

```json
{
  "games": [
    {"id": "my-platformer", "title": "My Platformer", "kind": "SNES platformer",
     "rom": "snes/My Platformer (USA).sfc", "core": "snes9x",
     "players": 2, "simultaneous": false, "taking_turns": true}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `id` | A short name of your choice: lowercase letters, digits and hyphens |
| `title` | The name shown on the shelf |
| `rom` | The file's path inside `content/`, with at least one folder (`snes/…`) |
| `core` | The RetroArch core's file name without `_libretro.so`: `fceumm` (NES), `snes9x` (SNES), `gambatte` (Game Boy), `mgba` (GBA), `genesis_plus_gx` (Mega Drive), `mednafen_pce_fast` (TurboGrafx-16), `mupen64plus_next` (N64) |
| `kind` | Optional: the description after the title, for example `NES action` |
| `players`, `simultaneous`, `taking_turns` | Optional: with `players` of 2 or more, the game also appears in **Play together** |

Game Room ignores an entry with a missing field, an `id` already in use, or a path
that leaves `content/`. Restart Game Room after editing the file.

For a whole TurboGrafx-16 collection, copy its `.pce` files into
`content/tg16/champion-collection/`. They appear under one entry with an A–Z list.

## Box art

```sh
game-room fetch-covers            # only the games that have no cover yet
game-room fetch-covers --refresh  # download all of them again
```

Retro, Dreamcast and PC covers come from the
[libretro thumbnails](https://github.com/libretro-thumbnails) collection; GameCube
and PS2 covers come from [GameTDB](https://www.gametdb.com). Covers are saved in
`~/.local/share/game-room/covers/`.

## Controls in games

- **Leave any game:** hold **Select + Start** for three seconds, then choose **Quit**.
- **RetroArch games:** hold **Start** for the RetroArch menu (save states, resume).
  Choose **Quit** there to return to Game Room. A game resumes where you left it
  unless you choose **Start over**.
- **Steam games:** these use Steam's own controller settings (Steam Input).
- The loading screen shows each game's own way out.
