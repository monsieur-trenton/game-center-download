# Save backups and restoring them

Game Room can keep two extra copies of your game saves:

- **Save backups** go to a second drive, such as a USB disk or a second internal disk.
- **The cloud copy** sends those backups to Google Drive or any other
  [rclone](https://rclone.org) remote.

Both are off until you turn them on in **Menu → Game Room settings**.
**Menu → Diagnostics** shows when each last ran.

## Save backups to a second drive

In settings, choose a drive that is mounted under `/mnt`, `/media`, `/run/media`
or `/srv`. After each game, Game Room copies the saves of the games it runs:

- RetroArch saves, save states and settings
- PS2 memory cards and save states
- GameCube memory cards and save states
- ScummVM and DOS saves

They go to `<drive>/<your account>/GameRoom/save-mirror/<user id>/`.

- Each copy is a new dated folder, made only if something changed. Files that
  didn't change are hard links to the previous copy, so many copies take little space.
- The newest 30 copies are kept.
- Each copy holds a `manifest.json` (the checksum of every file) and a `data/`
  folder. `data/` has one numbered folder for each place saves are kept (see below).
- Game Room never writes to the backup folder if the drive isn't mounted, so a
  missing drive can't fill the main disk.

Steam games aren't included. Steam Cloud keeps their saves.

## Cloud copy

Set up an rclone remote first, for example one called `gdrive` for Google Drive:

```sh
rclone config
```

Then, in **Menu → Game Room settings**, enter the remote's name with a colon
(`gdrive:`). Run `game-room install-startup --apply` once, if you haven't
already, to add the nightly timer.

- Game Room writes only to a folder called **Game Room save backups** on the
  remote. It never changes anything else there.
- Uploads happen after games (at most every 10 minutes) and every night at 03:30.
  If the computer was asleep at 03:30, the upload runs when it wakes.
- Each backup copy is checked against its `manifest.json`, then uploaded as one
  `.tar.gz` archive. A damaged copy is skipped and reported in Diagnostics.
- An archive is deleted from the remote only when the backup drive holds at least
  10 newer copies of the same saves. An empty or replaced drive can't cause
  anything to be deleted.
- To run it by hand: `game-room cloud-backup --with-local-copy`. To see the last
  run: `game-room cloud-backup --status`.

For Google Drive, rclone's shared sign-in is used by every rclone user and can be
slow or stop working. Create your own Google client ID as described in
[rclone's Google Drive guide](https://rclone.org/drive/#making-your-own-client-id).

## Restoring saves

Close the game first. Then copy the files you want from a backup's `data/`
folder back to where they came from:

| In `data/` | Goes back to `~/.local/share/game-room/…` |
| --- | --- |
| `0/` | `local-data/` (RetroArch games, one folder per game) |
| `1/` | `ps2/PCSX2/memcards/` |
| `2/` | `ps2/PCSX2/sstates/` |
| `3/` | `gamecube/User/GC/` |
| `4/` | `gamecube/User/StateSaves/` |
| `5/` | `pc/scummvm/saves/` |
| `6/` | `pc/dosbox/saves/` |

For example, to restore one RetroArch game from the backup drive (the newest copy
is the last folder in the list):

```sh
ls "/mnt/backup/$USER/GameRoom/save-mirror/$(id -u)/"
cp -a "/mnt/backup/$USER/GameRoom/save-mirror/$(id -u)/<copy>/data/0/<game>" \
      ~/.local/share/game-room/local-data/
```

From the cloud copy:

```sh
rclone copy "gdrive:Game Room save backups/archives" ~/game-room-archives
mkdir ~/restore && tar -xzf ~/game-room-archives/save-mirror/<user id>/<copy>.tar.gz -C ~/restore
```

Each archive holds the copy's `manifest.json` and `data/` folder. Copy files back
in the same way.
