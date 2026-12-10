import argparse
import fcntl
import json
import os
import pwd
import shutil
import signal
import subprocess
import string
import sys
import time
import shlex
import threading
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from .library import Shelf, resolve, STREAM, streaming_ready
from . import PACKAGE, cli, couch, exit_guard, fonts, game_search, local_games, pads, recovery, resume, settings, steam_remote
from .adapters import LaunchAdapter, State, retro_command, steam_link_available
from .controller import ControllerWorker, Navigation
from .controller_diagram import ControllerDiagram
from .display import display_lock_name
from .storage import load_json, load_json_or_default, private_dir, save_json
from .steam_layout import find_layout, navigation_layout, save_layout
from .playtime import HELPER_PATH, POLICY_PATH, describe as describe_playtime, read_history as read_playtime_history, read_status
from .power import request_shutdown
from .parent_controls import HELPER as PARENT_HELPER, configured as pin_configured, installed_operations as pin_operations, status as pin_status, validate_pin
from .text_keyboard import TextKeyboard
from .stream_client import configured as remote_games_configured, command as remote_game_command
from .gamecube import disc_id, games as gamecube_games, has_nkit_suffix, LIBRARY as GAMECUBE_LIBRARY
from . import save_mirror
from .save_mirror import backup_drive_mounted
from .system_preflight import SSD_MINIMUM_GIB
from .local_games import resume_state as local_resume_state, resume_picture as local_resume_picture, start_over as local_start_over
from .local_games import CHAMPION_DIRECTORY, CHAMPION_PREFIX, DREAMCAST_DIRECTORY, DREAMCAST_PREFIX, ROM_GAMES, champion_games, dreamcast_games
from . import ps2 as ps2_library
from . import heroic, pc_classics

# Menu and the settings behind it use the phosphor "service screen"; games use the cabinet CRT.
SERVICE_VIEWS = {"menu", "shutdown-confirm", "shutdown-pending", "bluetooth", "daily-playtime", "child-limits",
                 "parent-controls", "parent-pending", "profiles", "controllers", "calibration",
                 "controller-layout", "diagnostics", "save-history", "save-versions", "restore-approval",
                 "first-run", "room-settings"}
# Transient pages keep whichever look the page before them had.
NEUTRAL_VIEWS = {"message", "text-keyboard", "save-pending", "external"}
CALIBRATION = [("up", "Move the D-pad or left stick up"),
               ("down", "Move the D-pad or left stick down"),
               ("left", "Move the D-pad or left stick left"),
               ("right", "Move the D-pad or left stick right"),
               ("select", "Press the bottom face button"),
               ("back", "Press the right face button"),
               ("menu", "Press Start / the menu button")]
# Optional: the left stick also navigates when the D-pad was mapped above.
# The bottom face button skips these steps.
STICK_CALIBRATION = [("stick-up", "Optional: push the left stick up · bottom button skips"),
                     ("stick-down", "Optional: push the left stick down · bottom button skips"),
                     ("stick-left", "Optional: push the left stick left · bottom button skips"),
                     ("stick-right", "Optional: push the left stick right · bottom button skips")]
# A controller alone must be able to leave calibration, and a new map is saved
# only after it works: Up, Down, then the bottom button with the new bindings.
CALIBRATION_HOLD_CANCEL = 2.0
CALIBRATION_IDLE = 60
CALIBRATION_CONFIRM = ("up", "down", "select")
CONFIRM_PROMPTS = {"up": "Up", "down": "Down", "select": "the bottom face button"}
EVENT_LOG_LIMIT = 1024 * 1024


def mark_activity(process):
    """Tell the automatic-sleep service whether a launched game or app is running."""
    marker = (Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
              / f"game-room-{os.getuid()}" / "activity.json")
    try:
        if isinstance(getattr(process, "pid", None), int):
            save_json(marker, {"pid": process.pid, "time": time.time()})
        else:
            marker.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


class Home(Gtk.Window):
    def __init__(self, fullscreen=False, keyboard_only=False):
        fonts.register()
        super().__init__(title="Game Room")
        display = self.get_display()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        area = monitor.get_workarea()
        initial_width = area.width if fullscreen else min(1120, area.width)
        compact = initial_width < 1300
        self.shelf_columns = 2 if compact else 4
        self.set_default_size(min(1120, area.width), min(900, area.height))
        self.set_position(Gtk.WindowPosition.CENTER)
        Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
        css = Gtk.CssProvider()
        css.load_from_path(str(PACKAGE / "style.css"))
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.base = private_dir(Path.home() / ".config/game-room")
        self.shelf = Shelf(self.base)
        self.played_entry = None
        self.history_origin = self.save_history
        self.probe_running = False
        self.resume_key = None
        self.resume_return_page = None
        self.input_device = None
        self.used_keyboard = False
        self.focused_control = None
        self.exit_reason = "window-close"
        self.event("started", pid=os.getpid())
        self.mapping_path = self.base / "controllers.json"
        # A damaged settings file is set aside; Game Room must still open on the TV.
        self.mappings = load_json_or_default(self.mapping_path, {})
        if not isinstance(self.mappings, dict):
            self.mappings = {}
        self.names = load_json_or_default(self.base / "display-names.json", {})
        if not isinstance(self.names, dict):
            self.names = {}
        self.devices = []
        self.assignments = {}
        self.primary_controller = pads.primary_preference()
        self.identify_slot = None
        self.calibration = None
        self.calibrated_at = 0
        self.calibration_neutral = True
        self.navigation = Navigation()
        self.repeat_source = None
        self.repeat_action = None
        self.worker = None
        self.view = "home"
        self.external_seen = False
        self.launch_return = self.home
        self.back_action = self.home
        self.adapter = LaunchAdapter(self.launch_state)
        self.shutdown_pending = False
        self.poll_source = None
        self.exit_prompt = None
        self.steam_wanted_until = 0.0  # Steam on the streaming PC starts only while someone is choosing a Steam game.
        self.steam_stream = False
        self.exit_guard_allowed = False
        self.launch_title = None
        self.force_quit_source = None
        self.text_keyboard = None
        self.focus_memory = {}
        self.rendered_view = None
        self.pointer_process = None
        # Cabinet layout: marquee header, CRT screen holding the page, control panel below.
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.get_style_context().add_class("cabinet")
        if compact:
            outer.get_style_context().add_class("compact")
        self.cabinet = outer
        self.add(outer)
        marquee = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        marquee.get_style_context().add_class("marquee")
        outer.pack_start(marquee, False, False, 0)
        def bulbs():
            strip = Gtk.Box()
            strip.set_size_request(-1, 14)
            strip.get_style_context().add_class("bulbs")
            return strip
        marquee.pack_start(bulbs(), False, False, 0)
        header = Gtk.Box(spacing=32)
        header.get_style_context().add_class("marquee-row")
        marquee.pack_start(header, False, False, 0)
        marquee.pack_start(bulbs(), False, False, 0)
        heading = Gtk.Label(label="Game Room", xalign=0)
        heading.get_style_context().add_class("brand")
        header.pack_start(heading, False, False, 0)
        self.player = Gtk.Label(label=settings.player_name(), xalign=1)
        self.player.get_style_context().add_class("player")
        self.player.set_ellipsize(Pango.EllipsizeMode.END)
        self.player.set_max_width_chars(18)
        header.pack_end(self.player, False, False, 0)
        self.status = Gtk.Label(label="Checking controllers…", xalign=0)
        self.status.set_line_wrap(True)
        self.status.get_style_context().add_class("muted")
        header.pack_start(self.status, False, False, 0)
        connection_box = Gtk.Box(spacing=10)
        connection_box.get_style_context().add_class("status-pill")
        connection_box.set_valign(Gtk.Align.CENTER)
        self.connection_light = Gtk.Label(label="●")
        self.connection_light.get_style_context().add_class("status-light")
        connection_box.pack_start(self.connection_light, False, False, 0)
        self.connection = Gtk.Label(xalign=0)
        self.connection.set_line_wrap(True)
        self.connection.get_style_context().add_class("stream-status")
        connection_box.pack_start(self.connection, False, False, 0)
        header.pack_start(connection_box, False, False, 0)
        # The Steam light is about the streaming PC; without one there is nothing to show.
        connection_box.set_no_show_all(settings.stream_pc() is None)
        self.steam_light = steam_remote.Light()
        self.host_start_allowed = None
        self.keyboard_only = keyboard_only
        self.set_light(steam_remote.YELLOW, f"{settings.server_name()} · checking Steam…")
        self.refresh_connection()
        self.connection_timer = GLib.timeout_add_seconds(15, self.refresh_connection)
        # Controller navigation covers the screen and the control panel together.
        self.nav_root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.pack_start(self.nav_root, True, True, 0)
        crt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        crt.get_style_context().add_class("crt")
        self.nav_root.pack_start(crt, True, True, 0)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        crt.pack_start(scroll, True, True, 0)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        scroll.add(self.content)
        panel = Gtk.Box(spacing=28)
        if compact:
            panel.set_orientation(Gtk.Orientation.VERTICAL)
            panel.set_spacing(8)
        panel.get_style_context().add_class("control-panel")
        self.nav_root.pack_end(panel, False, False, 0)
        self.panel_buttons = Gtk.Box(spacing=24)
        if compact:
            self.panel_buttons.set_halign(Gtk.Align.CENTER)
        panel.pack_start(self.panel_buttons, False, False, 0)
        self.footer = Gtk.Label(xalign=0.5 if compact else 1)
        self.footer.set_line_wrap(True)
        self.footer.set_justify(Gtk.Justification.CENTER if compact else Gtk.Justification.RIGHT)
        self.footer.get_style_context().add_class("footer")
        panel.pack_end(self.footer, True, True, 0)
        self.update_footer()
        self.connect_after("set-focus", self.focus_control)
        self.connect("key-press-event", self.key)
        self.connect("notify::is-active", self.focus_changed)
        self.connect("destroy", self.close)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.terminate)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.terminate)
        self.home()
        self.show_all()
        if fullscreen:
            self.fullscreen()
        if keyboard_only:
            self.status.set_text("Keyboard")
        else:
            self.worker = ControllerWorker(self.dispatch)
            # Start Steam quietly in the background so Steam cards open quickly.
            if self.stream_allowed():
                def prestart():
                    try:
                        from .startup import local_session
                        from .steam_session import prestart_silently
                        # Only on the TV's own session, never RDP or a test display.
                        if local_session(os.environ, os.getuid()):
                            prestart_silently()
                    except Exception:
                        pass
                threading.Thread(target=prestart, name="game-room-steam-prestart", daemon=True).start()

    def refresh_connection(self):
        if self.adapter.state in (State.ACTIVE, State.STARTING):
            return True
        if not self.stream_allowed():
            self.probe_running = False
            self.set_light(steam_remote.OFF, f"Streaming from {settings.server_name()} isn't set up")
            self.set_resume(None)
            return True
        if self.probe_running:
            return True
        token = self.probe_running = object()
        def check():
            if self.host_start_allowed is None:
                # Start Steam on the streaming PC only from the TV's own session, never RDP or tests.
                try:
                    from .startup import local_session
                    self.host_start_allowed = not self.keyboard_only and bool(local_session(os.environ, os.getuid()))
                except Exception:
                    self.host_start_allowed = False
            light, message = self.steam_light.check(self.host_start_allowed,
                                                    time.monotonic() < getattr(self, "steam_wanted_until", 0))
            candidate = None
            try:
                key = resume.verified()
                if key:
                    candidate = (key, resolve(key).title)
            except Exception:
                pass
            GLib.idle_add(done, light, message, candidate)
        def done(light, message, candidate):
            if self.probe_running is not token or not self.connection.get_parent():
                return False
            self.probe_running = False
            self.set_light(light, settings.server_name() + " · " + message)
            self.set_resume(candidate)
            return False
        threading.Thread(target=check, daemon=True).start()
        return True

    def want_steam(self):
        """Someone is choosing a Steam game: let the light start Steam on the streaming PC now."""
        asleep = time.monotonic() >= self.steam_wanted_until
        self.steam_wanted_until = time.monotonic() + 15 * 60
        if asleep and self.stream_allowed():
            self.refresh_connection()

    def note_steam_stream(self, ended):
        def send():
            try:
                steam_remote.note_stream(ended)
            except Exception as error:  # Steam simply stays open; nothing else depends on this note.
                GLib.idle_add(lambda: self.event("steam-stream-note-failed", ended=ended, error=type(error).__name__) and False)
        threading.Thread(target=send, name="game-room-steam-note", daemon=True).start()

    def set_resume(self, candidate):
        returning = self.resume_return_page is not None and self.resume_return_page is getattr(self, "page_token", None)
        self.resume_return_page = None
        changed = candidate != self.resume_key
        self.resume_key = candidate
        if self.adapter.state in (State.ACTIVE, State.STARTING):
            return
        if candidate and returning:
            self.home()
            self.buttons[0].grab_focus()
        elif changed and self.view == "home":
            self.home()

    def check_returned_stream(self):
        self.probe_running = False
        self.resume_return_page = self.page_token
        self.refresh_connection()

    def resume_stream(self, key, title):
        try:
            entry = resolve(key)
        except (ValueError, OSError) as error:
            self.message("Session unavailable", str(error))
            return
        self.played_entry = (key, title) if entry.game else None
        self.launch([*entry.argv, "--resume"], return_to=self.home, title=entry.title, exit_hint=entry.detail)

    def set_light(self, light, text):
        self.connection.set_text(text)
        for widget in (self.connection_light, self.connection):
            style = widget.get_style_context()
            for name in (steam_remote.GREEN, steam_remote.YELLOW, steam_remote.RED, steam_remote.OFF):
                (style.add_class if name == light else style.remove_class)(name)

    def stream_allowed(self):
        return streaming_ready()

    def page(self, title, detail="", back=None):
        focus = self.get_focus()
        if isinstance(focus, Gtk.Button) and self.rendered_view in (
                "home", "browse", "retro", "steam", "stream", "together", "local-games", "gamecube",
                "dreamcast", "playstation2", "classic-pc", "champion-collection", "champion-titles", "favorites", "recent", "confirm",
                "find-results", "find-letter", "browse-systems", "system-titles"):
            self.focus_memory[self.rendered_view] = getattr(focus, "entry_id", focus.get_label())
        self.page_token = object()
        self.rendered_view = self.view
        self.event("page", title=title)
        if self.text_keyboard:
            self.text_keyboard.clear()
            self.text_keyboard = None
        self.cancel_repeat()
        self.calibration = None
        self.diagram = None
        self.identify_slot = None
        self.back_action = back or self.home
        if self.view in SERVICE_VIEWS:
            self.cabinet.get_style_context().add_class("service")
        elif self.view not in NEUTRAL_VIEWS:
            self.cabinet.get_style_context().remove_class("service")
        for widget in self.content.get_children() + self.panel_buttons.get_children():
            widget.destroy()
        self.buttons = []
        self.text(title, "title")
        if detail:
            self.text(detail)

    def text(self, text, style=None):
        label = Gtk.Label(label=text, xalign=0)
        label.set_line_wrap(True)
        label.set_max_width_chars(85)
        if style:
            label.get_style_context().add_class(style)
        self.content.pack_start(label, False, False, 0)
        return label

    def button(self, label, callback, color="plain", parent=None, position=None):
        button = Gtk.Button(label=label)
        button.get_style_context().add_class(color)
        def activate(widget):
            widget.grab_focus()
            callback()
        button.connect("clicked", activate)
        if parent is not None:
            parent.attach(button, *position)
        else:
            button.get_child().set_xalign(0)
            button.get_child().set_line_wrap(True)
            button.get_child().set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.content.pack_start(button, False, False, 0)
        self.buttons.append(button)
        return button

    def ready(self):
        self.content.show_all()
        self.panel_buttons.show_all()
        if self.buttons:
            label = self.focus_memory.get(self.view)
            next((b for b in self.buttons if getattr(b, "entry_id", b.get_label()) == label), self.buttons[0]).grab_focus()

    def home(self):
        if self.adapter.state in (State.ACTIVE, State.STARTING):
            return
        self.view = "home"
        self.page("What do you want to play?")
        if settings.backup_drive() and not backup_drive_mounted():
            self.text("Backup drive not mounted · games still work, but saves are not being backed up. "
                      "Menu → Diagnostics explains how to fix it.", "warning")
        if self.resume_key:
            key, title = self.resume_key
            self.button("Resume " + title, lambda: self.resume_stream(key, title), "primary").entry_id = "resume"
        shelves = self.read_shelf()
        if shelves["recent"]:
            self.game_row("Recently played", "recent", shelves["recent"])
        if shelves["favorites"]:
            self.game_row("Favorites", "favorites", shelves["favorites"])
        if not shelves["favorites"] and not shelves["recent"]:
            picks = {"local:apotris": "Apotris", "local:supertux": "SuperTux"}
            if self.stream_allowed():
                for game in settings.steam_games()[:2]:
                    picks["steam:" + game["appid"]] = game["title"]
            self.game_row("Your library", "", picks)
        grid = Gtk.Grid(column_spacing=24)
        self.panel_buttons.pack_start(grid, False, False, 0)
        for i, (label, fn, color) in enumerate((("Browse all games", self.browse, "panel-yellow"),
                                                 ("Play together", self.together, "panel-coral"),
                                                 ("Menu", self.menu, "panel-lilac"))):
            self.button(label, fn, color, grid, (i, 0, 1, 1))
        self.ready()
        self.sync_input()

    def game_row(self, title, kind, entries):
        self.text(title, "shelf-title")
        grid = Gtk.Grid(column_spacing=12)
        grid.set_column_homogeneous(True)
        self.content.pack_start(grid, False, False, 0)
        shown = list(entries.items())[:4]
        columns = self.shelf_columns
        for i in range(len(shown), columns):  # Keep a lone game at normal tile width.
            grid.attach(Gtk.Box(), i, 0, 1, 1)
        for i, (key, title) in enumerate(shown):
            try:
                resolve(key)
                action = couch.action_name(key)
            except (OSError, ValueError):
                action = "Unavailable · Game options"
            def options(key=key, title=title):
                self.open_entry(key, title, self.home)
            def play(key=key, title=title, options=options):
                try:
                    entry = resolve(key)
                except (OSError, ValueError):
                    options()
                    return
                self.play_entry(key, entry, self.home)
            row, column = divmod(i, columns)
            tile = self.button(title, play, "game-card", grid, (column, row * 2, 1, 1))
            tile.entry_id = kind + ":" + key
            tile.options = options
            tile.remove(tile.get_child())
            face = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            tile.add(face)
            art = couch.artwork(key)
            picture = (Gtk.Image.new_from_pixbuf(art) if art else
                       Gtk.Image.new_from_icon_name("applications-games", Gtk.IconSize.DIALOG))
            picture.set_size_request(-1, 110)
            face.pack_start(picture, False, False, 0)
            name = Gtk.Label(label=title)
            name.set_line_wrap(True)
            name.set_lines(2)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            name.set_max_width_chars(18)
            name.set_justify(Gtk.Justification.CENTER)
            face.pack_start(name, True, True, 0)
            when = couch.played_label(getattr(self, "played_times", {}).get(key))
            if when:
                stamp = Gtk.Label(label=when)
                stamp.get_style_context().add_class("card-played")
                face.pack_start(stamp, False, False, 0)
            tile.get_accessible().set_name(title)
            hint = Gtk.Label(label=action)
            hint.set_line_wrap(True)
            hint.set_justify(Gtk.Justification.CENTER)
            hint.get_style_context().add_class("card-action")
            hint.set_opacity(0)
            grid.attach(hint, column, row * 2 + 1, 1, 1)
            tile.action_hint = hint
        if kind and len(entries) > 4:
            self.button("See all " + ("favorites" if kind == "favorites" else "recent games"),
                        lambda: self.collection(kind))

    def cover_grid(self, items, back):
        """Library pages: cover tiles, four across. A tile opens the game's page."""
        grid = Gtk.Grid(column_spacing=12, row_spacing=12)
        grid.set_column_homogeneous(True)
        self.content.pack_start(grid, False, False, 0)
        columns = self.shelf_columns
        for i in range(len(items), columns):  # A short list keeps normal tile width.
            grid.attach(Gtk.Box(), i, 0, 1, 1)
        tiles = []
        for i, (key, title, label) in enumerate(items):
            row, column = divmod(i, columns)
            tile = self.button(title, lambda key=key, title=title: self.open_entry(key, title, back),
                               "game-card", grid, (column, row, 1, 1))
            tile.entry_id = key
            tile.remove(tile.get_child())
            face = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            tile.add(face)
            art = couch.artwork(key)
            picture = (Gtk.Image.new_from_pixbuf(art) if art else
                       Gtk.Image.new_from_icon_name("applications-games", Gtk.IconSize.DIALOG))
            picture.set_size_request(-1, 110)
            face.pack_start(picture, False, False, 0)
            name = Gtk.Label(label=label)
            name.set_line_wrap(True)
            name.set_lines(2)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            name.set_max_width_chars(18)
            name.set_justify(Gtk.Justification.CENTER)
            face.pack_start(name, True, True, 0)
            tile.get_accessible().set_name(title)
            tiles.append(tile)
        return tiles

    def browse(self):
        self.view = "browse"
        self.page("Browse all games", back=self.home)
        for label, fn in (("Find a game", self.find_games), ("Browse by system · PC, consoles, Steam", self.browse_systems),
                          ("Steam games", self.steam), (settings.server_name() if settings.stream_pc() else "Streaming PC", self.stream),
                          ("Retro games", self.retro), ("Free local games", self.local_games),
                          ("Classic PC", self.classic), ("Favorites", lambda: self.collection("favorites", self.browse)),
                          ("Recently played", lambda: self.collection("recent", self.browse))):
            self.button(label, fn)
        self.button("Back", self.home)
        self.ready()

    def browse_systems(self):
        self.view = "browse-systems"
        self.page("Browse by system", f"PC, streamed games and every console with games on this {settings.computer_name()}.", self.browse)
        def loaded(catalog):
            self.search_titles, self.search_unavailable = catalog or ([], ["Game library"])
            if self.search_unavailable:
                self.text("Couldn’t read " + ", ".join(self.search_unavailable) + ".", "warning")
            for system, count in game_search.systems(self.search_titles):
                self.button(f"{system} · {count} game" + ("s" if count != 1 else ""),
                            lambda system=system: self.system_games(system, focus_first=True)).entry_id = "system:" + system
            if not self.search_titles:
                self.text("No games found.")
            self.button("Back", self.browse)
            self.ready()
        self.load_list(lambda: game_search.catalog(self.stream_allowed()), loaded)

    def system_games(self, system, offset=0, focus_first=False):
        if system == "Steam":
            self.want_steam()
        titles = game_search.on_system(getattr(self, "search_titles", []), system)
        self.view = "system-titles"
        self.page(system, back=self.browse_systems)
        def here():
            self.system_games(system, offset)
        count = len(titles)
        end = min(offset + 12, count)
        self.text(f"{offset + 1}–{end} of {count}" if count else "No games found.", "muted")
        shown = self.cover_grid([(title.key, title.name, title.name) for title in titles[offset:end]], here)
        if count > 36:
            self.button("Jump to letter · A–Z", lambda: self.system_letters(system, titles))
        if end < count:
            self.button("Next page", lambda: self.system_games(system, end, True))
        if offset:
            self.button("Previous page", lambda: self.system_games(system, offset - 12, True))
        self.button("Back", self.browse_systems)
        self.ready()
        if focus_first:
            (shown or self.buttons)[0].grab_focus()

    def system_letters(self, system, titles):
        self.view = "find-letter"
        self.page(system + " · jump to letter", back=lambda: self.system_games(system))
        firsts = {}
        for i, title in enumerate(titles):  # Titles are sorted by name, so this is each letter's first page.
            firsts.setdefault(title.initial, i)
        grid = Gtk.Grid(column_spacing=6, row_spacing=6, column_homogeneous=True)
        self.content.pack_start(grid, False, False, 0)
        for i, (letter, first) in enumerate(sorted(firsts.items())):
            self.button(letter, lambda first=first: self.system_games(system, first, True),
                        parent=grid, position=(i % 7, i // 7, 1, 1))
        self.button("Back", lambda: self.system_games(system))
        self.ready()

    def find_games(self):
        self.view = "find-loading"
        self.page("Find a game", back=self.browse)
        self.focus_memory.pop("find-results", None)
        self.focus_memory.pop("find-letter", None)
        def loaded(catalog):
            self.search_titles, self.search_unavailable = catalog or ([], ["Game library"])
            self.search_results()
        self.load_list(lambda: game_search.catalog(self.stream_allowed()), loaded)

    def search_results(self, query="", initial="", offset=0, focus_first=False):
        matches = game_search.matches(self.search_titles, query, initial)
        self.view = "find-results"
        self.page("Find a game", back=self.browse)
        def here():
            self.search_results(query, initial, offset)
        self.button("Edit search" if query else "Search by title",
                    lambda: self.search_keyboard(query, here))
        self.button("Jump to letter · A–Z", lambda: self.search_letters(here))
        if query or initial:
            self.button("Show all games", lambda: self.search_results(focus_first=True))
        if self.search_unavailable:
            self.text("Couldn’t read " + ", ".join(self.search_unavailable) + ".", "warning")
        count = len(matches)
        end = min(offset + 12, count)
        scope = f"“{query}” · " if query else (f"{initial} · " if initial else "")
        if count:
            self.text(f"{scope}{offset + 1}–{end} of {count}", "muted")
        else:
            self.text(scope + ("No matches. Try a shorter title." if query else "No games found."))
        result_buttons = []
        for title in matches[offset:end]:
            button = self.button(f"{title.name} · {title.system}",
                                 lambda title=title: self.open_entry(title.key, title.name, here))
            button.entry_id = title.key
            result_buttons.append(button)
        if end < count:
            self.button("Next page", lambda: self.search_results(query, initial, end, True))
        if offset:
            self.button("Previous page", lambda: self.search_results(query, initial, offset - 12, True))
        self.button("Back", self.browse)
        self.ready()
        if focus_first:
            (result_buttons or self.buttons)[0].grab_focus()

    def search_keyboard(self, query, back):
        self.view = "find-keyboard"
        self.page("Search by title", back=back)
        keyboard = self.text_keyboard = TextKeyboard(
            lambda text: self.search_results(text.strip(), focus_first=True), back, query, search=True)
        keyboard.entry.set_placeholder_text("Game title")
        keyboard.entry.get_accessible().set_name("Game title")
        self.content.pack_start(keyboard, False, False, 0)
        self.buttons.extend(keyboard.buttons)
        summary = self.text("", "muted")
        def preview(entry):
            found = game_search.matches(self.search_titles, entry.get_text())
            count = len(found)
            label = f"{count} {'match' if count == 1 else 'matches'}"
            if found and entry.get_text().strip():
                label += " · " + found[0].name
            summary.set_text(label if count else "No matches. Try a shorter title.")
        keyboard.entry.connect("changed", preview)
        preview(keyboard.entry)
        self.button("Back", back)
        self.ready()

    def search_letters(self, back):
        self.view = "find-letter"
        self.page("Jump to letter", back=back)
        initials = sorted({title.initial for title in self.search_titles})
        grid = Gtk.Grid(column_spacing=6, row_spacing=6, column_homogeneous=True)
        self.content.pack_start(grid, False, False, 0)
        for i, letter in enumerate(initials):
            self.button(letter, lambda letter=letter: self.search_results(initial=letter, focus_first=True),
                        parent=grid, position=(i % 7, i // 7, 1, 1))
        self.button("Back", back)
        self.ready()

    def focus_control(self, window, widget):
        for control, active in ((self.focused_control, False), (widget, True)):
            if isinstance(control, Gtk.Button):
                style = control.get_style_context()
                if active:
                    style.add_class("focused-control")
                else:
                    style.remove_class("focused-control")
                if hasattr(control, "action_hint"):
                    control.action_hint.set_opacity(1 if active else 0)
        self.focused_control = widget
        self.update_footer()

    def update_footer(self):
        options = hasattr(self.get_focus(), "options")
        searching = self.view == "find-keyboard"
        if self.input_device:
            mapping = self.mappings.get(self.input_device.guid, {})
            labels = [couch.control_hint(mapping.get(k), d) for k, d in
                      (("select", "Bottom button"), ("back", "Right button"), ("menu", "Start"))]
            menu_action = "Show results" if searching else ("Game options" if options else "Menu")
            text = f"D-pad   Move     {labels[0]}   Select     {labels[1]}   Back     {labels[2]}   {menu_action}"
        else:
            text = "Arrows   Move     Enter   Show results     Esc   Back" if searching else "Arrows   Move     Enter   Select     Esc   Back"
            if options:
                text += "     I   Game options"
        self.footer.set_text(text)

    def play_entry(self, key, entry, back):
        if key.startswith("steam:") or key == "stream:steam":
            self.want_steam()
        self.played_entry = (key, entry.title) if entry.game else None
        self.launch(entry.argv, return_to=back, manual_return=False, title=entry.title, exit_hint=entry.detail)

    def message(self, title, detail, back=None):
        self.view = "message"
        self.page(title, detail, back)
        self.button("Back", self.back_action)
        self.ready()

    def together(self):
        self.view = "together"
        self.page("Play together", f"Progress belongs to {settings.player_name()} in this desktop session.", self.home)
        games = local_games.CATALOG
        at_once = [g for g in games if g.get("players", 1) >= 2 and g.get("simultaneous")]
        turns = [g for g in games if g not in at_once and
                 (g.get("taking_turns") or (g.get("players", 1) >= 2 and not g.get("simultaneous")))]
        self.text("Two players at once", "shelf-title")
        if len(self.devices) < 2:
            self.text("Connect a second controller for two-player games. Check player order in Menu → Controllers.", "muted")
        for game in at_once:
            self.button(f"{game['title']} · {game['kind']} · 2 players",
                        lambda game=game: self.open_local_game(game, self.together))
        self.text("Take turns", "shelf-title")
        self.text("Pass the controller between turns.", "muted")
        for game in turns:
            self.button(game["title"] + " · " + game["kind"], lambda game=game: self.open_local_game(game, self.together))
        self.button("Back", self.home)
        self.ready()

    def local_games(self):
        self.game_collection("local-games", "Free local games",
                             f"Installed on this {settings.computer_name()}. These games work without a streaming PC. "
                             f"Progress belongs to {settings.player_name()} in this desktop session.",
                             lambda game: game["collection"] == "local")

    def game_collection(self, view, title, detail, include):
        self.view = view
        parent = self.home if view == "together" else self.browse
        self.page(title, detail, parent)
        back = {"together": self.together, "local-games": self.local_games, "retro": self.retro}[view]
        for game in local_games.CATALOG:
            if include(game):
                self.button(game["title"] + " · " + game["kind"], lambda game=game: self.open_local_game(game, back))
        if view == "retro":
            if (Path.home() / ".local/share/game-room/content" / CHAMPION_DIRECTORY).is_dir():
                self.button("TurboGrafx-16 Champion Collection", self.champion_collection)
            self.button("Nintendo GameCube · Dolphin", self.gamecube)
            self.button("Sega Dreamcast · Flycast", self.dreamcast)
            self.button("PlayStation 2 · PCSX2", self.playstation2)
            self.button("Browse existing RetroArch library", self.retro_browse)
        self.button("Back", parent)
        self.ready()

    def open_local_game(self, game, back):
        self.open_entry("local:" + game["id"], game["title"], back)

    def read_shelf(self):
        try:
            shelves = self.shelf.read()
            self.played_times = shelves.get("played", {})
            return shelves
        except (OSError, ValueError, KeyError, TypeError):
            self.text("Game preferences unavailable. Other libraries are available.")
            return {"favorites": {}, "recent": {}}

    def collection(self, kind, parent=None):
        parent = parent or self.home
        self.view = kind
        self.page("Favorites" if kind == "favorites" else "Recently played", back=parent)
        entries = self.read_shelf()[kind]
        for key, title in entries.items():
            try:
                resolve(key)
                label = title
            except (OSError, ValueError):
                label = title + " · unavailable"
            self.button(label, lambda key=key, title=title: self.open_entry(
                key, title, lambda: self.collection(kind, parent))).entry_id = key
        if not entries:
            self.text("Pin a game from its launch screen." if kind == "favorites"
                      else "Games appear here after play.")
        self.button("Back", parent)
        self.ready()

    def open_entry(self, key, title, back):
        if key.startswith("steam:") or key == "stream:steam":
            self.want_steam()
        if self.view not in ("game-controls", "confirm"):
            self.focus_memory.pop("confirm", None)
        self.view = "confirm"
        try:
            entry = resolve(key)
        except (OSError, ValueError) as error:
            entry = None
            detail = "Unavailable · " + str(error)
        else:
            title, detail = entry.title, entry.detail
        self.page(title, detail, back)
        try:
            free = shutil.disk_usage(Path.home()).free / 1024**3
        except OSError:
            free = None
        if free is not None and free < SSD_MINIMUM_GIB:
            self.text(f"Only {free:.1f} GiB free on this {settings.computer_name()}. Saves can fail when the disk is full; "
                      "ask a parent to free space before a long session.", "warning")
        def reopen():
            self.open_entry(key, title, back)
        def play():
            try:
                current = resolve(key)
            except (OSError, ValueError):
                reopen()
                return
            self.play_entry(key, current, back)
        resume = picture = set_aside = None
        try:
            if entry and key.startswith("local:"):
                resume = local_resume_state(key.removeprefix("local:"))
                picture = local_resume_picture(resume)
                set_aside = lambda: local_start_over(key.removeprefix("local:"))
            elif entry and key.startswith("ps2:"):
                disc = ps2_library.LIBRARY / key.removeprefix("ps2:")
                resume = ps2_library.resume_state(disc)
                picture = ps2_library.resume_picture(resume)
                set_aside = lambda: ps2_library.start_over(disc)
        except (OSError, ValueError):
            resume = None
        if resume:
            from datetime import datetime
            when = datetime.fromtimestamp(resume.stat().st_mtime).strftime("%b %d · %H:%M")
            if picture:
                try:
                    from gi.repository import GdkPixbuf
                    image = Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(str(picture), 360, 240, True))
                    image.set_halign(Gtk.Align.START)
                    self.content.pack_start(image, False, False, 0)
                except GLib.Error:
                    pass
            self.text(f"Where you left off · {when}", "muted")
            def fresh():
                try:
                    set_aside()
                except OSError as error:
                    self.message("Couldn’t start over", str(error), reopen)
                    return
                play()
            self.button("Resume", play, "primary")
            self.button("Start over · your resume point is kept", fresh)
            self.button("Controls", lambda: self.game_controls(key, entry, reopen))
            if key == "stream:" + heroic.SANDS:
                self.button("Read manual", lambda: self.sands_manual(reopen))
        elif entry:
            cover = couch.artwork(key, (400, 300))
            if cover:
                image = Gtk.Image.new_from_pixbuf(cover)
                image.set_halign(Gtk.Align.START)
                self.content.pack_start(image, False, False, 0)
            self.button(couch.action_name(key), play, "primary")
            self.button("Controls", lambda: self.game_controls(key, entry, reopen))
            if key == "stream:" + heroic.SANDS:
                self.button("Read manual", lambda: self.sands_manual(reopen))
        if entry and key.startswith("steam:"):
            from . import stream_report
            last = next(((path, row) for path, row in stream_report.records() if row.get("game") == key), None)
            if last:
                path, row = last
                self.text("Last session · " + stream_report.save_status(row))
                self.button("Check save and connection status", lambda: self.session_report(path, reopen))
        pinned = key in self.read_shelf()["favorites"]
        if entry or pinned:
            def pin():
                try:
                    self.shelf.update("favorites", key, title, remove=pinned)
                except (OSError, ValueError):
                    self.message("Couldn’t save favorite", "Check the private library index and available space.", back)
                    return
                reopen()
            self.button("Remove from favorites" if pinned else "Add to favorites", pin).entry_id = "pin"
        game = self.save_profile(key)
        if game:
            self.game_backup(game, reopen)
        self.button("Back", back)
        self.ready()

    def save_profile(self, key):
        if key == "local:super-mario-bros-3":
            return recovery.store.NES
        if key == "stream:" + heroic.SANDS:
            return recovery.store.SANDS
        if key == "stream:minecraft":
            return recovery.store.WORLD
        if key.startswith("gamecube:"):
            try:
                if disc_id(Path(resolve(key).argv[-1])) == recovery.store.GCI_ID:
                    return recovery.store.GCI
            except (OSError, ValueError):
                pass
        return None

    def game_backup(self, game, reopen):
        label = self.text("Checking last verified backup…", "muted")
        def show_history():
            self.history_origin = reopen
            self.save_job(game, "list")
        self.button("Save history", show_history)
        def fetch():
            try:
                latest = recovery.perform(game, "latest")
                text = ("Last verified backup · " + self.save_time(latest) if latest else
                        "No verified backup available")
            except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
                text = ("Save backups are off · choose a backup drive in Game Room settings" if not settings.backup_drive()
                        else "Backup drive not mounted · saves are not being backed up" if not backup_drive_mounted()
                        else "Backup history unavailable · " + str(error))
            def update():
                if label.get_parent():
                    label.set_text(text)
                return False
            GLib.idle_add(update)
        threading.Thread(target=fetch, daemon=True).start()

    @staticmethod
    def save_time(record):
        from datetime import datetime
        return datetime.fromisoformat(record["created"]).astimezone().strftime("%b %d, %Y · %H:%M")

    def game_controls(self, key, entry, back):
        from .game_guides import guide
        from configparser import Error as IniError
        from xml.etree.ElementTree import ParseError
        self.view = "game-controls"
        try:
            ordered = Home.ordered_controllers(self)
            device = ordered[0] if ordered else None
            heading, rows = guide(key, entry, device)
            if device:
                heading = heading.replace(device.name, Home.controller_name(self, device), 1)
        except (OSError, ValueError, ParseError, IniError, AttributeError):
            heading, rows = "Controller profile unverified", ["Check the active controls in the game."]
        self.page(entry.title + " controls", heading, back)
        diagram = ControllerDiagram("game", rows)
        self.content.pack_start(diagram, False, False, 0)
        if key.startswith(("steam:", "stream:")):
            rows += ["Press both stick buttons together or F10 for stream health."]
        bindings = self.text("\n".join(rows))
        if key == "stream:curseforge":
            host = self.text("Checking Loconautics’ in-game bindings…", "muted")
            def update_keys(text, updated):
                if host.get_parent():
                    host.set_text(text)
                    if updated:
                        bindings.set_text("\n".join(updated))
                        diagram.set_step("game", updated)
                return False
            def lookup():
                from .game_guides import loconautics_keys, streamed
                try:
                    keys = loconautics_keys()
                    text = "Loconautics · " + "  ·  ".join(f"{name} = {key.removeprefix('key.')}" for name, key in keys.items())
                    GLib.idle_add(update_keys, text, streamed(Path.home(), keys) + [rows[-1]])
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    GLib.idle_add(update_keys, "Loconautics host bindings unverified.", None)
            threading.Thread(target=lookup, daemon=True).start()
        if key.startswith("steam:"):
            appid = key.split(":")[1]
            # Launch through the adapter so Game Room stops reading the controller
            # while Steam's configurator has it.
            self.button("Open Steam controller layout", lambda: self.launch(
                ["steam", "steam://currentcontrollerconfig/" + appid + "/"], return_to=back, manual_return=True))
        self.button("Back", back)
        self.ready()

    def classic(self):
        self.view = "classic-pc"
        self.page("Classic PC", "Point-and-click adventures in ScummVM and DOS games in DOSBox. "
                  "Saves stay in Game Room and are backed up.", self.browse)
        self.load_list(pc_classics.games, self.classic_titles)

    def classic_titles(self, games):
        self.cover_grid([(f"pc:{kind}/{folder.name}", folder.name, folder.name + (" · DOS" if kind == "dos" else ""))
                         for kind, folder in games], self.classic)
        if not games:
            self.text("No PC games yet.", "muted")
        self.text(f"Add a game: put its folder in {pc_classics.folder_for('scummvm')} (adventures) "
                  f"or {pc_classics.folder_for('dos')} (DOS games), then refresh.", "muted")
        self.button("Refresh game list", self.classic)
        self.button("Back", self.browse)
        self.ready()

    def sands_manual(self, back):
        self.view = "manual"
        self.page("The Sands of Time · Manual", back=back)
        def show(pages, index=0):
            self.page(f"Manual · {index + 1} of {len(pages)}", back=back)
            loader = GdkPixbuf.PixbufLoader.new_with_type("png")
            loader.write(pages[index])
            loader.close()
            pic = loader.get_pixbuf()
            width = max(500, self.get_allocated_width() - 100)
            height = max(280, self.get_allocated_height() - 290)
            scale = min(width / pic.get_width(), height / pic.get_height(), 1)
            image = pic.scale_simple(int(pic.get_width() * scale), int(pic.get_height() * scale), GdkPixbuf.InterpType.BILINEAR)
            self.content.pack_start(Gtk.Image.new_from_pixbuf(image), True, True, 0)
            if index + 1 < len(pages):
                self.button("Next page", lambda: show(pages, index + 1))
            if index:
                self.button("Previous page", lambda: show(pages, index - 1))
            self.button("Back", back)
            self.ready()
        def loaded(pages):
            if pages:
                show(pages)
            else:
                self.message("Manual unavailable", f"Check the game installation on {settings.server_name()}.", back)
        self.load_list(heroic.manual_pages, loaded)

    def heroic_games(self, series=False):
        self.view = "heroic"
        self.page("Prince of Persia" if series else "GOG games", back=self.stream)
        def reopen():
            self.heroic_games(series)
        def open_game(appid, title):
            self.open_entry("stream:gog-" + appid, title, reopen)
        def show(games):
            if isinstance(games, dict):
                heroic.fetch_art_later(games)  # Covers appear on the shelves from the next visit.
            if series:
                for appid, title in heroic.SERIES.items():
                    if appid in games:
                        self.button(title, lambda k=appid, t=title: open_game(k, t))
                    else:
                        self.text(title + (" · install in Heroic" if isinstance(games, dict) else " · server unavailable"), "muted")
            else:
                for appid, title in sorted(dict(games).items(), key=lambda item: item[1].casefold()):
                    self.button(title, lambda k=appid, t=title: open_game(k, t))
                if not games:
                    self.text("No installed GOG games found.")
            self.button("Refresh", reopen)
            self.button("Back", self.stream)
            self.ready()
        self.load_list(heroic.discover, show)

    def stream(self):
        self.want_steam()
        if streaming_ready():
            self.view = "stream"
            self.page(settings.server_name(), f"{settings.player_name()}’s games · progress is saved on {settings.server_name()}. "
                      "Choose a game or launcher. "
                      "Quit through the game’s menu to return here; Steam save synchronization continues in the background.")
            self.back_action = self.browse
            self.button("Open Steam for streaming", self.stream_steam)
            if remote_games_configured():
                self.button("Prince of Persia", lambda: self.heroic_games(True))
                self.button("GOG games", self.heroic_games)
                for name, label in (("minecraft", "Minecraft"), ("modrinth", "Modrinth · Minecraft mods"),
                                    ("curseforge", "CurseForge · Minecraft modpacks")):
                    self.button(label, lambda name=name, label=label: self.open_entry("stream:" + name, label, self.stream))
            self.button("Streaming controller controls", self.stream_controls)
            self.button(f"Check {settings.server_name()} connection", self.check_stream_connection)
            self.button("Test streaming route", lambda: self.stream_route_tests(self.stream))
            self.button("Stream sessions", lambda: self.stream_sessions(self.stream))
            self.button("Back", self.browse)
            self.ready()
            return
        client = "Streaming software is installed on this desktop. " if steam_link_available() else "Streaming software still needs setup on this desktop. "
        self.message("Streaming PC", client + "Game Room can stream games from another PC in the house "
                     "(Steam, GOG through Heroic, Minecraft). It is optional and isn't set up on this computer. "
                     "See docs/STREAMING.md for the steps.")

    def stream_controls(self):
        self.message("Streaming controller controls",
                     "Menus: use either stick as a mouse pointer; the bottom face button clicks. "
                     "The top face button presses Enter.\n\n"
                     "Minecraft: left stick moves; right stick looks; bottom face button jumps; "
                     "left face button opens inventory. Triggers mine and use; shoulders change hotbar slots. "
                     "Press the left stick to sneak. Press the right stick (R3) to send Z in Minecraft or its menus. "
                     "Right face button or Start pauses / goes back.\n\n"
                     "Hold Back / Select for 1.5 seconds to return to Game Room. "
                     "The host game stays open; save through the game menu before disconnecting. "
                     "RDP uses its own mouse and keyboard.", self.stream)

    def check_stream_connection(self):
        token = self.stream_check_generation = object()
        self.view = "stream-check"
        self.page(f"{settings.server_name()} connection", "Check whether the streaming PC is ready.", self.stream)
        label = self.text("Checking the local network connection…", "muted")
        self.button("Back", self.stream)
        self.ready()
        import threading
        from .stream_client import check_connection
        def update(message):
            if self.view == "stream-check" and self.stream_check_generation is token and label.get_parent():
                label.set_text(message)
            return False
        def check():
            try:
                result = check_connection()
                message = f"{settings.server_name()} is reachable."
                if remote_games_configured():
                    message += (" Its gaming workspace is ready." if result["workspace_ready"] else
                                " Its gaming workspace will start when you open a Minecraft launcher.")
                from .host_readiness import describe
                message += "\n" + describe(result)
            except Exception:
                message = f"{settings.server_name()} could not be reached over the local network. Check that it is on, then try again."
            GLib.idle_add(update, message)
        threading.Thread(target=check, daemon=True).start()

    def stream_steam(self):
        self.open_entry("stream:steam", STREAM["steam"], self.stream)

    def stream_route_tests(self, back):
        from . import stream_link
        self.view = "stream-route"
        self.page("Test streaming route", f"Measure delivery from {settings.server_name()} to this station at 15 Mbps.", back)
        try:
            recent = stream_link.latest_record()
            last = stream_link.summary(recent) if recent else ""
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            last = ""
        if last:
            self.text("Last test", "muted")
            self.text(last)
            if recent.get("stalls"):
                self.button("View last stall timeline", lambda: self.stall_timeline(recent, lambda: self.stream_route_tests(back)))
        for seconds, text in ((30, "Quick test · 30 seconds"), (325, "Sustained test · 5 min 25 sec")):
            self.button(text, lambda seconds=seconds: self.run_route_test(seconds, back))
        self.button("Back", back)
        self.ready()

    def stall_timeline(self, row, back, page=0):
        from . import stream_link
        stalls = row.get("stalls", [])
        self.view = "stream-stalls"
        self.page("Stall timeline", "Times are milliseconds from each clock’s own starting point.", back)
        for s in stalls[page:page + 4]:
            offset = s.get("segment_offset_s", 0)
            point = next(frame for frame in s["frames"] if frame[0] == s["frame"])
            self.text(f"{offset + point[1]/1000:.1f} s · {s['gap_ms']:.1f} ms gap", "prompt")
            self.text(stream_link.stall_text(s))
            self.text("Group     Sent     Kernel arrival     Read\n" + "\n".join(
                f"{frame}     {sent:.1f}     {kernel if kernel is not None else 'unavailable'}     {read:.1f}"
                for frame, sent, kernel, read in s["frames"]))
        if page >= 4:
            self.button("Previous four", lambda: self.stall_timeline(row, back, page - 4))
        if page + 4 < len(stalls):
            self.button("Next four", lambda: self.stall_timeline(row, back, page + 4))
        self.button("Back", back)
        self.ready()

    def stream_sessions(self, back):
        from . import stream_report
        self.view = "stream-sessions"
        self.page("Stream sessions", back=back)
        rows = list(stream_report.records())
        if not rows:
            self.text("Completed sessions appear here after a game streams.")
        for path, row in rows:
            stamp = time.strftime("%b %d %H:%M", time.localtime(row["begin"]))
            self.button(f"{stream_report.title(row)} · {stamp}",
                        lambda path=path: self.session_report(path, lambda: self.stream_sessions(back)))
        self.button("Back", back)
        self.ready()

    def session_report(self, path, back):
        from . import stream_report
        self.view = "stream-summary"
        self.page("Stream session", back=back)
        row = load_json(path, {})
        if not row:
            self.message("Stream session", "This report has expired.", back)
            return
        label = self.text(stream_report.describe(row))
        token = self.page_token
        busy = False

        def refresh():
            nonlocal busy
            if self.page_token is not token or not label.get_parent():
                return False
            if not busy:
                busy = True
                threading.Thread(target=read, daemon=True).start()
            return True

        def read():
            try:
                updated = stream_report.refresh_saved(path)
                message = stream_report.describe(updated)
            except stream_report.ERRORS:
                message = "The session status could not be refreshed."
            GLib.idle_add(show, message)

        def show(message):
            nonlocal busy
            busy = False
            if self.page_token is token and label.get_parent():
                label.set_text(message)
            return False

        if row.get("stalls"):
            self.button("View stall timeline", lambda: self.stall_timeline(row, lambda: self.session_report(path, back)))
        if row["route"] == "steam":
            self.button("Refresh save and connection status", refresh)
            refresh()
            deadline = time.monotonic() + 600
            def poll():
                if time.monotonic() >= deadline or not label.get_parent() or self.page_token is not token:
                    return False
                state = load_json(path, {}).get("steam", {})
                if state.get("exit") == "exited" and state.get("cloud") in ("uploaded", "synced"):
                    return False
                return refresh()
            GLib.timeout_add_seconds(15, poll)
        self.button("Back", back)
        self.ready()

    def completed_stream_report(self, show=True):
        from . import stream_report
        for path, row in stream_report.records():
            if row["launcher"] == getattr(self, "stream_report_pid", None) and row["begin"] >= self.stream_report_start:
                if show:
                    self.session_report(path, self.launch_return)
                else:
                    self.button("View session report", lambda: self.session_report(path, self.launch_return))
                    self.ready()
                break

    def run_route_test(self, seconds, back):
        from . import stream_link

        def again():
            self.stream_route_tests(back)

        self.page("Testing streaming route", f"Sending test traffic for {seconds} seconds…", again)
        label = self.text("Measuring packet loss and gaps between arrivals.")
        cancelled = threading.Event()
        label.connect("destroy", lambda *_: cancelled.set())
        started = time.monotonic()

        def elapsed():
            if cancelled.is_set():
                return False
            label.set_text(f"Elapsed {int(time.monotonic() - started)} seconds · measuring packet loss and arrival gaps")
            return True

        GLib.timeout_add_seconds(1, elapsed)
        self.button("Cancel test", again)
        self.ready()

        def finish(message, record):
            if not cancelled.is_set():
                self.page("Streaming route result", back=again)
                self.text(message)
                if record and record.get("stalls"):
                    self.button("View stall timeline", lambda: self.stall_timeline(record, again))
                self.button("Back to tests", again)
                self.ready()
            return False

        def run():
            record = None
            try:
                record = stream_link.measure(seconds, 26, report=True, cancelled=cancelled.is_set)
                if cancelled.is_set():
                    return
                message = stream_link.summary(record)
            except RuntimeError as error:
                message = str(error)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                message = f"The test could not finish. Check the connection to {settings.server_name()} and retry."
            GLib.idle_add(finish, message, record)
        threading.Thread(target=run, name="game-room-stream-test", daemon=True).start()

    def retro(self):
        self.game_collection("retro", "Retro games", "Nintendo, TurboGrafx-16 and Mega Drive games run locally. "
                             "Existing RetroArch settings and saves remain separate.",
                             lambda game: game["collection"] == "retro")

    def retro_browse(self):
        self.confirm_launch("RetroArch", "This uses your existing RetroArch settings and saves. "
                            "Quit through RetroArch’s menu, then return here.", retro_command, back=self.retro)

    def champion_collection(self):
        self.view = "champion-collection"
        self.page("TurboGrafx-16 Champion Collection", "Choose the first letter of a title.", self.retro)
        self.load_list(champion_games, self.champion_groups)

    def champion_groups(self, images):
        groups = {}
        for filename in images:
            initial = filename[0].upper()
            groups.setdefault(initial if initial in string.ascii_uppercase else "0–9", []).append(filename)
        for initial, filenames in groups.items():
            self.button(initial, lambda initial=initial, filenames=filenames:
                        self.champion_titles(initial, filenames))
        self.button("Back", self.retro)
        self.ready()

    def champion_titles(self, initial, filenames):
        self.view = "champion-titles"
        self.page(f"TurboGrafx-16 Champion Collection · {initial}", back=self.champion_collection)
        for filename in filenames:
            game = {"id": CHAMPION_PREFIX + filename, "title": Path(filename).stem, "collection": "retro"}
            self.button(game["title"], lambda game=game:
                        self.open_local_game(game, lambda: self.champion_titles(initial, filenames)))
        self.button("Back", self.champion_collection)
        self.ready()

    def load_list(self, discover, render):
        token = self.page_token
        hint = self.text("Loading games…")
        self.button("Back", self.back_action)
        self.ready()
        def complete(values, error):
            if self.page_token is token and hint.get_parent():
                self.buttons.pop().destroy()
                hint.destroy()
                if error:
                    self.text("Library unavailable · " + error)
                render(values)
            return False
        def read():
            try:
                values = discover()
                GLib.idle_add(complete, values, "")
            except (OSError, ValueError) as error:
                GLib.idle_add(complete, [], str(error))
        threading.Thread(target=read, daemon=True).start()

    def gamecube(self):
        self.view = "gamecube"
        self.page("Nintendo GameCube", f"Dolphin runs locally. Progress belongs to {settings.player_name()} in this desktop session. "
                  "Save in the game before holding Back / Select for two seconds to return here.", self.retro)
        self.load_list(gamecube_games, self.gamecube_titles)

    def gamecube_titles(self, images):
        items = []
        for image in images:
            title = Path(image.stem).stem if has_nkit_suffix(image) else image.stem
            key = "gamecube:" + image.relative_to(GAMECUBE_LIBRARY).as_posix()
            items.append((key, title, couch.card_title(key)))
        self.cover_grid(items, self.gamecube)
        if not images:
            self.text("No GameCube games added yet. Put ISO, GCM or RVZ game images in " + str(GAMECUBE_LIBRARY) + ".", "muted")
        self.button("Refresh game list", self.gamecube)
        self.button("Dolphin settings · mouse and keyboard", lambda: self.confirm_launch("Dolphin settings",
                    "Uses Game Room’s separate Dolphin settings and memory cards. "
                    "Close Dolphin to return to the GameCube menu.",
                    lambda: [sys.executable, "-m", "game_room.gamecube"], back=self.gamecube))
        self.button("Back", self.retro)
        self.ready()

    def dreamcast(self):
        self.view = "dreamcast"
        self.page("Sega Dreamcast", back=self.retro)
        self.load_list(dreamcast_games, self.dreamcast_titles)

    def dreamcast_titles(self, images):
        self.cover_grid([("local:" + DREAMCAST_PREFIX + str(image), image.stem, couch.card_title("dreamcast:" + image.name))
                         for image in images], self.dreamcast)
        if not images:
            self.text(f"Put CHD, GDI, CDI or CUE images or M3U playlists in {Path.home() / DREAMCAST_DIRECTORY}, "
                      "then refresh the list.", "muted")
        self.button("Refresh game list", self.dreamcast)
        self.button("Back", self.retro)
        self.ready()

    def playstation2(self):
        self.view = "playstation2"
        self.page("PlayStation 2", back=self.retro)
        self.load_list(ps2_library.games, self.playstation2_titles)

    def playstation2_titles(self, images):
        self.cover_grid([("ps2:" + image.relative_to(ps2_library.LIBRARY).as_posix(), image.stem, couch.card_title("ps2:" + image.name))
                         for image in images], self.playstation2)
        if not images:
            self.text(f"Put PS2 disc images in {ps2_library.LIBRARY}, then refresh the list.", "muted")
        bios = ps2_library.BASE / "bios"
        if not any(path.is_file() for path in bios.glob("*")):
            self.text(f"PCSX2 needs a BIOS dump from a PlayStation 2. Put it in {bios}.", "muted")
        self.button("Refresh game list", self.playstation2)
        self.button("PCSX2 settings · mouse and keyboard", lambda: self.confirm_launch(
            "PCSX2 settings", "Close PCSX2 to return to the PlayStation 2 library.",
            lambda: [sys.executable, "-m", "game_room.ps2"], back=self.playstation2))
        self.button("Back", self.retro)
        self.ready()

    def steam(self):
        self.want_steam()
        if not self.stream_allowed():
            self.message("Steam games", f"Streaming from {settings.server_name()} isn't set up yet. See docs/STREAMING.md.")
            return
        self.view = "steam"
        self.page("Steam games", f"Stream from {settings.server_name()}.", self.browse)
        for game in settings.steam_games():
            self.button(game["title"], lambda game=game: self.open_entry("steam:" + game["appid"], game["title"], self.steam))
        self.button(f"Browse Steam on {settings.server_name()}", lambda: self.open_entry("stream:steam", STREAM["steam"], self.steam))
        self.button("Back", self.browse)
        self.ready()

    def confirm_launch(self, title, detail, command, back=None, manual_return=False):
        self.played_entry = None
        self.view = "confirm"
        self.page(title, detail, back)
        self.button("Open " + title, lambda: self.launch(command(), return_to=back, manual_return=manual_return,
                                                         title=title, exit_hint=detail))
        self.button("Back", back or self.home)
        self.ready()

    def ordered_controllers(self):
        return pads.player_order(getattr(self, "devices", []), getattr(self, "input_device", None),
                                 getattr(self, "primary_controller", {}), getattr(self, "assignments", {}))

    def controller_name(self, device):
        preference = getattr(self, "primary_controller", {})
        if pads.preferred([device], preference):
            return preference.get("name") or device.name
        return device.name

    def remember_players(self):
        if self.keyboard_only or os.environ.get("XRDP_SESSION") == "1":
            return
        try:
            pads.remember(Home.ordered_controllers(self), None)
        except OSError:
            pass  # The emulators keep their previous controller choice.

    def sdl_layouts(self, devices):
        """A controller nobody has set up gets SDL's own map for menus (D-pad, bottom button
        selects, right button goes back, Start opens Menu). Calibration can still replace it."""
        for device in devices:
            if device.guid in self.mappings or not device.mapping:
                continue
            layout = navigation_layout(device.mapping, device)
            if layout:
                try:
                    saved = save_layout(self.base, device, dict(layout, source="SDL controller database"))
                    self.mappings = {**self.mappings, **saved}
                except (OSError, ValueError):
                    continue

    def launch(self, argv, return_to=None, manual_return=False, title=None, exit_hint=None):
        self.calibration = None
        self.external_seen = False
        self.launch_return = return_to or self.home
        self.stream_launch = any(arg in ("game_room.steam_session", "game_room.stream_client") for arg in argv)
        if "game_room.steam_session" in argv:
            self.steam_stream = True
            self.note_steam_stream(ended=False)
        self.launch_title = title
        # Streams have their own Back-hold disconnect; settings windows close normally.
        self.exit_guard_allowed = not manual_return and not self.stream_launch and not self.keyboard_only
        Home.remember_players(self)
        self.stream_report_start = time.time()
        self.stream_report_pid = None
        if self.adapter.start(argv, manual_return=manual_return):
            if self.stream_launch and self.adapter.process:
                self.stream_report_pid = self.adapter.process.pid
            self.view = "external"
            if manual_return:
                detail = ("Use its own Quit / Exit controls. "
                          "If this screen is behind it, use Alt+Tab to return. "
                          "Return here when you have finished.")
            elif exit_hint:
                detail = "Starting… Game Room comes back by itself when it closes."
            else:
                detail = "Use the game’s own save and quit controls to return to this collection automatically."
            self.page(title or "Your application is open", detail)
            if exit_hint:
                # Shown while the game loads, so the way out is known before it covers the screen.
                self.text(exit_hint, "prompt")
            if manual_return:
                self.button("I have exited and checked save sync — return", self.adapter.finish)
            self.ready()
            self.poll_source = GLib.timeout_add(1000, self.check_launch)
        self.sync_input()

    def show_exit_prompt(self):
        process = self.adapter.process
        if process is None or process.poll() is not None:
            return
        exit_guard.pause(process.pid)
        title = self.launch_title or "this game"
        window = Gtk.Window(type=Gtk.WindowType.POPUP)
        monitor = Gdk.Display.get_default().get_monitor_at_window(self.get_window()) if self.get_window() else None
        area = monitor.get_geometry() if monitor else None
        if area:
            window.move(area.x, area.y)
            window.set_default_size(area.width, area.height)
        window.get_style_context().add_class("cabinet")
        screen = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, valign=Gtk.Align.CENTER,
                         halign=Gtk.Align.CENTER)
        screen.get_style_context().add_class("crt")
        window.add(screen)
        key = self.played_entry[0] if self.played_entry else ""
        resumable = key.startswith("ps2:") or (key.startswith("local:") and (
            key.removeprefix("local:") in ROM_GAMES or key.removeprefix("local:").startswith((CHAMPION_PREFIX, DREAMCAST_PREFIX))))
        warning = ("A resume point is saved as it closes. Resume continues from here next time." if resumable
                   else "Anything since your last in-game save is lost when it closes.")
        for text, style in ((f"Quit {title}?", "title"), ("The game is paused.", None), (warning, "prompt")):
            label = Gtk.Label(label=text, xalign=0)
            label.set_line_wrap(True)
            label.set_max_width_chars(60)
            if style:
                label.get_style_context().add_class(style)
            screen.pack_start(label, False, False, 0)
        row = Gtk.Box(spacing=24, homogeneous=True)
        screen.pack_start(row, False, False, 12)
        buttons = []
        for label, callback in (("Keep playing", self.keep_playing), ("Quit game", self.quit_game)):
            button = Gtk.Button(label=label)
            button.get_style_context().add_class("plain")
            button.connect("clicked", lambda _, callback=callback: callback())
            row.pack_start(button, True, True, 0)
            buttons.append(button)
        hint = Gtk.Label(label="D-pad choose · A select · B keep playing", xalign=0)
        hint.get_style_context().add_class("muted")
        screen.pack_start(hint, False, False, 0)
        self.exit_prompt = {"window": window, "buttons": buttons, "choice": 0, "pid": process.pid}
        self.exit_prompt_choose(0)
        window.show_all()
        self.event("exit-prompt", title=title)
        self.navigation.reset()
        self.sync_input()

    def exit_prompt_choose(self, index):
        prompt = self.exit_prompt
        prompt["choice"] = index
        for i, button in enumerate(prompt["buttons"]):
            style = button.get_style_context()
            (style.add_class if i == index else style.remove_class)("focused-control")

    def exit_prompt_action(self, action):
        if action in ("left", "right", "up", "down"):
            self.exit_prompt_choose(1 - self.exit_prompt["choice"])
        elif action == "select":
            self.exit_prompt["buttons"][self.exit_prompt["choice"]].clicked()
        elif action == "back":
            self.keep_playing()

    def close_exit_prompt(self):
        prompt, self.exit_prompt = self.exit_prompt, None
        if prompt:
            prompt["window"].destroy()
        self.navigation.reset()
        self.cancel_repeat()
        return prompt

    def keep_playing(self):
        prompt = self.close_exit_prompt()
        if prompt:
            exit_guard.resume(prompt["pid"])
        self.sync_input()

    def quit_game(self):
        prompt = self.close_exit_prompt()
        if not prompt:
            return
        self.adapter.quit_requested = True
        exit_guard.request_quit(prompt["pid"])
        self.event("exit-requested", title=self.launch_title or "")
        if self.view == "external":
            self.text(f"Closing {self.launch_title or 'the game'}…", "muted")
        def force():
            self.force_quit_source = None
            process = self.adapter.process
            if process is not None and process.pid == prompt["pid"] and process.poll() is None:
                exit_guard.force_quit(prompt["pid"])
                self.event("exit-forced", title=self.launch_title or "")
            return False
        if self.force_quit_source:
            GLib.source_remove(self.force_quit_source)
        self.force_quit_source = GLib.timeout_add_seconds(exit_guard.FORCE_AFTER_SECONDS, force)
        self.sync_input()

    def check_launch(self):
        if self.adapter.process and self.played_entry and self.played_entry[0].startswith("stream:gog-"):
            stage = load_json(self.base / "stream-client/launch.json", {})
            if stage.get("pid") == self.adapter.process.pid:
                self.status.set_text(stage["message"])
                self.launch_progress_shown = True
        again = self.adapter.check()
        if not again:
            self.poll_source = None
        return again

    def controller_summary(self):
        devices = getattr(self, "devices", [])
        if getattr(self, "keyboard_only", False) or not devices:
            return "Keyboard"
        if pads.preferred(devices, getattr(self, "primary_controller", {})):
            first = Home.ordered_controllers(self)[0]
            count = f" · {len(devices)} pads" if len(devices) > 1 else ""
            return f"P1 · {Home.controller_name(self, first)}" + count
        return f"{len(devices)} controller" + ("s" if len(devices) != 1 else "")

    def end_steam_stream(self):
        if getattr(self, "steam_stream", False):
            self.steam_stream = False
            Home.note_steam_stream(self, ended=True)

    def clear_launch_progress(self):
        """The header shows launch progress only while a stream starts; then the controller count again."""
        if getattr(self, "launch_progress_shown", False):
            self.launch_progress_shown = False
            self.status.set_text(Home.controller_summary(self))

    def launch_state(self, state, detail):
        mark_activity(getattr(getattr(self, "adapter", None), "process", None) if state == State.ACTIVE else None)
        if state in (State.STARTING, State.ACTIVE):
            if self.worker:
                self.worker.enable(False)
            self.cancel_repeat()
        elif state == State.FAILED:
            Home.clear_launch_progress(self)
            Home.end_steam_stream(self)
            self.played_entry = None
            error_path = self.base / "stream-client/error.json"
            if error_path.exists():
                record = load_json(error_path, {})
                if 0 <= time.time() - record.get("time", 0) < 10:
                    detail = record.get("message", detail)
                error_path.unlink(missing_ok=True)
            self.message("Couldn’t open the application", detail, self.launch_return)
            if getattr(self, "stream_launch", False):
                self.check_returned_stream()
                self.completed_stream_report(show=False)
            self.sync_input()
        elif state == State.IDLE:
            Home.clear_launch_progress(self)
            Home.end_steam_stream(self)
            if self.played_entry and self.played_entry[0].startswith("stream:gog-"):
                stage = load_json(self.base / "stream-client/launch.json", {})
                if not stage.get("streamed"):
                    self.played_entry = None
            if self.played_entry and self.adapter.confirmed_exit:
                key, title = self.played_entry
                try:
                    self.shelf.update("recent", key, title)
                except (OSError, ValueError):
                    self.status.set_text("Recently played could not be saved.")
                self.after_game_exit(key)
            self.played_entry = None
            self.launch_return()
            if getattr(self, "stream_launch", False):
                self.check_returned_stream()
                self.completed_stream_report()
            self.present()
            # Focus can return before check_launch observes the child's exit.
            # Presenting an already active window emits no new focus event.
            self.sync_input()

    def after_game_exit(self, key):
        if key == "local:super-mario-bros-3":
            self.save_job(recovery.store.NES, "auto")
        elif key.startswith("gamecube:"):
            try:
                if disc_id(Path(resolve(key).argv[-1])) == recovery.store.GCI_ID:
                    self.save_job(recovery.store.GCI, "auto")
            except (OSError, ValueError):
                self.last_backup = "GameCube backup pending · disc unavailable."
        # Copy every local game's saves to the backup drive in the background.
        if key.startswith(("local:", "gamecube:", "ps2:", "pc:")):
            self.mirror_saves()

    def mirror_saves(self):
        def run():
            try:
                message = save_mirror.run()
                if save_mirror.succeeded(message):
                    # Then a second copy on Google Drive (at most every 10 minutes).
                    from . import cloud_backup
                    uploaded = cloud_backup.run()
                    if uploaded and not uploaded.startswith("Save backups uploaded"):
                        message += " · " + uploaded
            except Exception as error:
                message = "Save copy pending · " + str(error)
            def show():
                if self.get_realized() and message:
                    self.status.set_text(message)
                return False
            GLib.idle_add(show)
        threading.Thread(target=run, name="game-room-save-mirror", daemon=False).start()


    def save_job(self, game, action, version=None, pin=None, system_auth=False):
        token = self.page_token
        def run():
            try:
                result = recovery.perform(game, action, version, pin, system_auth)
                message = ""
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                result, message = None, "Save recovery pending · " + str(error)
            GLib.idle_add(finish, result, message)
        def finish(result, error):
            if not self.get_realized():
                return False
            if action == "auto":
                self.last_backup = error or result
                self.status.set_text(self.last_backup)
                save_json(self.base / "save-history-status" / (game + ".json"),
                          {"message": self.last_backup, "time": time.time()})
            elif self.page_token is token:
                if action == "list" and not error:
                    self.history_versions(game, result)
                else:
                    self.message("Save history", error or result, self.history_origin)
            return False
        if action != "auto":
            self.view = "save-pending"
            self.page("Save history", "Checking the save and backup HDD…", self.history_origin)
            token = self.page_token
            self.ready()
        threading.Thread(target=run, daemon=False).start()

    def save_history(self):
        self.history_origin = self.save_history
        self.view = "save-history"
        remote = load_json(self.base / "stream-client/backup-status.json", {})
        self.page("Save history", getattr(self, "last_backup", "Verified versions are stored on the backup HDD."), self.menu)
        if remote.get("message"):
            self.text(remote["message"])
        for game in (recovery.store.NES, recovery.store.GCI):
            record = load_json(self.base / "save-history-status" / (game + ".json"), {})
            if record.get("message"):
                self.text(recovery.ENABLED[game] + " · " + record["message"])
        if settings.is_owner():
            for game, title in recovery.ENABLED.items():
                self.button(title, lambda game=game: self.save_job(game, "list"))
        else:
            self.text("Save isolation and access await verification for this account.")
        self.button("Back", self.menu)
        self.ready()

    def history_versions(self, game, rows):
        self.view = "save-versions"
        self.page(recovery.ENABLED[game], "Restoring requires parent authorization and preserves any existing progress.", self.history_origin)
        self.button("Create manual checkpoint", lambda: self.save_job(game, "manual"))
        for version, record in rows:
            if record is None:
                self.text("Damaged backup · " + version[:8] + " · cannot restore", "muted")
                continue
            stamp = self.save_time(record)
            if not record.get("restorable", True):
                self.text(f"{stamp} · {record['type']} · game build unavailable or different · cannot restore", "muted")
                continue
            self.button("Restore " + stamp + " · " + record["type"],
                        lambda version=version, stamp=stamp: self.authorize_restore(game, version, stamp))
        self.button("Back", self.history_origin)
        self.ready()

    def authorize_restore(self, game, version, stamp):
        self.view = "restore-approval"
        back = lambda: self.save_job(game, "list")
        self.page("Restore " + recovery.ENABLED[game], f"Restore the {stamp} version to {settings.player_name()}’s save. "
                  "Any existing progress will be checkpointed before restoring.", back)
        self.button("Cancel", back)
        if recovery.pin_restore_installed(game) and pin_configured():
            self.button("Use parent PIN", lambda: self.enter_text("Parent PIN", lambda pin: self.save_job(
                game, "restore", version, pin), back, secret=True, numeric=True, max_length=12))
        self.button("Authenticate as administrator", lambda: self.save_job(game, "restore", version, system_auth=True))
        self.ready()

    def menu(self):
        if self.adapter.state in (State.ACTIVE, State.STARTING):
            return
        self.view = "menu"
        self.page("Menu")
        self.button("Game Room settings · name, games folder", self.room_settings)
        self.button("Controllers · identify, assign, calibrate", self.controllers)
        self.button("Use desktop with gamepad mouse", self.desktop_pointer)
        self.button("Bluetooth · add or remove a selected device", self.bluetooth)
        self.button("Player names", self.profiles)
        if self.parental_controls_installed():
            self.button("Kids’ daily playtime", self.daily_playtime)
        if settings.backup_drive():
            self.button("Save history", self.save_history)
        if self.parental_controls_installed():
            self.button("Parent PIN and on-screen keyboard", self.parent_controls)
        self.button("Diagnostics", self.diagnostics)
        self.button("Change player", self.change_player)
        self.button("Exit to desktop", self.exit_to_desktop)
        self.button(f"Shut down the {settings.computer_name()}…", self.confirm_shutdown)
        self.button("Back to games", self.home)
        self.ready()

    def desktop_pointer(self):
        if not self.worker:
            self.message("Gamepad mouse", "Use this option on the TV with a calibrated controller connected.", self.menu)
            return
        self.launch([sys.executable, "-m", "game_room.desktop_pointer"], return_to=self.menu)
        if self.adapter.state == State.ACTIVE:
            self.pointer_process = self.adapter.process
            self.iconify()

    def confirm_shutdown(self):
        if self.shutdown_pending or self.adapter.state in (State.STARTING, State.ACTIVE):
            return
        self.view = "shutdown-confirm"
        self.page(f"Shut down the {settings.computer_name()}?",
                  "Save your game and desktop work first. The TV and RDP sessions will close.", self.menu)
        self.button("Cancel", self.menu)
        self.button("Shut down", self.shutdown_confirmed)
        self.ready()

    def shutdown_confirmed(self):
        if (self.view != "shutdown-confirm" or self.shutdown_pending
                or self.adapter.state in (State.STARTING, State.ACTIVE)):
            return
        self.shutdown_pending = True
        self.view = "shutdown-pending"
        self.page(f"Shutting down the {settings.computer_name()}…", "Your desktop sessions will close.", self.menu)
        self.button("Back", self.menu)
        self.ready()

        def completed(error):
            self.shutdown_pending = False
            if error:
                self.message("Couldn’t shut down", error, self.menu)

        request_shutdown(completed)

    def change_player(self):
        profiles = settings.load_personal("profiles.json", {"profiles": []})["profiles"]
        try:
            for profile in profiles:
                pwd.getpwnam(profile["username"])
        except KeyError:
            detail = "Gaming account setup is incomplete. Complete setup before changing players."
        else:
            detail = ("The gaming accounts have been created. Player switching is not enabled yet; "
                      "authentication, approved game access and separate saves still need testing.")
        self.message("Change player", detail, self.menu)

    def bluetooth(self):
        self.view = "bluetooth"
        self.page("Bluetooth controllers", "Use Mint’s Bluetooth manager to select a specific controller, "
                  "pair it, and trust only that device. Removing a device is also available there. "
                  "No devices are paired automatically.", self.menu)
        self.button("Open Bluetooth manager", lambda: self.launch(["blueman-manager"], return_to=self.bluetooth, manual_return=True))
        self.button("Back", self.menu)
        self.ready()

    @staticmethod
    def playtime_policy():
        """The installed policy, else this household's draft; {} when there is neither."""
        for source in (POLICY_PATH, settings.personal_file("playtime.json")):
            try:
                policy = load_json(source, {})
            except (OSError, ValueError):
                continue
            if isinstance(policy, dict) and isinstance(policy.get("children"), dict) and policy["children"]:
                return policy
        return {}

    def playtime_children(self, status):
        """Live status per child, or the installed policy when the timer isn't reporting."""
        draft = self.playtime_policy().get("children", {})
        live = status.get("children", {}) if isinstance(status.get("children"), dict) else {}
        names = list(draft) + [name for name in live if name not in draft]
        return {name: live.get(name) or draft.get(name) for name in names}

    def playtime_timezone(self, status):
        zone = status.get("timezone") or self.playtime_policy().get("timezone") or ""
        return zone.rsplit("/", 1)[-1].replace("_", " ") or "local time"

    def daily_playtime(self):
        self.view = "daily-playtime"
        status = read_status()
        self.page("Kids’ daily playtime", "Time counts while signed into a child gaming account, including menus, "
                  f"games and streaming. Resets at midnight ({self.playtime_timezone(status)} time); "
                  "extra time is for today only.", self.menu)
        self.text("Timer service is active." if status["available"] else
                  "Timer is not active. Complete setup or check the service.", "muted")
        untimed = set(status.get("untimed") or ())
        if status.get("clock_anomaly"):
            self.text("Clock problem detected. After checking the time is right, an adult can run "
                      "sudo /usr/local/bin/game-room-time admin repair-day", "warning")
        children = self.playtime_children(status)
        history = read_playtime_history(status)
        for name, child in children.items():
            if not child:
                self.text(f"{name} · settings unavailable", "muted")
                continue
            heading = child["display_name"]
            if name in untimed:
                heading += " · not being timed (account check failed)"
            elif status["available"]:
                heading += " · " + describe_playtime(child)
                if child.get("exhausted") and child.get("signed_in"):
                    heading += f" · save now ({child['save_grace_remaining']} seconds)"
            self.text(heading, "shelf-title")
            if history and history["children"].get(name):
                from datetime import date
                days = []
                for row in history["children"][name]:
                    label = date.fromisoformat(row["day"]).strftime("%a")
                    extra = f" (+{row['bonus_minutes']})" if row.get("bonus_minutes") else ""
                    days.append(f"{label} {row['used_minutes']}{extra}")
                self.text(("Last 7 days (minutes): " if status["available"] else "Last known 7 days (minutes): ")
                          + " · ".join(days), "muted")
            controls = Gtk.Grid(column_spacing=12)
            controls.set_column_homogeneous(True)
            self.content.pack_start(controls, False, False, 0)
            self.button(f"Change {child['display_name']}’s limits", lambda n=name: self.child_limits(n),
                        parent=controls, position=(0, 0, 1, 1))
            self.button("Give 15 extra minutes today", lambda n=name: self.playtime_admin("grant", n, minutes=15),
                        parent=controls, position=(1, 0, 1, 1))
        self.text("Warnings at 10, 5 and 1 minute before time runs out or bedtime starts, then one minute to save "
                  "before logout. Changes require adult authentication. Adults have no daily limit.", "muted")
        if Path("/etc/pam.d/game-room-child-gate").exists():
            self.text("Child sign-in check is on: kids can’t sign in at bedtime, without time left, or while the timer is off.",
                      "muted")
        controls = Gtk.Grid(column_spacing=12)
        controls.set_column_homogeneous(True)
        self.content.pack_start(controls, False, False, 0)
        self.button("Refresh / show current usage", self.daily_playtime, parent=controls, position=(0, 0, 1, 1))
        self.button("Back", self.menu, parent=controls, position=(1, 0, 1, 1))
        self.ready()

    @staticmethod
    def clock_spinner(minutes):
        spin = Gtk.SpinButton.new_with_range(0, 1425, 15)
        spin.set_wrap(True)
        spin.set_numeric(False)
        spin.set_width_chars(5)  # Room for the whole "20:30".
        def show(widget):
            value = widget.get_value_as_int()
            widget.set_text(f"{value // 60:02d}:{value % 60:02d}")
            return True
        spin.connect("output", show)
        spin.set_value(minutes)
        return spin

    def child_limits(self, name):
        self.view = "child-limits"
        status = read_status()
        child = self.playtime_children(status).get(name)
        if not child:
            self.message("Playtime", "This child’s settings are unavailable.", self.daily_playtime)
            return
        title = child["display_name"]
        self.page(f"{title}’s limits", "On a time field, left/right adjusts it; up/down moves to the next control.",
                  self.daily_playtime)
        features = set(status.get("features") or ())
        default = child.get("default_minutes", child["daily_minutes"])
        def minutes_row(label, value, operation, button):
            row = Gtk.Box(spacing=12)
            row.get_style_context().add_class("time-controls")
            row.pack_start(Gtk.Label(label=label, xalign=0), False, False, 0)
            spin = Gtk.SpinButton.new_with_range(0, 1440, 15)
            spin.set_value(value)
            spin.get_accessible().set_name(f"{title} {label}")
            row.pack_start(spin, False, False, 0)
            self.content.pack_start(row, False, False, 0)
            self.button(button, lambda: self.playtime_admin(operation, name, minutes=spin.get_value_as_int()))
        minutes_row("Minutes every day", default, "set-limit", "Same every day")
        if "weekday-weekend" in features:
            minutes_row("Weekdays (Mon–Fri)", child.get("weekday_minutes") or default, "set-weekday", "Set weekday minutes")
            minutes_row("Weekends (Sat–Sun)", child.get("weekend_minutes") or default, "set-weekend", "Set weekend minutes")
        if "bedtime" in features:
            bedtime = child.get("bedtime") or {}
            def clock_minutes(text, fallback):
                try:
                    hours, minutes = map(int, text.split(":"))
                    return hours * 60 + minutes
                except (AttributeError, ValueError):
                    return fallback
            self.text("Bedtime: " + (f"{bedtime['start']}–{bedtime['end']}" if bedtime else "none"), "shelf-title")
            row = Gtk.Box(spacing=12)
            row.get_style_context().add_class("time-controls")
            row.pack_start(Gtk.Label(label="Starts", xalign=0), False, False, 0)
            start = self.clock_spinner(clock_minutes(bedtime.get("start"), 21 * 60))
            row.pack_start(start, False, False, 0)
            row.pack_start(Gtk.Label(label="Ends", xalign=0), False, False, 0)
            end = self.clock_spinner(clock_minutes(bedtime.get("end"), 7 * 60))
            row.pack_start(end, False, False, 0)
            self.content.pack_start(row, False, False, 0)
            def clock(spin):
                value = spin.get_value_as_int()
                return f"{value // 60:02d}:{value % 60:02d}"
            self.button("Set bedtime", lambda: self.playtime_admin("set-bedtime", name, start=clock(start), end=clock(end)))
            if bedtime:
                self.button("No bedtime", lambda: self.playtime_admin("clear-bedtime", name))
        elif features:
            self.text("Bedtime needs the updated timer.", "muted")
        self.button("Back", self.daily_playtime)
        self.ready()

    def playtime_admin(self, operation, username, minutes=None, start=None, end=None):
        extra = ({"minutes": minutes} if minutes is not None else
                 {"start": start, "end": end} if start is not None else {})
        argv = ([str(minutes)] if minutes is not None else [start, end] if start is not None else [])
        pin_ready = Path(PARENT_HELPER).is_file() and pin_configured() and operation in pin_operations()
        if pin_ready:
            def submit(pin):
                try:
                    validate_pin(pin)
                except ValueError:
                    self.keyboard_error.set_text("Enter 6 to 12 digits, or choose Cancel.")
                    return
                self.parent_request("request", {"pin": pin, "operation": operation, "username": username, **extra},
                                    self.daily_playtime)
            self.enter_text("Parent PIN", submit, self.daily_playtime, secret=True, numeric=True, max_length=12)
            return
        self.playtime_system_auth(operation, username, argv)

    def playtime_system_auth(self, operation, username, values):
        if not Path(HELPER_PATH).is_file():
            self.message("Timer installation needed", "Create the child gaming accounts first, then install the protected "
                         "playtime service in a terminal: " + cli.sudo_hint("install-playtime", "--apply") + ". "
                         "The setup steps are in docs/PLAYTIME.md.", self.daily_playtime)
            return
        try:
            job = Gio.Subprocess.new(["/usr/bin/pkexec", "--disable-internal-agent", HELPER_PATH,
                                      "admin", operation, username, *values],
                                     Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            def completed(process, result):
                try:
                    success, output, error = process.communicate_utf8_finish(result)
                    if not self.get_realized():
                        return
                    if success and process.get_successful():
                        self.message("Playtime updated", "Allowance saved. Use Refresh to check the timer’s current status.", self.daily_playtime)
                    else:
                        self.message("Playtime was not changed", error.strip() or "Adult authentication was canceled.", self.daily_playtime)
                except GLib.Error as error:
                    if self.get_realized():
                        self.message("Playtime was not changed", str(error), self.daily_playtime)
            job.communicate_utf8_async(None, None, completed)
        except GLib.Error as error:
            self.message("Playtime was not changed", str(error), self.daily_playtime)

    def enter_text(self, title, submit, back, text="", secret=False, numeric=False, max_length=128):
        self.view = "text-keyboard"
        self.page(title, "Choose keys with the mouse or D-pad and bottom face button. "
                  "You can also type directly. Enter / Start continues; Back / Esc cancels.", back)
        self.keyboard_error = self.text("", "prompt")
        self.text_keyboard = TextKeyboard(submit, back, text, secret, numeric, max_length)
        self.content.pack_start(self.text_keyboard, False, False, 0)
        self.buttons.extend(self.text_keyboard.buttons)
        self.ready()

    def parent_controls(self):
        self.view = "parent-controls"
        self.page("Parent controls", "The parent PIN approves playtime changes and verified save restores. "
                  "It does not unlock the desktop, Linux accounts or Microsoft sign-in.", self.menu)
        installed = Path(PARENT_HELPER).is_file()
        self.text("Parent PIN is configured." if installed and pin_configured() else "Parent PIN is not set up.")
        state = pin_status()
        if state["failed_attempts"]:
            self.text(f"{state['failed_attempts']} failed PIN attempt"
                      f"{'s' if state['failed_attempts'] != 1 else ''} since the last correct entry.", "warning")
        remaining = state["locked_until"] - time.time()
        if remaining > 0:
            self.text(f"PIN entry locked for {int(remaining // 60) + 1} more minute"
                      f"{'s' if remaining >= 60 else ''}.", "warning")
        self.button("Set or reset parent PIN", self.setup_parent_pin)
        self.button("Try the on-screen keyboard", lambda: self.enter_text("Try the keyboard",
                    lambda _: self.parent_controls(), self.parent_controls, max_length=64))
        self.button("Back", self.menu)
        self.ready()

    def setup_parent_pin(self):
        if not Path(PARENT_HELPER).is_file():
            self.message("Parent PIN installation needed",
                         "The protected helper must be installed once with system authentication. "
                         "In a terminal, run " + cli.sudo_hint("install-parent-controls", "--apply") + ". "
                         "Your PIN will be entered here afterward; do not put it in a terminal command.", self.parent_controls)
            return
        def first(pin):
            try:
                validate_pin(pin)
            except ValueError:
                self.keyboard_error.set_text("Choose 6 to 12 digits.")
                return
            def confirm(again):
                if again != pin:
                    self.text_keyboard.clear()
                    self.keyboard_error.set_text("PINs did not match. Try again, or choose Cancel.")
                    return
                self.parent_request("configure", {"pin": again}, self.parent_controls)
            self.enter_text("Confirm parent PIN", confirm, self.parent_controls, secret=True, numeric=True, max_length=12)
        self.enter_text("Choose a parent PIN", first, self.parent_controls, secret=True, numeric=True, max_length=12)

    def parent_request(self, command, payload, back):
        # Send secrets only over stdin. They never enter argv, event logs or a
        # user-writable PIN database. Clear the entry before authentication.
        self.view = "parent-pending"
        self.page("Parent controls", "Complete system authentication if prompted. Please wait.", back)
        self.ready()
        try:
            job = Gio.Subprocess.new(["/usr/bin/pkexec", "--disable-internal-agent", PARENT_HELPER, command],
                    Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            def completed(process, result):
                try:
                    success, output, error = process.communicate_utf8_finish(result)
                    if not self.get_realized():
                        return
                    if success and process.get_successful():
                        if command == "configure":
                            self.message("Parent PIN updated", "Saved. No keyboard is needed for future PIN entry.", back)
                        else:
                            self.message("Playtime updated", "Allowance saved. Use Refresh to check the timer’s current status.", back)
                    else:
                        self.message("Parent controls were not changed", error.strip() or "Authentication was canceled.", back)
                except GLib.Error:
                    if self.get_realized():
                        self.message("Parent controls were not changed", "The request could not be completed.", back)
            job.communicate_utf8_async(json.dumps(payload), None, completed)
        except GLib.Error:
            self.message("Parent controls were not changed", "The protected helper could not be opened.", back)

    def profiles(self):
        self.view = "profiles"
        self.page("Player names", "Names can change without moving accounts or saves. "
                  "This screen changes display names; it does not switch accounts or log anyone in.", self.menu)
        entries = {}
        for profile in settings.load_personal("profiles.json", {"profiles": []})["profiles"]:
            self.text(f'{profile["role"].title()} · {profile["username"]}')
            entry = Gtk.Entry()
            entry.set_text(self.names.get(profile["id"], profile["display_name"]))
            entry.set_max_length(32)
            self.content.pack_start(entry, False, False, 0)
            entries[profile["id"]] = entry
            def edit(entry=entry, key=profile["id"]):
                # Preserve all unsaved entries across the keyboard page.
                draft = {key: widget.get_text() for key, widget in entries.items()}
                def restore(value=None):
                    self.profiles()
                    for profile_id, widget in self.profile_entries.items():
                        widget.set_text(value if profile_id == key and value is not None else draft[profile_id])
                self.enter_text("Edit player name", restore, restore, entry.get_text(), max_length=32)
            self.button("Edit name with on-screen keyboard", edit)
        self.profile_entries = entries
        problem = self.text("", "prompt")
        def save():
            names = {key: entry.get_text().strip() for key, entry in entries.items()}
            if any(not value for value in names.values()):
                problem.set_text("Every player needs a name. Fill in the empty name, then save again.")
                return
            try:
                save_json(self.base / "display-names.json", names)
            except OSError as error:
                problem.set_text("Couldn’t save names · " + str(error))
                return
            self.names = names
            self.menu()
        self.button("Save display names", save)
        self.button("Back", self.menu)
        self.ready()

    def controllers(self):
        self.view = "controllers"
        self.page("Controllers", "Identify each controller by pressing one of its buttons. "
                  "Player assignments made here override the preferred controller for this session.", self.menu)
        preference = self.primary_controller
        if preference.get("name") and not pads.preferred(self.devices, preference):
            self.text(f'{preference["name"]} · preferred controller · waiting for connection', "muted")
        for slot, device in enumerate(Home.ordered_controllers(self), 1):
            self.text(f'{Home.controller_name(self, device)} · Player {slot}\n'
                      f'USB IDs {device.vendor:04x}:{device.product:04x} · SDL {device.guid}\n'
                      f'{device.axes} axes · {device.buttons} buttons · {device.hats} hats · '
                      f'{"mapped" if device.guid in self.mappings else "calibration needed"}')
        if not self.devices:
            self.text("No gamepad detected. Connect one and this list will refresh.")
        self.identify_label = self.text("Choose a player slot or calibration below.")
        for device in self.devices:
            if find_layout(device):
                self.button(f"Use Steam layout · {Home.controller_name(self, device)}", lambda device=device: self.use_steam_layout(device))
        self.button("View controller button layout", self.controller_layout)
        self.button("Identify and assign Player 1", lambda: self.identify(1))
        self.button("Identify and assign Player 2", lambda: self.identify(2))
        self.button("Calibrate a controller", self.begin_calibration)
        self.button("Back", self.menu)
        self.ready()

    def use_steam_layout(self, device):
        layout = find_layout(device)
        if layout is None:
            self.message("Steam layout unavailable", "The saved Steam layout does not match this controller. "
                         "Your current mapping is unchanged; visual calibration is still available.", self.controllers)
            return
        try:
            self.mappings = save_layout(self.base, device, layout)
        except (OSError, ValueError) as error:
            self.message("Couldn’t use the Steam layout", str(error), self.controllers)
            return
        self.navigation.reset()
        self.cancel_repeat()
        self.controller_layout(device)
        self.text("Steam layout applied: D-pad moves, bottom button selects, right button goes Back, Start opens the menu. "
                  "Steam’s per-game actions and emulator controls remain separate.", "muted")
        self.content.show_all()

    def identify(self, slot):
        self.identify_slot = slot
        self.identify_label.set_text(f"Press a button on the controller for Player {slot}.")

    def begin_calibration(self):
        self.view = "calibration"
        self.page("Map your controller", "Release each control between prompts. "
                  "Keep any physical mode switch in the same position during calibration. "
                  "USB and Bluetooth identities receive separate mappings.", self.controllers)
        self.diagram = ControllerDiagram("identify")
        self.content.pack_start(self.diagram, False, False, 0)
        self.calibration_label = self.text("Press any face button on the controller to identify it.", "prompt")
        self.calibration_feedback = self.text("Follow the highlighted physical position, rather than a button number.", "muted")
        self.text("To stop, hold any button for 2 seconds. The previous mapping is kept.", "muted")
        self.button("Cancel — keep the previous mapping", self.controllers)
        self.calibration = {"device": None, "bindings": {}, "step": 0, "token": self.page_token,
                            "presses": 0, "held": None, "confirm": None}
        self.calibration_neutral = True
        self.calibrated_at = 0
        self.calibration_seen = time.monotonic()
        GLib.timeout_add_seconds(5, self.calibration_idle_check, self.page_token)
        self.ready()

    def calibration_hold_check(self, token, held):
        data = self.calibration
        if data is not None and data.get("token") is token and data.get("held") == held:
            self.cancel_calibration("A button was held to cancel.")
        return False

    def calibration_idle_check(self, token):
        data = self.calibration
        if data is None or data.get("token") is not token:
            return False
        if time.monotonic() - self.calibration_seen > CALIBRATION_IDLE:
            self.cancel_calibration("No controller input for a minute.")
            return False
        return True

    def cancel_calibration(self, reason):
        self.navigation.reset()
        self.message("Calibration cancelled", reason + " The previous mapping was kept.", self.controllers)

    def controller_layout(self, saved_device=None):
        self.view = "controller-layout"
        detail = (f"Mapping saved for {Home.controller_name(self, saved_device)}. " if saved_device else "")
        self.page("Mapping saved" if saved_device else "Controller button layout", detail + "Hold the controller normally and match the physical positions. "
                  "The diagram shows the home controls; emulator and Steam bindings are separate.", self.controllers)
        self.diagram = ControllerDiagram()
        self.content.pack_start(self.diagram, False, False, 0)
        self.button("Calibrate with this visual guide", self.begin_calibration)
        self.button("Back", self.controllers)
        self.ready()

    def calibration_input(self, device, raw):
        data = self.calibration
        self.calibration_seen = time.monotonic()
        if raw[0] == "button" and "token" in data:
            # Any controller can cancel by holding a button, before or after identification.
            if raw[2]:
                data["presses"] += 1
                held = data["held"] = (device.instance, raw[1], data["presses"])
                GLib.timeout_add(int(CALIBRATION_HOLD_CANCEL * 1000), self.calibration_hold_check, data["token"], held)
            elif data["held"] and data["held"][:2] == (device.instance, raw[1]):
                data["held"] = None
        if data["device"] is not None and data["device"].instance != device.instance:
            return
        if not raw[2]:
            self.calibration_neutral = True
            return
        if raw[0] == "hat" and raw[2] not in (1, 2, 4, 8):
            return
        if not self.calibration_neutral or time.monotonic() - self.calibrated_at < 0.3:
            return
        if data["device"] is None:
            if raw[0] != "button":
                return
            data["device"] = device
        elif data["device"].instance != device.instance:
            return
        elif data.get("confirm") is not None:
            self.confirm_calibration(device, raw)
            return
        elif data["step"] >= len(CALIBRATION):
            # Optional left-stick steps: the mapped bottom button skips them.
            if raw[0] == "button":
                if list(raw) == data["bindings"].get("select"):
                    self.finish_calibration(device)
                return
            if raw[0] != "axis" or list(raw) in data["bindings"].values():
                return
            data["bindings"][STICK_CALIBRATION[data["step"] - len(CALIBRATION)][0]] = list(raw)
            data["step"] += 1
        else:
            action = CALIBRATION[data["step"]][0]
            # Residual stick motion must not consume a face-button prompt.
            if action in ("select", "back", "menu") and raw[0] != "button":
                if getattr(self, "calibration_feedback", None):
                    self.calibration_feedback.set_text("Release the sticks, then press the highlighted button.")
                return
            if list(raw) in data["bindings"].values():
                return
            data["bindings"][action] = list(raw)
            data["step"] += 1
        self.calibration_neutral = False
        self.calibrated_at = time.monotonic()
        if getattr(self, "calibration_feedback", None):
            kind, index, value = raw
            self.calibration_feedback.set_text(f"Detected {kind} {index + 1}. Release it before the next action.")
        steps = CALIBRATION + STICK_CALIBRATION
        if data["step"] == len(CALIBRATION) and any(raw[0] == "axis" for raw in
                                                    (data["bindings"][k] for k in ("up", "down", "left", "right"))):
            # Directions are already on a stick; nothing optional to add.
            self.finish_calibration(device)
        elif data["step"] >= len(steps):
            self.finish_calibration(device)
        else:
            action, prompt = steps[data["step"]]
            if data["step"] < len(CALIBRATION):
                self.calibration_label.set_text(f"{data['step'] + 1} / {len(CALIBRATION)} · {prompt}")
            else:
                self.calibration_label.set_text(prompt)
            if getattr(self, "diagram", None):
                self.diagram.set_step(action.removeprefix("stick-"), data["bindings"])

    def finish_calibration(self, device):
        """All steps mapped: prove the new map works before saving it."""
        data = self.calibration
        data["confirm"] = 0
        self.show_confirm_prompt(data)

    def show_confirm_prompt(self, data, retry=False):
        names = ", then ".join(CONFIRM_PROMPTS[action] for action in CALIBRATION_CONFIRM)
        self.calibration_label.set_text(("Not that one. " if retry else "Mapping complete. ") +
                                        f"To save it, press {names}.")
        if getattr(self, "calibration_feedback", None):
            self.calibration_feedback.set_text("Hold any button for 2 seconds to cancel and keep the previous mapping.")
        if getattr(self, "diagram", None):
            self.diagram.set_step(CALIBRATION_CONFIRM[data["confirm"]], data["bindings"])

    def confirm_calibration(self, device, raw):
        data = self.calibration
        self.calibration_neutral = False
        self.calibrated_at = time.monotonic()
        if list(raw) != data["bindings"].get(CALIBRATION_CONFIRM[data["confirm"]]):
            data["confirm"] = 0
            self.show_confirm_prompt(data, retry=True)
            return
        data["confirm"] += 1
        if data["confirm"] < len(CALIBRATION_CONFIRM):
            if getattr(self, "diagram", None):
                self.diagram.set_step(CALIBRATION_CONFIRM[data["confirm"]], data["bindings"])
            return
        mappings = {**self.mappings, device.guid: data["bindings"]}
        try:
            save_json(self.mapping_path, mappings)
        except OSError as error:
            self.navigation.reset()
            self.message("Mapping not saved", f"The new mapping could not be saved ({error.strerror or error}). "
                         "The previous mapping was kept.", self.controllers)
            return
        self.mappings = mappings
        self.event("calibrated", guid=device.guid)
        self.navigation.reset()
        self.controller_layout(saved_device=device)

    def diagnostics(self):
        self.view = "diagnostics"
        self.page("Station diagnostics", "Current session and hardware status", self.menu)
        disk = os.statvfs(Path.home())
        self.text(f'User: {pwd.getpwuid(os.getuid()).pw_name}\n'
                  f'Display: {os.environ.get("XDG_SESSION_TYPE", "unknown")}\n'
                  f'Controllers: {len(self.devices)}\n'
                  f'Home disk free: {disk.f_bavail * disk.f_frsize / 1024**3:.1f} GiB\n'
                  "Check this computer's setup any time with: game-room doctor")
        from . import cloud_backup
        drive = settings.backup_drive()
        if drive is None:
            self.text("Save backups: off · choose a backup drive in Menu → Game Room settings.", "muted")
        elif backup_drive_mounted():
            self.text(f"Backup drive {drive}: mounted · " + save_mirror.last_status()
                      + ("\n" + cloud_backup.last_status() if settings.cloud_remote() else ""))
        else:
            self.text(f"Backup drive {drive}: NOT mounted. Save backups are paused. Mount the drive "
                      "(on the desktop, or with sudo mount), then reopen this page.", "warning")
        summary = self.text("Checking system and memory…", "muted")
        def check():
            try:
                from .system_preflight import collect, summarize
                text = summarize(collect())
            except Exception as error:
                text = "System check unavailable · " + str(error)
            def show():
                if summary.get_parent():
                    summary.set_text(text)
                return False
            GLib.idle_add(show)
        threading.Thread(target=check, daemon=True).start()
        if self.stream_allowed():
            self.button("Test streaming route", lambda: self.stream_route_tests(self.diagnostics))
            self.button("Stream sessions", lambda: self.stream_sessions(self.diagnostics))
        self.button("Back", self.menu)
        self.ready()

    def dispatch(self, kind, value, generation):
        GLib.idle_add(self.controller_event, kind, value, generation)

    def controller_event(self, kind, value, generation):
        if kind == "exit-hold":
            if self.exit_guard_allowed and self.adapter.state == State.ACTIVE and not self.exit_prompt:
                self.show_exit_prompt()
            return False
        if kind != "error" and self.worker and (generation != self.worker.generation or not self.worker.enabled):
            return False
        if kind == "error":
            self.status.set_text("Controller input unavailable: " + value + " · retrying · mouse and keyboard available")
            self.schedule_worker_restart()
        elif kind == "devices":
            self.worker_failures = 0
            old = {device.instance for device in self.devices}
            self.devices = value
            self.sdl_layouts(value)
            current = {device.instance for device in value}
            self.assignments = {slot: key for slot, key in self.assignments.items()
                                if isinstance(key, tuple) or key in current}
            if old != current:
                self.navigation.reset()
                self.cancel_repeat()
                if self.calibration and self.calibration["device"] and self.calibration["device"].instance not in current:
                    self.message("Controller disconnected", "Reconnect, then restart calibration. The previous mapping was kept.", self.controllers)
                elif self.view == "controllers":
                    self.controllers()
            if self.input_device and self.input_device not in value:
                self.input_device = None
                self.update_footer()
            if self.input_device is None and not self.used_keyboard and len(value) == 1:
                self.input_device = value[0]
                self.update_footer()
            self.status.set_text(Home.controller_summary(self))
        elif kind == "raw":
            instance, raw = value
            device = next((device for device in self.devices if device.instance == instance), None)
            if not device:
                return False
            if self.calibration is not None:
                self.calibration_input(device, raw)
            elif self.identify_slot and raw[0] == "button" and raw[2]:
                slot = self.identify_slot
                key = pads.assignment_key(device)
                self.assignments = {s: value for s, value in self.assignments.items() if value != key and s != slot}
                self.assignments[slot] = key
                self.status.set_text(Home.controller_summary(self))
                self.controllers()
            else:
                action = self.navigation.action(instance, raw, self.mappings.get(device.guid, {}))
                if self.repeat_source and (instance, raw[0], raw[1]) == self.repeat_key:
                    if raw[2] != self.repeat_value:
                        self.cancel_repeat()
                if action:
                    if device != self.input_device:
                        self.input_device = device
                        self.update_footer()
                    self.handle_action(action)
                    if action in ("up", "down", "left", "right"):
                        self.start_repeat(action, instance, raw)
        return False

    def schedule_worker_restart(self):
        # The SDL thread ends after an error. Start a fresh one after a pause,
        # backing off so a missing SDL runtime doesn't spin.
        if getattr(self, "worker_restart_source", None):
            return
        self.worker_failures = getattr(self, "worker_failures", 0) + 1
        delay = min(60, 2 ** self.worker_failures)
        def restart():
            self.worker_restart_source = None
            if self.worker is None:
                return False
            self.worker.stop()
            self.worker = ControllerWorker(self.dispatch)
            self.sync_input()
            return False
        self.worker_restart_source = GLib.timeout_add_seconds(delay, restart)

    def start_repeat(self, action, instance, raw):
        self.cancel_repeat()
        self.repeat_action = action
        self.repeat_key = (instance, raw[0], raw[1])
        self.repeat_value = raw[2]
        def begin():
            self.repeat_source = GLib.timeout_add(150, self.repeat)
            return False
        self.repeat_source = GLib.timeout_add(400, begin)

    def repeat(self):
        if not self.is_active() or self.adapter.state == State.ACTIVE:
            self.repeat_source = None
            return False
        self.handle_action(self.repeat_action)
        return True

    def cancel_repeat(self):
        if self.repeat_source:
            GLib.source_remove(self.repeat_source)
            self.repeat_source = None
        self.repeat_action = None

    def handle_action(self, action):
        if self.exit_prompt:
            self.exit_prompt_action(action)
            return
        if action == "menu" and self.text_keyboard:
            self.text_keyboard.submit()
            return
        focus = self.get_focus()
        if isinstance(focus, Gtk.SpinButton) and action in ("left", "right"):
            direction = Gtk.SpinType.STEP_BACKWARD if action == "left" else Gtk.SpinType.STEP_FORWARD
            focus.spin(direction, focus.get_adjustment().get_step_increment())
            return
        if action in ("up", "down", "left", "right"):
            directions = {"up": Gtk.DirectionType.UP, "down": Gtk.DirectionType.DOWN,
                          "left": Gtk.DirectionType.LEFT, "right": Gtk.DirectionType.RIGHT}
            self.nav_root.child_focus(directions[action])
        elif action == "select":
            focus = self.get_focus()
            if isinstance(focus, Gtk.Button):
                focus.clicked()
        elif action == "back":
            self.back_action()
        elif action == "menu":
            getattr(focus, "options", self.menu)()

    def key(self, _, event):
        self.used_keyboard = True
        if self.input_device:
            self.input_device = None
            self.update_footer()
        if self.view == "home" and event.keyval in (Gdk.KEY_i, Gdk.KEY_I):
            options = getattr(self.get_focus(), "options", None)
            if options:
                options()
                return True
        if event.keyval == Gdk.KEY_F11:
            if self.get_window().get_state() & Gdk.WindowState.FULLSCREEN:
                self.unfullscreen()
            else:
                self.fullscreen()
            return True
        if event.keyval == Gdk.KEY_q and event.state & Gdk.ModifierType.CONTROL_MASK:
            self.exit_reason = "ctrl-q"
            self.destroy()
            return True
        if self.text_keyboard:
            keyboard = self.text_keyboard
            if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                keyboard.submit()
                return True
            if event.keyval == Gdk.KEY_a and event.state & Gdk.ModifierType.CONTROL_MASK:
                keyboard.entry.grab_focus()
                keyboard.entry.select_region(0, -1)
                return True
            if self.get_focus() is not keyboard.entry:
                if event.keyval in (Gdk.KEY_BackSpace, Gdk.KEY_Delete):
                    keyboard.delete()
                    return True
                char = Gdk.keyval_to_unicode(event.keyval)
                modifiers = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
                if char and chr(char).isprintable() and not event.state & modifiers:
                    keyboard.insert(chr(char))
                    return True
        if event.keyval == Gdk.KEY_Escape and self.adapter.state != State.ACTIVE:
            self.back_action()
            return True
        return False

    def focus_changed(self, *_):
        if self.adapter.state == State.ACTIVE and not self.is_active():
            self.external_seen = True
        self.sync_input()

    def sync_input(self):
        returning = (self.adapter.manual_return and self.adapter.state == State.ACTIVE
                     and self.view == "external" and self.external_seen)
        prompt = getattr(self, "exit_prompt", None)
        enabled = bool(prompt) or (
            self.is_active() and (returning or self.adapter.state not in (State.STARTING, State.ACTIVE)))
        if self.worker:
            self.worker.enable(enabled)
            if hasattr(self.worker, "watch"):
                self.worker.watch(not enabled and getattr(self, "exit_guard_allowed", False)
                                  and self.adapter.state == State.ACTIVE)
        if not enabled:
            self.navigation.reset()
            self.cancel_repeat()

    def close(self, *_):
        if getattr(self, "exit_prompt", None):
            self.keep_playing()  # Never leave a game frozen behind a closed Game Room.
        if self.connection_timer:
            GLib.source_remove(self.connection_timer)
        self.event("closed", reason=self.exit_reason)
        if self.pointer_process and self.pointer_process.poll() is None:
            self.pointer_process.terminate()  # Releases only the desktop helper's controller lease.
        if self.text_keyboard:
            self.text_keyboard.clear()
            self.text_keyboard = None
        self.cancel_repeat()
        if self.poll_source:
            GLib.source_remove(self.poll_source)
        if getattr(self, "worker_restart_source", None):
            GLib.source_remove(self.worker_restart_source)
            self.worker_restart_source = None
        if self.worker:
            self.worker.stop()
        Gtk.main_quit()

    def terminate(self):
        self.exit_reason = "termination-signal"
        self.destroy()
        return False

    # --- First run and Game Room settings ------------------------------------------

    def first_run(self):
        """Shown on the TV until settings exist: a name, a games folder, done."""
        self.view = "first-run"
        self.setup = getattr(self, "setup", None) or {"player_name": settings.player_name(), "games_folder": None}
        self.page("Welcome to Game Room", "Two quick choices and you can play: what to call you, and where your "
                  "games are. Both can be changed later in Menu → Game Room settings.", self.first_run)
        self.text("Use the D-pad and bottom button, or the mouse and keyboard.", "muted")
        self.button("Start", self.setup_name, "primary")
        self.button("Exit to desktop", self.exit_to_desktop)
        self.ready()

    def setup_name(self, then=None):
        then = then or self.setup_folder
        back = self.room_settings if then == self.room_settings else self.first_run
        self.view = "room-settings" if back == self.room_settings else "first-run"
        current = (self.setup or {}).get("player_name") if back == self.first_run else settings.player_name()
        self.page("What should Game Room call you?", "Your name appears at the top of the screen.", back)
        def choose(name):
            name = " ".join(str(name).split())[:40]
            if not name:
                return
            if back == self.first_run:
                self.setup["player_name"] = name
            else:
                self.save_room_settings({"player_name": name})
            then()
        self.button(current, lambda: choose(current), "primary")
        self.button("Type a different name", lambda: self.enter_text(
            "What should Game Room call you?", choose, lambda: self.setup_name(then), current, max_length=40))
        self.button("Back", back)
        self.ready()

    def setup_folder(self, then=None):
        then = then or self.setup_done
        back = self.room_settings if then == self.room_settings else self.setup_name
        self.view = "room-settings" if back == self.room_settings else "first-run"
        self.page("Where are your games?", "Game Room reads one folder, with a folder inside for each system: "
                  "PS2, GameCube, Dreamcast, PC/ScummVM and PC/DOS. Folders that already hold games are listed first.",
                  back)
        def choose(folder):
            if back == self.room_settings:
                self.save_room_settings({"games_folder": settings.tidy(folder)}, restart=True)
            else:
                self.setup["games_folder"] = folder
                then()
        for folder in settings.suggested_folders():
            self.button(f"{settings.tidy(folder)} · {settings.describe(folder)}", lambda f=folder: choose(f))
        self.button("Choose another folder…", lambda: self.pick_folder(choose))
        self.button("Back", back)
        self.ready()

    def pick_folder(self, choose):
        dialog = Gtk.FileChooserDialog(title="Choose your games folder", parent=self,
                                       action=Gtk.FileChooserAction.SELECT_FOLDER)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Use this folder", Gtk.ResponseType.OK)
        dialog.set_current_folder(str(Path.home()))
        response, folder = dialog.run(), dialog.get_filename()
        dialog.destroy()
        if response == Gtk.ResponseType.OK and folder:
            choose(Path(folder))

    def setup_done(self):
        folder = self.setup["games_folder"]
        try:
            settings.prepare_folders(folder)
            settings.save({"owner": settings.account(), "player_name": self.setup["player_name"],
                           "games_folder": settings.tidy(folder)})
        except (OSError, ValueError) as error:
            self.message("Couldn’t save the settings", str(error), self.setup_folder)
            return
        self.first_run_ready(folder)

    def first_run_ready(self, folder):
        self.view = "first-run"
        self.page("Game Room is ready", "", self.setup_folder)
        self.text(f"Put games in {folder}, in the folder for each system: PS2 and GameCube disc images, "
                  "Dreamcast images, ScummVM and DOS games in a folder per game under PC.")
        self.text("Extras are optional and off for now: streaming games from another PC, save backups, "
                  "a cloud copy, auto-sleep and parental controls. Turn them on in Menu → Game Room settings.", "muted")
        self.button("Start playing", self.restart, "primary")
        self.button("Stream games from a gaming PC…", lambda: self.extra_streaming(lambda: self.first_run_ready(folder)))
        self.ready()

    def room_settings(self):
        if self.adapter.state in (State.ACTIVE, State.STARTING):
            return
        self.view = "room-settings"
        values = settings.load()
        self.page("Game Room settings", f"Stored in {settings.PATH}.", self.menu)
        self.text(f"Name · {settings.player_name()}\n"
                  f"Games folder · {values['games_folder']} · {settings.describe(settings.games_folder())}\n"
                  f"This computer is called · {settings.computer_name()}")
        self.button("Change name", lambda: self.setup_name(self.room_settings))
        self.button("Change games folder", lambda: self.setup_folder(self.room_settings))
        self.button("Change what this computer is called", self.setup_computer_name)
        self.text("Extras · all optional", "shelf-title")
        for label, state, show in self.extras():
            self.button(f"{label} · {state}", show)
        self.button("Back", self.menu)
        self.ready()

    # --- Optional extras ------------------------------------------------------

    @staticmethod
    def parental_controls_installed():
        return POLICY_PATH.is_file()

    def extras(self):
        """(label, current state, page) for each optional extra."""
        pc = settings.stream_pc()
        drive, remote, sleep = settings.backup_drive(), settings.cloud_remote(), settings.auto_sleep_minutes()
        kids = [child.get("display_name", name) for name, child in self.playtime_policy().get("children", {}).items()]
        return [
            ("Streaming PC", f"{pc['name']}" if pc else "not set up", self.extra_streaming),
            ("Save backups", (f"{drive}" + ("" if backup_drive_mounted() else " · not mounted")) if drive else "off",
             self.extra_backups),
            ("Cloud copy", remote or "off", self.extra_cloud),
            ("Auto-sleep", f"after {sleep} idle minutes" if sleep else "off", self.extra_sleep),
            ("Parental controls", ("on · " + ", ".join(kids)) if self.parental_controls_installed() and kids else "not set up",
             self.extra_parental),
        ]

    def extra_page(self, title, description):
        self.view = "room-settings"
        self.page(title, description, self.room_settings)

    def extra_backups(self):
        self.extra_page("Save backups", "After each game, Game Room copies its saves to a second drive and keeps "
                        "the last 30 versions, so a broken disk or a bad save loses nothing. Choose a drive that "
                        "stays connected.")
        current = settings.backup_drive()
        for drive in settings.mounted_drives():
            try:
                free = os.statvfs(drive)
                detail = f"{free.f_bavail * free.f_frsize / 1024**3:.0f} GiB free"
            except OSError:
                detail = "unavailable"
            mark = " · in use" if drive == current else ""
            self.button(f"{drive} · {detail}{mark}",
                        lambda d=drive: self.save_room_settings({"backup_drive": str(d)}, then=self.extra_backups))
        if not settings.mounted_drives():
            self.text("No extra drive is mounted. Connect one (it appears under /media or /mnt), then reopen this page.",
                      "muted")
        self.button("Off · no save backups" + (" · current" if current is None else ""),
                    lambda: self.save_room_settings({"backup_drive": None, "cloud_copy": None}, then=self.extra_backups))
        self.button("Back", self.room_settings)
        self.ready()

    def extra_cloud(self):
        self.extra_page("Cloud copy", f"Uploads the backup drive’s save copies to one folder, “{settings.CLOUD_FOLDER}”, "
                        "with rclone (Google Drive, Dropbox, OneDrive and others). Nothing else in the cloud is touched.")
        if not settings.backup_drive():
            self.text("Choose a backup drive first: the cloud copy uploads what is on it.", "warning")
            self.button("Save backups", self.extra_backups)
        else:
            from . import cloud_backup
            found = cloud_backup.remotes()
            if not cloud_backup.rclone():
                self.text("rclone is not installed. Install it from your software manager, then reopen this page.",
                          "muted")
            elif not found:
                self.text("No rclone remote is set up yet. On the desktop, run “rclone config” and add one "
                          "(for example Google Drive), then reopen this page.", "muted")
            for remote in found:
                mark = " · in use" if remote == settings.cloud_remote() else ""
                self.button(remote + mark, lambda r=remote: self.save_room_settings({"cloud_copy": r}, then=self.extra_cloud))
            self.button("Off · no cloud copy", lambda: self.save_room_settings({"cloud_copy": None}, then=self.extra_cloud))
        self.button("Back", self.room_settings)
        self.ready()

    def extra_sleep(self):
        self.extra_page("Auto-sleep", "Put this computer to sleep when nobody has used it for a while. It never "
                        "sleeps during a game, a stream, audio, a remote connection or a backup. Takes effect the "
                        "next time Game Room starts.")
        current = settings.auto_sleep_minutes()
        for minutes in settings.AUTO_SLEEP_CHOICES:
            label = "Never" if not minutes else f"After {minutes} idle minutes"
            self.button(label + (" · current" if minutes == current else ""),
                        lambda m=minutes: self.save_room_settings({"auto_sleep_minutes": m}, then=self.extra_sleep))
        self.button("Back", self.room_settings)
        self.ready()

    def extra_parental(self):
        self.extra_page("Parental controls", "Each child gets their own account on this computer with a daily time "
                        "limit and an optional bedtime. Warnings come before time runs out, and a parent PIN gives "
                        "extra time.")
        if self.parental_controls_installed():
            self.button("Kids’ daily playtime", self.daily_playtime)
            self.button("Parent PIN and on-screen keyboard", self.parent_controls)
        else:
            self.text("Setting up needs an administrator: list the children in ~/.config/game-room/playtime.json, "
                      "then run " + cli.sudo_hint("install-playtime", "--apply") + " in a terminal. docs/PLAYTIME.md has the steps.", "muted")
        self.button("Back", self.room_settings)
        self.ready()

    def extra_streaming(self, back=None):
        back = back or self.room_settings
        pc = settings.stream_pc()
        self.extra_page("Streaming PC", "Play the Steam games installed on a more powerful PC on your network, "
                        "streamed to this TV with Steam Remote Play.")
        self.view = "room-settings" if back == self.room_settings else "first-run"
        if pc:
            games = settings.steam_games()
            self.text(f"{pc['name']} · {len(games)} Steam game{'s' if len(games) != 1 else ''} on the shelf")
            state = self.text(f"Checking {pc['name']}…", "muted")
            def check():
                from . import stream_setup
                try:
                    text = stream_setup.check()[1]
                except Exception as error:
                    text = f"Couldn't check {pc['name']} · {error}"
                def show():
                    if state.get_parent():
                        state.set_text(text)
                    return False
                GLib.idle_add(show)
            threading.Thread(target=check, daemon=True).start()
            self.text("After installing games on it, update the shelf in a terminal:\n"
                      + shlex.join(cli.command("setup-streaming", "--refresh-games")), "muted")
        else:
            self.text("To set it up, both computers need Steam signed in to the same account, and the PC needs "
                      "its SSH server turned on (on Ubuntu or Mint: sudo apt install openssh-server).")
            self.text("Then, on this computer, open a terminal and run (with the PC's name or address):\n"
                      + shlex.join(cli.command("setup-streaming")) + " game-pc.local", "muted")
            self.button("Check again", lambda: self.extra_streaming(back))
        self.button("Back", back)
        self.ready()

    def setup_computer_name(self):
        self.view = "room-settings"
        self.page("What is this computer called?", "Used in messages such as “Shut down the computer”.", self.room_settings)
        for name in dict.fromkeys([settings.computer_name(), "computer", "PC", "Mac mini", "gaming PC"]):
            self.button(name, lambda n=name: self.save_room_settings({"computer_name": n}))
        self.button("Type a name", lambda: self.enter_text(
            "What is this computer called?", lambda n: self.save_room_settings({"computer_name": " ".join(n.split())}),
            self.setup_computer_name, settings.computer_name(), max_length=40))
        self.button("Back", self.room_settings)
        self.ready()

    def save_room_settings(self, values, restart=False, then=None):
        try:
            settings.save(values)
        except (OSError, ValueError) as error:
            self.message("Couldn’t save the settings", str(error), then or self.room_settings)
            return
        if restart:
            self.view = "room-settings"
            self.page("Settings saved", "Game Room restarts to read the new games folder.", self.room_settings)
            self.button("Restart Game Room", self.restart, "primary")
            self.button("Back", self.room_settings)
            self.ready()
            return
        self.player.set_text(settings.player_name())
        (then or self.room_settings)()

    def restart(self):
        """Start again in place so every module reads the new settings."""
        self.event("restart", reason="settings")
        argv = [sys.executable, "-m", "game_room.home", *sys.argv[1:]]
        os.execv(sys.executable, argv)

    def exit_to_desktop(self):
        self.exit_reason = "desktop-menu"
        self.destroy()

    def event(self, name, **fields):
        # Lifecycle only: never log raw input, password entry, or Steam secrets.
        # Logging is best effort: a full disk must never stop TV navigation.
        path = self.base / "events.jsonl"
        try:
            if path.stat().st_size > EVENT_LOG_LIMIT:
                os.replace(path, path.with_name("events.previous.jsonl"))
        except OSError:
            pass
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a") as output:
                output.write(json.dumps({"event": name, "time": time.time(), **fields}) + "\n")
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description="Game Room: a couch gaming home for the TV")
    parser.add_argument("--fullscreen", action="store_true")
    parser.add_argument("--keyboard-only", action="store_true", help="Preview remotely without reading the TV controller")
    start_view = parser.add_mutually_exclusive_group()
    start_view.add_argument("--calibrate", action="store_true", help="Open directly at controller calibration")
    start_view.add_argument("--controller-layout", action="store_true", help="Show the visual controller layout")
    start_view.add_argument("--daily-playtime", action="store_true", help="Show the adult daily-playtime settings")
    start_view.add_argument("--steam-library", action="store_true", help="Show the streamed Steam game collection")
    start_view.add_argument("--streaming", action="store_true", help="Show the streaming PC's collection")
    start_view.add_argument("--parent-controls", action="store_true", help="Show parent PIN and on-screen keyboard settings")
    args = parser.parse_args()
    # Development gate: enabling a child account requires enforced OS policy,
    # not simply hiding collection tiles. Config names do not grant privileges.
    if settings.exists() and not settings.is_owner():
        sys.exit(f"Game Room on this computer belongs to the {settings.owner()} account. "
                 "Other accounts can't use it until separate players are supported.")
    runtime_base = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if not runtime_base.is_dir():
        runtime_base = Path("/tmp")
    runtime = private_dir(runtime_base / f"game-room-{os.getuid()}")
    lock = (runtime / display_lock_name(Gdk.Display.get_default().get_name())).open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Game Room is already open in this session.")
    window = Home(args.fullscreen, keyboard_only=args.keyboard_only)
    if not settings.exists():
        window.first_run()
        Gtk.main()
        return window
    if args.calibrate:
        window.begin_calibration()
    elif args.controller_layout:
        window.controller_layout()
    elif args.daily_playtime:
        window.daily_playtime()
    elif args.steam_library:
        window.steam()
    elif args.streaming:
        window.stream()
    elif args.parent_controls:
        window.parent_controls()
    Gtk.main()
    # Hold the top-level Python object through the GTK loop.
    return window


if __name__ == "__main__":
    main()
