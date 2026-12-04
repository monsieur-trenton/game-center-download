"""Pick a per-process GTK scale without changing desktop/display configuration."""
import hashlib


def display_lock_name(display):
    # :0 and :0.0 refer to the same X server. RDP's :10 is independent.
    host, separator, number = display.rpartition(":")
    canonical = host + separator + number.split(".", 1)[0] if separator else display
    return "home-" + hashlib.sha256(canonical.encode()).hexdigest()[:16] + ".lock"


def auto_ui_scale(width, height):
    return max(1, min(4, int(min(width / 1920, height / 1080))))


def main():
    import gi
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk
    Gdk.init([])
    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() if display else None
    if monitor is None and display and display.get_n_monitors():
        monitor = display.get_monitor(0)
    if monitor is None:
        print(1)
        return
    geometry = monitor.get_geometry()
    existing_scale = monitor.get_scale_factor()
    print(auto_ui_scale(geometry.width * existing_scale, geometry.height * existing_scale))


if __name__ == "__main__":
    main()
