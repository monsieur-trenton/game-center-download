"""Hold Select + Start (9 + 10 on the Logitech) to leave any game.

Game Room watches the controller while a game runs. A three-second hold
freezes the game (SIGSTOP) and asks whether to quit. Quit asks the game to
close the same way closing its window would (SIGTERM), so PCSX2, RetroArch
and SDL games shut down normally and write their saves. Only processes that
Game Room started are touched.
"""
import os
import signal
from pathlib import Path

HOLD_SECONDS = 3.0
FORCE_AFTER_SECONDS = 15
# Launch plumbing, not the game itself: never asked to quit first.
WRAPPERS = {"bwrap", "flatpak", "flatpak-spawn", "xdg-dbus-proxy", "python", "python3", "sh", "bash", "dash", "game-room", "run-local-game"}


class HoldTimer:
    """True once per hold, after both buttons stay down for HOLD_SECONDS."""
    def __init__(self, seconds=HOLD_SECONDS):
        self.seconds = seconds
        self.since = None
        self.fired = False

    def update(self, held, now):
        if not held:
            self.since, self.fired = None, False
            return False
        if self.since is None:
            self.since = now
        if not self.fired and now - self.since >= self.seconds:
            self.fired = True
            return True
        return False

    def reset(self):
        self.since, self.fired = None, False


def _stat(pid, proc):
    """(ppid, comm) from /proc/<pid>/stat; comm may contain spaces or parentheses."""
    text = (proc / str(pid) / "stat").read_text()
    comm = text[text.index("(") + 1:text.rindex(")")]
    return int(text[text.rindex(")") + 2:].split()[1]), comm


def processes(root, proc=Path("/proc")):
    """{pid: (ppid, comm)} for root and every descendant still running."""
    table = {}
    for entry in proc.iterdir():
        if entry.name.isdigit():
            try:
                table[int(entry.name)] = _stat(entry.name, proc)
            except (OSError, ValueError, IndexError):
                pass
    found = {root: table[root]} if root in table else {}
    grew = True
    while grew:
        grew = False
        for pid, (ppid, comm) in table.items():
            if ppid in found and pid not in found:
                found[pid] = (ppid, comm)
                grew = True
    return found


def game_processes(tree):
    """The game itself: leaf processes that are not launch wrappers."""
    parents = {ppid for ppid, _ in tree.values()}
    return [pid for pid, (_, comm) in tree.items() if pid not in parents and comm not in WRAPPERS]


def _send(pids, sig):
    sent = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            sent.append(pid)
        except ProcessLookupError:
            pass
    return sent


def pause(root):
    """Freeze the whole launch tree so the game ignores the prompt's button presses."""
    return _send(list(processes(root)), signal.SIGSTOP)


def resume(root):
    return _send(list(processes(root)), signal.SIGCONT)


def request_quit(root):
    """Unfreeze, then ask the game to close normally. Returns the pids asked."""
    tree = processes(root)
    _send(list(tree), signal.SIGCONT)
    targets = game_processes(tree) or [root]
    return _send(targets, signal.SIGTERM)


def force_quit(root):
    """Last resort when a game ignores the close request. The launcher itself is
    spared so it can still restore the TV's display mode and report the exit."""
    tree = processes(root)
    _send(list(tree), signal.SIGCONT)
    return _send([pid for pid in tree if pid != root] or [root], signal.SIGKILL)
