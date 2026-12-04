# Game Room

**A family game room for the TV, made by a dad.**

I'm a dad, and I made Game Room so our living-room PC would feel like a place to
play instead of a computer to manage. Switch on, pick up a controller and choose
a game. When you quit, you're back on the sofa-sized menu, ready for the next
one. No hunting for the mouse.

![The Game Room home screen: an arcade cabinet with recently played games and favorites on a green screen, and big buttons for Browse all games, Play together and Menu](docs/screenshots/home.png)

It runs on a Linux PC connected to a TV, and it's free and open source.

## Take a look around

| | |
| :---: | :---: |
| ![Play together: games for two players at once, then games to take turns on](docs/screenshots/play-together.png) | ![A game's page with Play, Controls and favorites](docs/screenshots/game.png) |
| **Play together.** Find something for two players, or for passing the controller around. | **One page per game.** Play, check the controls or keep it as a favorite. |
| ![The controller mapping guide, showing a drawing of a gamepad with the buttons to press highlighted](docs/screenshots/controller.png) | ![The menu: settings, controllers, Bluetooth, playtime, shut down and more](docs/screenshots/menu.png) |
| **Any old gamepad.** A picture shows which button to press. | **Everything from the sofa.** Controllers, settings and shutting down are all in the menu. |
| ![Kids' daily playtime: time left today, bedtime and the last seven days for two children](docs/screenshots/playtime.png) | ![One child's limits: minutes for every day, weekdays and weekends, and bedtime](docs/screenshots/bedtime.png) |
| **Playtime at a glance** (optional). Time left, bedtime and the last week. | **Your family's rules.** Different limits for weekends, and a bedtime. |

<sub>Screenshots use made-up names and some of the free games Game Room lists. You
download those games yourself, and the controller and playtime details shown are
sample data.</sub>

## A new job for an old computer

Game Room was designed to reuse the computer you already have. Ours is a **Mac
mini from 2014**, running Linux: two processor cores, built-in Intel graphics and
16 GB of memory. The menu is a small Python and GTK app. On that machine it uses
about 40 MB of memory, and under 1% of one processor core.

A light menu doesn't make heavy games lighter, though. As a rough guide:

| What you want to play | What it asks of the computer |
| --- | --- |
| Cartridge-era consoles (NES, SNES, Game Boy, Mega Drive) and simple 2D games | Very little. A good fit for older hardware |
| PlayStation 2 and GameCube | Much more. How well they run depends on the computer and the game |
| Steam and other PC games | Whatever each game requires, which for newer ones is far more than an old computer has |

For those bigger Steam games, an optional **streaming PC** does the heavy lifting:
a more powerful Linux PC elsewhere in the house runs the game and streams it to
the TV, while the old computer shows the picture and sends back your button
presses. You need that second PC and a good home network (a cable beats Wi-Fi).
[docs/STREAMING.md](docs/STREAMING.md) has the details.

## Made for families

- **Easy for everyone to use.** Big text, a few clear choices and the same buttons
  on every screen.
- **Play together.** Two-player and take-turns games have a shelf of their own.
- **Back to Game Room after every game.** Holding Select + Start for three seconds
  opens a Quit / Keep playing prompt.
- **You choose the games.** Game Room shows what you put on your computer. It has no
  store, no ads and no accounts to sign up for.
- **Playtime limits and bedtime** (optional). Children get daily time on their own
  computer accounts, with warnings before it ends, and parents can add time with a
  PIN.

Two things to know before you rely on it:

- Game Room doesn't filter games by age. What's on the shelves is up to you.
- The playtime timer counts time on a **child's own Linux account**. Game Room
  itself only opens in one account for now, so someone playing in it on a parent's
  account isn't timed. [docs/PLAYTIME.md](docs/PLAYTIME.md) explains how it works
  and where its limits are.

## What it plays

- **Every shelf in one place:** Steam, retro consoles (through RetroArch),
  PlayStation 2, GameCube, Dreamcast, ScummVM and DOS games.
- **Ten free games to start with,** from authors who let people play them. Game
  Room lists them; you download the ones you want ([how](docs/GAMES.md#the-free-games)).
- **Common controllers:** Xbox-style, PlayStation, Switch Pro and 8BitDo pads work
  straight away. Other pads can be set up with a short calibration. You choose
  which controller is Player 1, and every emulator follows that choice.
- **More, when you want it** (all off until you turn them on): save backups to a
  second drive and to the cloud, auto-sleep, and Steam games streamed from a more
  powerful PC.

Game Room is a personal project. It runs every day on our family's living-room PC.
Its installer and tests are checked on clean Ubuntu, Fedora, Arch and openSUSE
systems. It is still young, so please report anything that doesn't work.

## Requirements

- Linux with an **X11** desktop session on **XFCE, Cinnamon, MATE, KDE Plasma or
  GNOME** (for example Linux Mint or Xubuntu). Wayland isn't supported yet: on GNOME
  or KDE, choose the X11 or Xorg session at the login screen. XFCE is the most
  tested.
- Python 3.10 or newer with GTK 3. The installer adds these from your
  distribution's packages.
- Optional: Steam, and [Flatpak](https://flathub.org) for the emulators.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/monsieur-trenton/game-center-download/main/install.sh | sh
```

Run this as the account that will play, not as root. It installs the distribution
packages Game Room needs (apt, dnf, pacman or zypper), asking for your password
with `sudo`. Then it puts Game Room in `~/.local/share/game-room/app` and the
`game-room` command in `~/.local/bin`. Nothing else on the system is changed.

To read the script before running it, download it first:

```sh
curl -fsSLO https://raw.githubusercontent.com/monsieur-trenton/game-center-download/main/install.sh
less install.sh
sh install.sh
```

- **Update:** run the same command again. Your settings and saves are kept.
- **Uninstall:** `sh install.sh --uninstall`. It removes the app, the command and
  the startup entries, and keeps `~/.config/game-room`.

## First run

```sh
game-room doctor                   # check this computer and say how to fix anything missing
game-room install-startup --apply  # open Game Room at login, add desktop and menu shortcuts
game-room                          # open it now
```

The first time it opens, Game Room asks what to call you and where your games
are. It also checks the controllers it can see. The account that finishes this
step owns Game Room on this computer. You can change everything later in
**Menu → Game Room settings**.

You can use a mouse until a controller is set up. To leave Game Room, use
**Menu → Exit to desktop**. The desktop shortcut opens it again.

## Where games go

Choose one games folder during the first run (`~/Games/GameRoom` by default).
Inside it, put each system's games in its own folder:

| Folder | System | Emulator (from Flathub) |
| --- | --- | --- |
| `PS2/` | PlayStation 2 | `net.pcsx2.PCSX2` |
| `GameCube/` | GameCube | `org.DolphinEmu.dolphin` |
| `Dreamcast/` | Dreamcast | `org.libretro.RetroArch` (Flycast core) |
| `PC/ScummVM/` | Classic adventure games | `org.scummvm.ScummVM` |
| `PC/DOS/` | DOS games | `io.github.dosbox` |

Steam games show up when Steam is installed. [docs/GAMES.md](docs/GAMES.md)
explains how to set up the free games, how to add cartridge games (ROMs) you own,
and how to get box art with `game-room fetch-covers`.

Game Room doesn't include or download any commercial games. It only plays games
you already own.

## Extras

Turn these on in **Menu → Game Room settings**. `game-room doctor` shows which
ones are on.

| Extra | What it does | Details |
| --- | --- | --- |
| Save backups | After each game, a dated copy of its saves goes to a second drive | [docs/RECOVERY.md](docs/RECOVERY.md) |
| Cloud copy | Every night, those backups are also copied to Google Drive or any [rclone](https://rclone.org) remote | [docs/RECOVERY.md](docs/RECOVERY.md) |
| Auto-sleep | The computer sleeps after 15–120 idle minutes. It stays awake while a game, a stream, sound or a remote login is active | below |
| Parental controls | Children get daily playtime, weekday/weekend limits and bedtime; a parent PIN unlocks changes | [docs/PLAYTIME.md](docs/PLAYTIME.md) |
| Streaming PC | Steam games run on a more powerful Linux PC and are played on the TV | [docs/STREAMING.md](docs/STREAMING.md) |

To see what is keeping the computer awake, run `game-room auto-sleep --status`.

## Commands

`game-room --help` lists them all. The most useful:

```text
game-room                          open Game Room (--fullscreen, --calibrate, --controller-layout)
game-room doctor [--system]        check this computer (exit 0 ready, 2 warnings, 3 problems)
game-room install-startup          --plan | --apply | --disable | --remove | --status
game-room fetch-covers             download box art for your shelves
game-room setup-streaming HOST     connect a streaming PC
game-room install-playtime         parental controls: daily playtime (with sudo)
game-room install-parent-controls  parental controls: the parent PIN (with sudo)
```

## Files

| Path | Holds |
| --- | --- |
| `~/.config/game-room/` | Settings, controller layouts, your own games list and the household files (`playtime.json`, `steam-games.json`) |
| `~/.local/share/game-room/` | The app, covers, free games and per-game saves and emulator settings |
| `~/.local/state/game-room/` | The cloud copy's log |

Game Room never edits your existing RetroArch, PCSX2 or Dolphin settings or saves.
Each game gets its own copy of the settings it needs.

## Known limitations

- X11 only. On other desktops than XFCE, Cinnamon, MATE, KDE Plasma and GNOME,
  Game Room doesn't start at login: run `game-room` to open it.
- One account owns Game Room on each computer. Switching between family members'
  profiles isn't available yet.
- Streaming needs a Linux PC with Steam. Only Steam games can be streamed.
- Parental controls need systemd and polkit. The optional login gate also needs LightDM.
- The interface is in English only.

## Development

```sh
git clone https://github.com/monsieur-trenton/game-center-download.git
cd game-center-download
tools/game-room doctor
python3 -m unittest discover -s tests       # about 500 tests, no display needed
python3 tests/gui_smoke.py                  # opens real windows: use a spare X display
tests/containers/run.sh                     # install and test in clean distributions (needs Docker)
```

## Licence

MIT, see [LICENSE](LICENSE). The bundled fonts (Bungee, Rubik and VT323) are under
the SIL Open Font License; their licences are in `game_room/assets/fonts`. The free
games' authors are credited in [docs/GAMES.md](docs/GAMES.md).

If Game Room is useful to you, you can support it through
[GitHub Sponsors](https://github.com/sponsors/monsieur-trenton).
