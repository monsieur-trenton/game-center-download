"""Display metadata for the TV shelves. Artwork is read from installed assets."""
from pathlib import Path
import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib

from . import ASSETS, local_games


def action_name(key):
    if key.startswith("steam:") or key == "stream:steam":
        return "Open in Steam"
    return "Stream" if key.startswith("stream:") else "Play"


_ARTWORK = {}


def artwork(key, size=None):
    """Cached cover art. Misses are not cached, so Steam covers on the storage
    drive appear once it is mounted, without restarting Game Room."""
    size = tuple(size or CARD_SIZE)
    cache = (key, size)
    if cache not in _ARTWORK:
        found = _load_artwork(key, size)
        if found is None:
            return None
        if len(_ARTWORK) >= 64:
            _ARTWORK.pop(next(iter(_ARTWORK)))
        _ARTWORK[cache] = found
    return _ARTWORK[cache]


COVERS = Path.home() / ".local/share/game-room/covers"
CARD_SIZE = (225, 108)


def cover_path(key, folder=None):
    """Where a downloaded cover for this shelf key is stored."""
    import hashlib
    return Path(folder or COVERS) / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".png")


def save_png(data, path):
    """Decode downloaded image bytes (rejecting anything that isn't a picture) and store a PNG."""
    loader = GdkPixbuf.PixbufLoader()
    try:
        loader.write(data)
        loader.close()
    except GLib.Error as error:
        raise ValueError("Not an image.") from error
    picture = loader.get_pixbuf()
    if picture is None:
        raise ValueError("Not an image.")
    if picture.get_width() > 1600:
        picture = picture.scale_simple(1600, round(picture.get_height() * 1600 / picture.get_width()),
                                       GdkPixbuf.InterpType.BILINEAR)
    temporary = path.with_name(path.name + ".part")
    try:
        picture.savev(str(temporary), "png", [], [])
        temporary.replace(path)
    except GLib.Error as error:
        temporary.unlink(missing_ok=True)
        raise OSError(str(error)) from error


def bundled_cover(key):
    kind, _, name = key.partition(":")
    if kind == "local" and name.replace("-", "").isalnum():
        path = ASSETS / "covers" / (name + ".png")
        return path if path.is_file() else None
    return None


def steam_cover(name):
    root = Path.home() / ".steam/steam/appcache/librarycache" / name
    return next((p for pattern in ("header.jpg", "*/library_header.jpg", "*/library_capsule.jpg")
                 for p in root.glob(pattern)), None)


def _load_artwork(key, size=None):
    size = tuple(size or CARD_SIZE)
    kind, _, name = key.partition(":")
    candidates = [bundled_cover(key), cover_path(key)]
    if kind == "steam" and name.isdecimal():
        candidates.append(steam_cover(name))
    for path in candidates:
        if path and path.is_file():
            try:
                return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), *size, True)
            except GLib.Error:
                continue
    if kind in ("local", "gamecube", "ps2", "pc"):
        return title_card(key, size=size)
    return None


def card_title(key):
    kind, _, name = key.partition(":")
    if kind == "local":  # A listed game keeps its own spelling, such as SuperTuxKart.
        listed = next((game["title"] for game in local_games.CATALOG if game["id"] == name), None)
        if listed:
            return listed
    name = name.rsplit("/", 1)[-1]
    name = Path(name).stem if "." in name else name.replace("-", " ").title()
    import re
    return re.sub(r"\s*[\[(][^\])]*[\])]", "", Path(name).stem if name.endswith(".nkit") else name).strip() or name


def title_card(key, title=None, size=None):
    """A generated card for games without published box art (cached as a PNG)."""
    import hashlib
    import cairo
    path = COVERS / "title-cards" / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".png")
    if not path.is_file():
        width, height = CARD_SIZE[0] * 2, CARD_SIZE[1] * 2
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        context = cairo.Context(surface)
        digest = hashlib.sha256(key.encode()).digest()
        hue = [0.25 + digest[i] / 255 * 0.35 for i in range(3)]
        gradient = cairo.LinearGradient(0, 0, width, height)
        gradient.add_color_stop_rgb(0, *hue)
        gradient.add_color_stop_rgb(1, *(c * 0.45 for c in hue))
        context.set_source(gradient)
        context.paint()
        context.set_source_rgb(0.98, 0.97, 0.94)
        context.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        words, lines, font = (title or card_title(key)).split(), [], 40
        context.set_font_size(font)
        line = ""
        for word in words:
            trial = (line + " " + word).strip()
            if context.text_extents(trial).width > width - 50 and line:
                lines.append(line)
                line = word
            else:
                line = trial
        lines.append(line)
        lines = lines[:3]
        top = (height - len(lines) * font * 1.15) / 2 + font * 0.85
        for index, text in enumerate(lines):
            extents = context.text_extents(text)
            context.move_to((width - extents.width) / 2 - extents.x_bearing, top + index * font * 1.15)
            context.show_text(text)
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            surface.write_to_png(str(path))
        except OSError:
            return None
    try:
        return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), *(size or CARD_SIZE), True)
    except GLib.Error:
        return None


def control_hint(binding, default):
    if not isinstance(binding, (list, tuple)) or len(binding) != 3:
        return default
    kind, index, value = binding
    if kind == "button":
        return f"Button {index + 1}"
    if kind == "hat":
        return {1: "D-pad up", 2: "D-pad right", 4: "D-pad down", 8: "D-pad left"}.get(value, default)
    if kind == "axis":
        return f"Axis {index + 1} {'+' if value > 0 else '−'}"
    return default


def played_label(timestamp, now=None):
    """'Played today', 'Played yesterday', 'Played 3 days ago' or ''."""
    if not isinstance(timestamp, (int, float)):
        return ""
    from datetime import datetime
    now = datetime.now() if now is None else datetime.fromtimestamp(now)
    days = (now.date() - datetime.fromtimestamp(timestamp).date()).days
    if days < 0:
        return ""
    if days == 0:
        return "Played today"
    if days == 1:
        return "Played yesterday"
    if days < 30:
        return f"Played {days} days ago"
    return "Played " + datetime.fromtimestamp(timestamp).strftime("%b %d")
