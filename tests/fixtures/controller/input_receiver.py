"""Offscreen input receiver for the explicit live controller test."""
import gi
import json
from pathlib import Path
import sys

gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk

path = Path(sys.argv[1])
state = {'events': [], 'held': [], 'buttons': []}
window = Gtk.Window(title='Game Room controller test receiver')
window.set_default_size(900, 700)
area=Gtk.DrawingArea();area.set_can_focus(True);window.add(area)
area.add_events(Gdk.EventMask.KEY_PRESS_MASK | Gdk.EventMask.KEY_RELEASE_MASK |
                  Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK |
                  Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.SCROLL_MASK)

def event(_, e):
    if e.type in (Gdk.EventType.KEY_PRESS, Gdk.EventType.KEY_RELEASE):
        name = Gdk.keyval_name(e.get_keyval()[1])
        down = e.type == Gdk.EventType.KEY_PRESS
        state['events'].append(['key', name, down])
        if down and name not in state['held']: state['held'].append(name)
        if not down and name in state['held']: state['held'].remove(name)
    elif e.type in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE):
        down = e.type == Gdk.EventType.BUTTON_PRESS
        button=e.get_button()[1]
        state['events'].append(['button', button, down])
        if down and button not in state['buttons']: state['buttons'].append(button)
        if not down and button in state['buttons']: state['buttons'].remove(button)
    elif e.type == Gdk.EventType.MOTION_NOTIFY:
        state['events'].append(['motion', round(e.x), round(e.y)])
    elif e.type == Gdk.EventType.SCROLL:
        state['events'].append(['scroll', int(e.get_scroll_direction()[1])])
    state['events'] = state['events'][-1000:]
    path.write_text(json.dumps(state))
    return False

area.connect('event', event)
window.connect('destroy', Gtk.main_quit)
window.show_all()
window.present()
area.grab_focus()
path.write_text(json.dumps(state))
Gtk.main()
