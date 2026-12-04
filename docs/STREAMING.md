# Streaming Steam games from another PC

If the TV computer is small, its Steam games can run on a more powerful PC
somewhere else in the house. Steam Remote Play sends the picture and sound to the
TV, and the TV computer sends the controller's input back to the PC. Game Room
lists the PC's installed Steam games on its Steam shelf and starts them from there.

## What you need

- A **Linux PC** with Steam installed (the normal package or the Flatpak), an SSH
  server and `python3`. It needs to be switched on and signed in to Steam.
- **The same Steam account** signed in on both computers.
- Both computers on the same network. A wired connection gives the steadiest picture.

## Set it up

On the TV computer, as the account that plays Game Room (not with sudo):

```sh
game-room setup-streaming game-pc.local --user sam --name "Game PC"
```

- `game-pc.local` is the PC's name or address on your network.
- `--user` is the account on the PC that runs Steam. By default it is the same
  name as the TV computer's account.
- `--name` is what Game Room calls the PC on screen. By default it is the PC's
  computer name.

The first time, it asks once for that account's password. The password is used
only to copy Game Room's own SSH key to the PC. The key and Game Room's SSH
settings are kept in `~/.config/game-room/ssh/`, apart from your own SSH setup.

After that, Game Room connects to the PC without a password. It only runs two
small scripts there: one lists the installed Steam games and checks that Steam
is running, the other starts Steam. It never reads Steam's sign-in data.

The setup reads the PC's installed games into the Steam shelf
(`~/.config/game-room/steam-games.json`). Afterwards, open Game Room and choose
**Browse → Steam**. **Menu → Game Room settings → Streaming PC** shows the same
commands.

## Later

```sh
game-room setup-streaming --check          # can Game Room still reach the PC, and is Steam there?
game-room setup-streaming --refresh-games  # update the shelf after installing or removing games on the PC
game-room setup-streaming --remove         # turn streaming off here; the PC isn't changed
```

`--refresh-games` keeps any notes you added to `steam-games.json`. It hides games
that are no longer installed instead of deleting them.

To remove Game Room's key from the PC, delete the line that ends in
`game-room@…` from `~/.ssh/authorized_keys` on the PC.

## Notes

- Only the account that owns Game Room can stream. Children's accounts can't.
- The TV is kept at 1080p, 60 Hz while a stream runs.
