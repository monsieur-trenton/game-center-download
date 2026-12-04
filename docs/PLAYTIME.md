# Parental controls: daily playtime and the parent PIN

Children play on their **own Linux accounts**. A small system service counts how
long each child is logged in. It warns them before their time runs out, then
logs them out. Parents change limits or give extra time from Game Room's
**Menu → Kids' daily playtime**, either with a parent PIN or with an
administrator password.

Parental controls have three parts, installed one after another:

1. **The playtime service** (`game-room install-playtime`) counts time, warns
   and logs children out.
2. **The parent PIN** (`game-room install-parent-controls`, optional) lets
   parents use a short PIN on the TV instead of an administrator password.
3. **The login gate** (optional, LightDM only) stops a child from signing in at
   all when their time is used up or it's bedtime.

They need systemd and polkit, which most desktop distributions have.

## 1. Create the children's accounts

Create a normal, non-administrator account for each child, with the home folder
`/home/<name>`. You can use your desktop's Users settings or `sudo adduser alex`.
A child's account must not be in `sudo`, `wheel` or any other administrator group.

## 2. Describe the household

As the account that owns Game Room, create `~/.config/game-room/playtime.json`:

```json
{
  "version": 1,
  "timezone": "Europe/London",
  "warning_seconds": [600, 300, 60],
  "save_grace_seconds": 60,
  "adults": ["jordan"],
  "children": {
    "alex":  {"display_name": "Alex",  "daily_minutes": 60},
    "robin": {"display_name": "Robin", "daily_minutes": 45, "weekend_minutes": 90,
              "bedtime": {"start": "20:30", "end": "07:00"}}
  }
}
```

- `timezone` sets when the day starts again at midnight. Use a name from
  `timedatectl list-timezones`.
- `children` uses each child's Linux account name, with the name shown on screen.
  There can be up to 8 children.
- `daily_minutes` can be 0 to 1440. `weekday_minutes` and `weekend_minutes`
  (Saturday and Sunday) override it on those days.
- `bedtime` is optional, in 24-hour `HH:MM`, and may cross midnight. During bedtime
  a child has no time left.
- `adults` lists other grown-ups' accounts. They are never timed. Game Room's owner
  is always an adult, so you don't need to list yourself.
- `warning_seconds` and `save_grace_seconds` must stay as shown.

## 3. Install the playtime service

```sh
game-room install-playtime --plan          # shows what it will install; changes nothing
sudo ~/.local/bin/game-room install-playtime --apply
```

The installer checks that every child's account exists and has no administrator
access. It binds each child to their account's user ID. It also keeps a
`gameroom-children` group with exactly those children in it. It installs:

| Path | What |
| --- | --- |
| `/opt/game-room-playtime/` | The service's code, owned by root |
| `/etc/game-room/playtime.json` | The installed policy (read-only for everyone else) |
| `/var/lib/game-room-playtime/` | The private usage record, and a `status.json` everyone can read |
| `/usr/local/bin/game-room-time` | The command for status and adult changes |
| `game-room-playtime.service` | The system service, sandboxed and restarted if it stops |
| `org.gameroom.playtime.policy` | The polkit action that asks an adult to authenticate |

Check it:

```sh
systemctl status game-room-playtime.service
game-room-time status
game-room-time history     # the last 7 days for each child
```

## How time counts

- Time counts while a child has **any** login session: Game Room menus, games,
  streams, a locked screen or SSH. Closing Game Room doesn't stop the clock;
  logging out does. A sleeping or switched-off computer doesn't use time.
- Warnings appear at 10, 5 and 1 minute left. When time runs out, the child gets
  one last minute to save, then they are logged out. This is a logout, not an
  in-game save, so games need to be saved during the warnings.
- Unused time doesn't carry over to the next day. Changing the clock back doesn't
  give more time.
- Several sessions for one child count once. A game played on an adult's account
  is charged to nobody.
- `status.json` can be read by every account on the computer, including the
  children's. Anyone can see the last week of use.

## Changing limits and giving extra time

In Game Room, open **Menu → Kids' daily playtime**. Choose a child, then change
their daily allowance or add 15 minutes for today. Each change asks an adult to
authenticate:

- an administrator's password by default;
- with the parent PIN installed, the PIN;
- members of an optional `gameroom-adults` group can use their own password
  (`sudo groupadd gameroom-adults`, then `sudo gpasswd -a jordan gameroom-adults`).

The same changes from a terminal:

```sh
pkexec game-room-time admin set-limit alex 60          # every day
pkexec game-room-time admin set-weekday alex 60
pkexec game-room-time admin set-weekend alex 120
pkexec game-room-time admin grant alex 15              # extra minutes for today only
pkexec game-room-time admin set-bedtime alex 21:00 07:00
pkexec game-room-time admin clear-bedtime alex
```

Changes apply today. Used time is never erased. If a limit is lowered below what
was already used, the one-minute save warning starts.

## The parent PIN (optional)

```sh
sudo ~/.local/bin/game-room install-parent-controls --apply
```

Then open **Menu → Parent PIN and on-screen keyboard → Set or reset parent PIN**.
Enter 6–12 digits twice. An administrator authenticates once to confirm. After
that, every allowance change or extra-time grant asks for the PIN.

- Each PIN entry allows exactly one change for one child. It never opens a
  general administrator session.
- After 5 wrong PINs, the PIN is locked for 5 minutes. Each further lock doubles,
  up to 24 hours. A forgotten PIN can be reset with an administrator's password.
- The PIN is stored only as a salted PBKDF2-SHA256 hash (600,000 iterations) in a
  root-only file. It is never passed as a command argument and never logged.

## The login gate (optional, LightDM only)

```sh
game-room install-playtime --plan-login-gate      # shows the exact changes; changes nothing
sudo ~/.local/bin/game-room install-playtime --install-login-gate
```

With the gate installed, LightDM refuses a child's sign-in, with a short message,
in these cases:

- their time is used up;
- it's bedtime;
- the playtime service isn't running.

Everyone else skips the check. The installer adds one line to
`/etc/pam.d/lightdm` and `/etc/pam.d/lightdm-autologin`, and nothing to the PAM
files that sudo, SSH or the console use. Keep a terminal open and log out and in
once after installing it.

If the gate ever blocks a login it shouldn't, sign in on a text console
(Ctrl+Alt+F3) or over SSH and remove it:

```sh
sudo ~/.local/bin/game-room install-playtime --remove-login-gate
# Or, if Game Room itself can't run:
sudo sed -i '/game-room-child-gate/d' /etc/pam.d/lightdm /etc/pam.d/lightdm-autologin
sudo rm /etc/pam.d/game-room-child-gate /usr/local/sbin/game-room-login-gate
```

A LightDM update can replace its PAM files and remove the gate. Run
`--plan-login-gate` after LightDM updates to check.

## Updating and removing

After updating Game Room, update the installed parts in this order, with the
children logged out:

```sh
sudo ~/.local/bin/game-room install-playtime --upgrade
sudo ~/.local/bin/game-room install-parent-controls --upgrade
```

`--upgrade` keeps the policy, usage and PIN. If the restart fails, it puts the
previous version back.

To remove them:

```sh
sudo ~/.local/bin/game-room install-playtime --remove-login-gate   # if installed
sudo ~/.local/bin/game-room install-parent-controls --remove
sudo ~/.local/bin/game-room install-playtime --remove
```

Removing only deletes the files the installer recorded, and only if they haven't
been changed since. The policy and the usage record stay in
`/etc/game-room` and `/var/lib/game-room-playtime` so you can check them. Delete
those by hand if you don't want them.

## Limits of this design

- It limits **accounts**, not people. A child playing on an adult's account isn't
  timed.
- A child who has administrator access, or who knows an administrator's password,
  can switch it off.
- Warnings are desktop notifications. Some full-screen games may hide them.
