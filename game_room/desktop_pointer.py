"""Opt-in mouse control from one calibrated gamepad on the physical desktop."""
import ctypes as C
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import struct
import time

from .storage import load_json

EVENT = struct.Struct('llHHi')


def ioc(number, size):
    return 0x80000000 | size << 16 | ord('E') << 8 | number


def bits(data):
    return [i for i in range(len(data)*8) if data[i//8] & (1 << (i%8))]


class Pad:
    """Lease only this controller's evdev node; no keyboard or mouse reads."""
    def __init__(self, device, mapping):
        path = Path(device.path)
        if path.parent != Path('/dev/input') or not path.name.startswith('event'):
            raise ValueError('This controller has no supported event device.')
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        self.grabbed = False
        self.dropped = False
        try:
            _, vendor, product, _ = struct.unpack('4H', fcntl.ioctl(self.fd, ioc(2, 8), bytes(8)))
            if (vendor, product) != (device.vendor, device.product):
                raise ValueError('Controller identity changed; reconnect and retry.')
            keys = bits(fcntl.ioctl(self.fd, ioc(0x21, 96), bytes(96)))
            self.keys = [k for k in keys if k >= 0x120] + [k for k in keys if 0x100 <= k < 0x120]
            if len(self.keys) != device.buttons:
                raise ValueError('Controller button ordering needs calibration.')
            self.buttons = {}
            for action in ('select', 'back', 'menu'):
                kind, index, _ = mapping[action]
                if kind != 'button' or not 0 <= index < len(self.keys):
                    raise ValueError('Calibrate the face buttons and Start first.')
                self.buttons[action] = self.keys[index]
            self.ranges = {}
            for code in (0, 1, 17):
                try:
                    value, low, high, *_ = struct.unpack('6i', fcntl.ioctl(self.fd, ioc(0x40+code, 24), bytes(24)))
                    self.ranges[code] = (low, high)
                except OSError:
                    pass
            if not {0, 1}.issubset(self.ranges):
                raise ValueError('A left analog stick is required for mouse mode.')
            self.refresh()
        except Exception:
            self.close()
            raise

    def refresh(self):
        pressed = set(bits(fcntl.ioctl(self.fd, ioc(0x18, 96), bytes(96))))
        self.state = {(1, key): int(key in pressed) for key in self.keys}
        for code in self.ranges:
            self.state[3, code] = struct.unpack('6i', fcntl.ioctl(self.fd, ioc(0x40+code, 24), bytes(24)))[0]

    def lease(self):
        if self.grabbed:
            return True
        # Leave releases visible to Steam before taking exclusive ownership.
        self.refresh()
        if any(self.state.get((1, key)) for key in self.keys):
            return False
        fcntl.ioctl(self.fd, 0x40044590, 1)
        self.refresh()
        if any(self.state.get((1, key)) for key in self.keys):
            fcntl.ioctl(self.fd, 0x40044590, 0)
            return False
        self.grabbed = True
        return True

    def read(self):
        for _ in range(8):
            try:
                data = os.read(self.fd, EVENT.size*64)
            except BlockingIOError:
                break
            if not data:
                raise OSError('Controller disconnected')
            for offset in range(0, len(data)-EVENT.size+1, EVENT.size):
                _, _, kind, code, value = EVENT.unpack_from(data, offset)
                if kind == 0 and code == 3:
                    self.dropped = True
                elif self.dropped:
                    if kind == 0 and code == 0:
                        self.refresh();self.dropped = False
                elif kind in (1, 3):
                    self.state[kind, code] = value

    def axis(self, code):
        low, high = self.ranges[code]
        return (self.state.get((3, code), (low+high)/2) - (low+high)/2) / max(1,(high-low)/2)

    def close(self):
        if getattr(self, 'fd', None) is not None:
            try:
                if self.grabbed:
                    fcntl.ioctl(self.fd, 0x40044590, 0)
            finally:
                os.close(self.fd);self.fd = None


class Mouse:
    def __init__(self, display):
        self.x, self.t = C.CDLL('libX11.so.6'), C.CDLL('libXtst.so.6')
        self.x.XOpenDisplay.argtypes=[C.c_char_p];self.x.XOpenDisplay.restype=C.c_void_p
        self.x.XFlush.argtypes=self.x.XCloseDisplay.argtypes=[C.c_void_p]
        self.t.XTestFakeRelativeMotionEvent.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_ulong]
        self.t.XTestFakeButtonEvent.argtypes=[C.c_void_p,C.c_uint,C.c_int,C.c_ulong]
        self.d=self.x.XOpenDisplay(display.encode())
        if not self.d:raise RuntimeError('Desktop mouse connection failed.')
        self.held=set()

    def button(self, button, down):
        if down == (button in self.held):return
        self.t.XTestFakeButtonEvent(self.d,button,down,0)
        self.held.add(button) if down else self.held.discard(button)
        self.x.XFlush(self.d)

    def move(self, dx, dy):
        if dx or dy:self.t.XTestFakeRelativeMotionEvent(self.d,dx,dy,0);self.x.XFlush(self.d)

    def wheel(self, direction):
        b=4 if direction<0 else 5
        self.button(b,True);self.button(b,False)

    def close(self):
        for button in tuple(self.held):self.button(button,False)
        self.x.XCloseDisplay(self.d)


class Motion:
    def __init__(self):
        self.remainder=[0.,0.]
        self.scroll_at=0

    def step(self, pad, mouse, dt, now):
        if pad.state.get((1,pad.buttons['menu'])):
            return False
        mouse.button(1,bool(pad.state.get((1,pad.buttons['select']))))
        mouse.button(3,bool(pad.state.get((1,pad.buttons['back']))))
        delta=[]
        for index, code in enumerate((0,1)):
            value=max(-1,min(1,pad.axis(code)))
            strength=max(0,(abs(value)-.22)/.78)
            self.remainder[index]+=math.copysign(strength**1.6*750*min(dt,.05),value)
            pixels=int(self.remainder[index]);self.remainder[index]-=pixels;delta.append(pixels)
        mouse.move(*delta)
        direction=pad.state.get((3,17),0)
        if direction and now>=self.scroll_at:
            mouse.wheel(direction);self.scroll_at=now+.14
        elif not direction:self.scroll_at=0
        return True


def main():
    from .startup import local_session
    from .stream_controls import configured_controller
    if not local_session(os.environ,os.getuid()):
        raise SystemExit('Gamepad mouse is available only on the TV desktop.')
    device=configured_controller()
    if not device:raise SystemExit('Connect and calibrate the controller first.')
    mapping=load_json(Path.home()/'.config/game-room/controllers.json',{})[device.guid]
    pad=Pad(device,mapping);mouse=None
    try:
        import gi
        gi.require_version('Gtk','3.0')
        from gi.repository import Gtk,GLib,Gdk
        css=Gtk.CssProvider();css.load_from_path(str(Path(__file__).with_name('style.css')))
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(),css,Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        mouse=Mouse(os.environ['DISPLAY']);motion=Motion()
        def quit_loop(*_):
            if Gtk.main_level():Gtk.main_quit()
            return False
        window=Gtk.Window(title='Gamepad mouse — Start returns to Game Room')
        window.set_default_size(600,190);window.move(30,30);window.set_keep_above(True)
        box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=12);box.set_border_width(18);window.add(box)
        label=Gtk.Label(label='Release all gamepad buttons to begin.');box.pack_start(label,True,True,0)
        button=Gtk.Button(label='Return to Game Room');button.connect('clicked',quit_loop);box.pack_end(button,False,False,0)
        window.connect('destroy',quit_loop)
        window.connect('key-press-event',lambda _,e: quit_loop() if e.keyval==Gdk.KEY_Escape else False)
        window.show_all()
        clock=[time.monotonic()]
        active=[False]
        def tick():
            try:
                now=time.monotonic();dt=now-clock[0];clock[0]=now
                if not pad.lease():return True
                if not active[0]:
                    label.set_text('Left stick: pointer · Bottom: click · Right: right-click\nD-pad up/down: scroll · Start: return before playing a game')
                    active[0]=True
                pad.read()
                if not motion.step(pad,mouse,dt,now):return quit_loop()
                return True
            except OSError:
                return quit_loop()
        GLib.timeout_add(16,tick)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT,signal.SIGTERM,quit_loop)
        Gtk.main();window.destroy()
    finally:
        try:
            if mouse:mouse.close()
        finally:
            pad.close()


if __name__=='__main__':main()
