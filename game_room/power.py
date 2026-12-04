"""Request the desktop's normal shutdown without forcing applications closed."""
import os

from gi.repository import Gio, GLib

from . import desktop

# The session manager is asked, so other applications can still save or object.
XFCE = ["/usr/bin/xfce4-session-logout", "--halt"]
KDE = ("org.kde.Shutdown", "/Shutdown", "org.kde.Shutdown", "logoutAndShutdown")
# GNOME, Cinnamon and MATE share this interface. RequestShutdown has no dialog of its
# own (Game Room has already asked); older session managers only have Shutdown.
GNOME_FAMILY = [("org.gnome.SessionManager", "/org/gnome/SessionManager", "org.gnome.SessionManager", method)
                for method in ("RequestShutdown", "Shutdown")]
# Any other desktop: logind, which still honours shutdown inhibitors.
FALLBACK = ["systemctl", "poweroff"]


def plan(env=None):
    """('command', argv) or ('dbus', [calls to try in turn]) for this desktop."""
    name = desktop.supported(os.environ if env is None else env)
    if name == "XFCE":
        return "command", XFCE
    if name == "KDE Plasma":
        return "dbus", [KDE]
    if name in ("GNOME", "Cinnamon", "MATE"):
        return "dbus", GNOME_FAMILY
    return "command", FALLBACK


def request_shutdown(completed, env=None):
    """Report None after acceptance, or a readable cancellation/failure reason."""
    kind, how = plan(env)
    if kind == "dbus":
        call_in_turn(how, completed)
    else:
        run(how, completed)


def run(argv, completed):
    try:
        job = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_PIPE)
    except GLib.Error as error:
        completed(str(error))
        return

    def finished(process, result):
        try:
            _, _, error_text = process.communicate_utf8_finish(result)
            error = None if process.get_successful() else (
                (error_text or "").strip() or "Shutdown was canceled or could not be completed.")
        except GLib.Error as error_detail:
            error = str(error_detail)
        completed(error)

    job.communicate_utf8_async(None, None, finished)


def readable(error):
    """A D-Bus error's own message, without the GDBus.Error:<name>: prefix."""
    if Gio.DBusError.is_remote_error(error):
        prefix = f"GDBus.Error:{Gio.DBusError.get_remote_error(error)}: "
        if error.message.startswith(prefix):
            return error.message[len(prefix):]
    return error.message


def call_in_turn(calls, completed, bus=None):
    try:
        bus = bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error as error:
        completed(str(error))
        return
    name, path, interface, method = calls[0]

    def finished(connection, result):
        try:
            connection.call_finish(result)
        except GLib.Error as error:
            if len(calls) > 1 and Gio.DBusError.is_remote_error(error) and \
                    Gio.DBusError.get_remote_error(error) == "org.freedesktop.DBus.Error.UnknownMethod":
                call_in_turn(calls[1:], completed, connection)
                return
            completed(readable(error))
            return
        completed(None)

    # No timeout: the session manager answers only after other applications agree.
    bus.call(name, path, interface, method, None, None, Gio.DBusCallFlags.NONE, GLib.MAXINT, None, finished)
