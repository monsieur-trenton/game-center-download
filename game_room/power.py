"""Request the desktop's normal shutdown without forcing applications closed."""
from gi.repository import Gio, GLib


def request_shutdown(completed):
    """Report None after acceptance, or a readable cancellation/failure reason."""
    try:
        job = Gio.Subprocess.new(
            ["/usr/bin/xfce4-session-logout", "--halt"],
            Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_PIPE)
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
