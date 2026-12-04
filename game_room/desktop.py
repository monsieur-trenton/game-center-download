"""The X11 desktops Game Room supports, recognised from XDG_CURRENT_DESKTOP."""

# XDG_CURRENT_DESKTOP part -> the name shown to people. Ubuntu reports "ubuntu:GNOME".
SUPPORTED = {"XFCE": "XFCE", "X-CINNAMON": "Cinnamon", "CINNAMON": "Cinnamon",
             "MATE": "MATE", "KDE": "KDE Plasma", "GNOME": "GNOME"}
LISTED = "XFCE, Cinnamon, MATE, KDE Plasma and GNOME"


def parts(env):
    return [part for part in env.get("XDG_CURRENT_DESKTOP", "").upper().split(":") if part]


def supported(env):
    """The supported desktop's name, or None."""
    for part in parts(env):
        if part in SUPPORTED:
            return SUPPORTED[part]
    return None
