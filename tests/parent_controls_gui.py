"""Real GTK checks with temporary HOME and a mocked privilege boundary."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from game_room.home import Home, Gtk, GLib, Gdk
from types import SimpleNamespace

checks = []
def check(name, ok):
    if not ok:
        raise AssertionError(name)
    checks.append(name)

def drain():
    while Gtk.events_pending():
        Gtk.main_iteration_do(False)

with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
    app = Home(keyboard_only=True)
    drain()
    try:
        app.parent_controls()
        app.buttons[1].clicked()
        keyboard = app.text_keyboard
        check("on-screen keyboard opens from parent controls", app.view == "text-keyboard")
        next(b for b in keyboard.buttons if b.get_label() == "a").clicked()
        next(b for b in keyboard.buttons if b.get_label() == "Shift").clicked()
        next(b for b in keyboard.buttons if b.get_label() == "B").clicked()
        check("pointer buttons type and shift", keyboard.entry.get_text() == "aB")
        keyboard.delete()
        check("delete removes last character", keyboard.entry.get_text() == "a")
        app.handle_action("back")
        check("Back cancels and clears keyboard contents", app.view == "parent-controls" and keyboard.entry.get_text() == "")
        app.profiles()
        app.profile_entries["adult-sam"].set_text("Draft Sam")
        app.buttons[1].clicked()
        check("name keyboard preserves current name", app.text_keyboard.entry.get_text() == "Jordan")
        app.text_keyboard.entry.set_text("New name")
        next(b for b in app.text_keyboard.buttons if b.get_label() == "Continue").clicked()
        check("name edit preserves other unsaved names", app.profile_entries["adult-sam"].get_text() == "Draft Sam"
              and app.profile_entries["adult-jordan"].get_text() == "New name")
        fake_helper = Path(directory) / "helper"
        fake_helper.touch()
        with patch("game_room.home.PARENT_HELPER", str(fake_helper)), patch("game_room.home.pin_configured", return_value=True), \
                patch.object(app, "parent_request") as request, patch.object(app, "playtime_system_auth") as old:
            app.playtime_admin("grant", "game-alex", 15)
            keyboard = app.text_keyboard
            check("playtime asks for masked numeric PIN", not keyboard.entry.get_visibility() and keyboard.numeric)
            for digit in "731926":
                app.key(None, SimpleNamespace(keyval=ord(digit), state=0))
            check("RDP typing works while a keypad button has focus", keyboard.entry.get_text() == "731926")
            app.key(None, SimpleNamespace(keyval=Gdk.KEY_Return, state=0))
            check("RDP Enter submits rather than activating focused digit", request.call_args.args[1]["pin"] == "731926")
            request.reset_mock()
            keyboard.clear()
            for char in "731926":
                next(b for b in keyboard.buttons if b.get_label() == char).grab_focus()
                app.handle_action("select")
            check("synthetic controller selection types digits", keyboard.entry.get_text() == "731926")
            app.handle_action("back")
            check("canceled PIN never calls helper", not request.called and not old.called and keyboard.entry.get_text() == "")
            app.playtime_admin("grant", "game-alex", 15)
            keyboard = app.text_keyboard
            keyboard.entry.set_text("731926")
            next(b for b in keyboard.buttons if b.get_label() == "Continue").clicked()
            check("PIN is bound to the exact requested operation", request.call_args.args[:2] ==
                  ("request", {"pin": "731926", "operation": "grant", "username": "game-alex", "minutes": 15}))
            request.reset_mock()
            app.setup_parent_pin()
            app.text_keyboard.entry.set_text("731926")
            next(b for b in app.text_keyboard.buttons if b.get_label() == "Continue").clicked()
            app.text_keyboard.entry.set_text("000000")
            next(b for b in app.text_keyboard.buttons if b.get_label() == "Continue").clicked()
            check("PIN confirmation mismatch refuses enrollment", not request.called and app.text_keyboard.entry.get_text() == "")
            app.text_keyboard.entry.set_text("731926")
            next(b for b in app.text_keyboard.buttons if b.get_label() == "Continue").clicked()
            check("matched enrollment uses configure boundary", request.call_args.args[:2] == ("configure", {"pin": "731926"}))
        with patch("game_room.home.PARENT_HELPER", str(fake_helper)), patch("game_room.home.pin_configured", return_value=False), \
                patch.object(app, "playtime_system_auth") as old:
            app.playtime_admin("set-limit", "game-robin", 60)
            check("unenrolled PIN retains system authentication", old.call_args.args == ("set-limit", "game-robin", 60))
        app.enter_text("Parent PIN", lambda _: None, app.parent_controls, secret=True, numeric=True)
        keyboard = app.text_keyboard
        keyboard.entry.set_text("731926")
        job = Mock()
        job.communicate_utf8_finish.return_value = (True, "", "")
        job.get_successful.return_value = False
        with patch("game_room.home.Gio.Subprocess.new", return_value=job) as create:
            app.parent_request("request", {"pin": "731926", "operation": "grant", "username": "game-alex", "minutes": 15}, app.daily_playtime)
            check("privileged subprocess never contains PIN in arguments", "731926" not in str(create.call_args.args[0]))
            check("PIN entry cleared before privileged request", keyboard.entry.get_text() == "" and app.text_keyboard is None)
            sent = job.communicate_utf8_async.call_args.args
            check("secret is sent over stdin only", json.loads(sent[0])["pin"] == "731926")
            sent[2](job, Mock())
            check("helper cancellation returns a usable Back path", app.view == "message" and app.buttons[0].get_label() == "Back")
        app.parent_controls()
        log = (Path(directory) / ".config/game-room/events.jsonl").read_text()
        check("lifecycle logs contain no typed secret or player-name text", "731926" not in log and "Draft Sam" not in log)
        print(json.dumps({"passed": True, "checks": checks}, indent=2))
    finally:
        app.destroy()
        drain()
