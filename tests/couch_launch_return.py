"""Isolated GTK + real local runner. Run with a private display and a temporary HOME."""
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from game_room.adapters import State
from game_room.home import GLib, Home
from unittest.mock import patch


def until(test):
    end = time.monotonic() + 6
    while not test() and time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(.01)
    assert test(), "GTK transition timed out"


def click(app, label):
    next(b for b in app.buttons if b.get_label() == label).clicked()


with tempfile.TemporaryDirectory() as temp, patch("game_room.save_mirror.backup_drive_mounted", return_value=False):
    os.environ["HOME"] = temp
    path = Path(temp) / ".local/share/game-room/apps/apotris-4.2.0/Apotris"
    path.parent.mkdir(parents=True)
    def executable(code):
        path.write_text(f"#!/bin/sh\nsleep .15\nexit {code}\n")
        path.chmod(0o700)
    executable(1)
    app = Home(keyboard_only=True)
    app.local_games()
    app.buttons[0].clicked()
    click(app, "Add to favorites")
    app.home()
    click(app, "Browse all games")
    click(app, "Favorites")
    click(app, "Apotris")
    click(app, "Play")
    until(lambda: app.adapter.state == State.FAILED)
    assert not app.shelf.read()["recent"]
    app.back_action()
    assert app.view == "favorites" and app.get_focus().get_label() == "Apotris"
    executable(0)
    click(app, "Apotris")
    click(app, "Play")
    until(lambda: app.adapter.state == State.IDLE)
    assert app.view == "favorites" and app.get_focus().get_label() == "Apotris"
    assert list(app.shelf.read()["recent"]) == ["local:apotris"]
    (app.base / "display-names.json").write_text('{"adult-sam":"Dad"}')
    with patch("game_room.home.Gtk.main_quit"):
        app.destroy()
    app = Home(keyboard_only=True)
    assert app.player.get_text() == "Dad"
    app.buttons[0].grab_focus()
    app.handle_action("left")
    assert app.get_focus() == app.buttons[0]
    app.handle_action("menu")
    assert app.view == "confirm"
    app.handle_action("back")
    assert app.get_focus().entry_id == "recent:local:apotris"
    click(app, "Browse all games")
    click(app, "Recently played")
    click(app, "Apotris")
    click(app, "Controls")
    app.handle_action("back")
    assert app.view == "confirm" and app.get_focus().get_label() == "Controls"
    path.unlink()
    click(app, "Play")
    assert all(b.get_label() != "Play" for b in app.buttons)
    click(app, "Back")
    assert app.get_focus().get_label() == "Apotris · unavailable"
    app.home()
    click(app, "Browse all games")
    click(app, "Favorites")
    click(app, "Apotris · unavailable")
    click(app, "Remove from favorites")
    assert not app.shelf.read()["favorites"]
    app.browse()
    app.resume_return_page = app.page_token
    app.set_resume(("stream:minecraft", "Minecraft"))
    assert app.view == "home" and app.get_focus().get_label() == "Resume Minecraft"
    app.set_resume(None)
    assert all(b.get_label() != "Resume Minecraft" for b in app.buttons)
    from game_room.recovery import store
    app.history_versions(store.NES, [("damaged", None), ("healthy", {"created": "2026-11-29T10:00:00+00:00", "type": "auto"})])
    assert len([b for b in app.buttons if b.get_label().startswith("Restore ")]) == 1
    assert any(getattr(w, "get_text", lambda: "")().startswith("Damaged backup") for w in app.content.get_children())
    app.browse()
    click(app, "Find a game")
    until(lambda: app.view == "find-results")
    assert app.get_focus().get_label() == "Search by title"
    app.handle_action("down")
    app.handle_action("select")
    assert app.view == "find-letter"
    click(app, "A")
    assert app.get_focus().entry_id.startswith("local:")
    click(app, "Show all games")
    click(app, "Next page")
    page_two = app.get_focus().entry_id
    app.handle_action("select")
    app.handle_action("back")
    assert app.get_focus().entry_id == page_two
    click(app, "Search by title")
    assert app.get_focus().get_label() == "q"
    until(lambda: app.get_focus().get_allocated_width() > 1)
    for action in ["down", "select", "up"] + ["right"] * 9 + ["select", "left", "select"]:
        app.handle_action(action)
    assert app.text_keyboard.entry.get_text() == "apo"
    app.handle_action("menu")
    assert app.get_focus().entry_id == "local:apotris"
    click(app, "Edit search")
    assert app.text_keyboard.entry.get_text() == "apo"
    app.handle_action("select")
    app.handle_action("menu")
    assert app.get_focus().get_label() == "Edit search"
    app.handle_action("select")
    click(app, "Delete")
    click(app, "Show results")
    assert app.get_focus().entry_id == "local:apotris"
    executable(0)
    app.handle_action("select")
    click(app, "Play")
    until(lambda: app.adapter.state == State.IDLE)
    assert app.view == "find-results" and app.get_focus().entry_id == "local:apotris"
    with patch("game_room.home.Gtk.main_quit"):
        app.destroy()
print("GTK shelves, game returns, search by controller, A–Z, paging, focus and missing media passed.")
