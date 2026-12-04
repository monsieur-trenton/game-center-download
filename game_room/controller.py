"""Small SDL2 joystick binding. Raw controls are calibrated by physical position.

SDL owns its event loop in one worker thread. No keyboard/mouse devices are read,
no evdev grabs are made, and polling pauses while the home is inactive, except a
10 Hz check for the exit hold (Back/Select + Start) while a game runs.
"""
import ctypes as C
import ctypes.util
import threading
import time
from dataclasses import dataclass

from . import screen_awake
from .exit_guard import HoldTimer
from .pads import joystick_link


class GUID(C.Structure):
    _fields_ = [("data", C.c_uint8 * 16)]


class Axis(C.Structure):
    _fields_ = [("type", C.c_uint32), ("timestamp", C.c_uint32),
                ("which", C.c_int32), ("axis", C.c_uint8),
                ("padding", C.c_uint8 * 3), ("value", C.c_int16),
                ("padding2", C.c_uint16)]


class Button(C.Structure):
    _fields_ = [("type", C.c_uint32), ("timestamp", C.c_uint32),
                ("which", C.c_int32), ("button", C.c_uint8),
                ("state", C.c_uint8), ("padding", C.c_uint8 * 2)]


class Hat(C.Structure):
    _fields_ = [("type", C.c_uint32), ("timestamp", C.c_uint32),
                ("which", C.c_int32), ("hat", C.c_uint8),
                ("value", C.c_uint8), ("padding", C.c_uint8 * 2)]


class Event(C.Union):
    _fields_ = [("type", C.c_uint32), ("axis", Axis), ("button", Button),
                ("hat", Hat), ("padding", C.c_uint8 * 56), ("align", C.c_uint64)]


@dataclass(frozen=True)
class Device:
    instance: int
    guid: str
    name: str
    path: str
    serial: str
    vendor: int
    product: int
    axes: int
    buttons: int
    hats: int
    mapping: str = ""  # SDL's own gamepad map for this model, when it knows one.
    joystick_link: str = ""


def axis_value(value):
    # Wide dead zone, with neutral reported so held navigation can be cancelled.
    return -1 if value < -20000 else 1 if value > 20000 else 0


def pressed(raw):
    """A button press, or a stick or d-pad pushed away from centre."""
    return bool(raw) and raw[1][2] != 0


def decode(event):
    if event.type == 0x600:
        return event.axis.which, ("axis", event.axis.axis, axis_value(event.axis.value))
    if event.type == 0x602:
        return event.hat.which, ("hat", event.hat.hat, event.hat.value)
    if event.type in (0x603, 0x604):
        return event.button.which, ("button", event.button.button, int(event.type == 0x603))
    return None


class SDL:
    def __init__(self):
        library = ctypes.util.find_library("SDL2-2.0")
        if not library:
            raise RuntimeError("The distribution SDL2 runtime is missing.")
        self.lib = C.CDLL(library)
        signatures = {
            "SDL_Init": (C.c_int, [C.c_uint32]),
            "SDL_Quit": (None, []),
            "SDL_GetError": (C.c_char_p, []),
            "SDL_NumJoysticks": (C.c_int, []),
            "SDL_JoystickOpen": (C.c_void_p, [C.c_int]),
            "SDL_JoystickClose": (None, [C.c_void_p]),
            "SDL_JoystickInstanceID": (C.c_int32, [C.c_void_p]),
            "SDL_JoystickGetGUID": (GUID, [C.c_void_p]),
            "SDL_JoystickName": (C.c_char_p, [C.c_void_p]),
            "SDL_JoystickPath": (C.c_char_p, [C.c_void_p]),
            "SDL_JoystickGetSerial": (C.c_char_p, [C.c_void_p]),
            "SDL_JoystickGetVendor": (C.c_uint16, [C.c_void_p]),
            "SDL_JoystickGetProduct": (C.c_uint16, [C.c_void_p]),
            "SDL_JoystickNumAxes": (C.c_int, [C.c_void_p]),
            "SDL_JoystickNumButtons": (C.c_int, [C.c_void_p]),
            "SDL_JoystickNumHats": (C.c_int, [C.c_void_p]),
            "SDL_WaitEventTimeout": (C.c_int, [C.POINTER(Event), C.c_int]),
            "SDL_PollEvent": (C.c_int, [C.POINTER(Event)]),
            "SDL_SetHint": (C.c_int, [C.c_char_p, C.c_char_p]),
            "SDL_JoystickGetDeviceInstanceID": (C.c_int32, [C.c_int]),
            "SDL_IsGameController": (C.c_int, [C.c_int]),
            "SDL_GameControllerOpen": (C.c_void_p, [C.c_int]),
            "SDL_GameControllerClose": (None, [C.c_void_p]),
            "SDL_GameControllerGetButton": (C.c_uint8, [C.c_void_p, C.c_int]),
            "SDL_GameControllerMappingForGUID": (C.c_void_p, [GUID]),
            "SDL_free": (None, [C.c_void_p]),
        }
        for name, (result, args) in signatures.items():
            function = getattr(self.lib, name)
            function.restype, function.argtypes = result, args
        self.lib.SDL_SetHint(b"SDL_NO_SIGNAL_HANDLERS", b"1")
        self.lib.SDL_SetHint(b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"1")
        # Joystick, game controller (standard Back/Start names for the exit hold) and events.
        if self.lib.SDL_Init(0x200 | 0x2000 | 0x4000) != 0:
            raise RuntimeError(self.lib.SDL_GetError().decode())
        self.handles = {}
        self.pads = {}

    def scan(self):
        current = {self.lib.SDL_JoystickGetDeviceInstanceID(i)
                   for i in range(self.lib.SDL_NumJoysticks())}
        for instance in list(self.handles):
            if instance not in current:
                self.lib.SDL_JoystickClose(self.handles.pop(instance))
                if instance in self.pads:
                    self.lib.SDL_GameControllerClose(self.pads.pop(instance))
        devices = []
        for index in range(self.lib.SDL_NumJoysticks()):
            instance = self.lib.SDL_JoystickGetDeviceInstanceID(index)
            handle = self.handles.get(instance)
            if not handle:
                handle = self.lib.SDL_JoystickOpen(index)
                if not handle:
                    continue
                self.handles[instance] = handle
                if self.lib.SDL_IsGameController(index):
                    pad = self.lib.SDL_GameControllerOpen(index)
                    if pad:
                        self.pads[instance] = pad
            string = lambda value: value.decode(errors="replace") if value else ""
            guid = self.lib.SDL_JoystickGetGUID(handle)
            mapping = self.lib.SDL_GameControllerMappingForGUID(guid)
            mapping_text = ""
            if mapping:
                mapping_text = C.string_at(mapping).decode(errors="replace")
                self.lib.SDL_free(mapping)
            path = string(self.lib.SDL_JoystickPath(handle))
            devices.append(Device(instance, bytes(guid.data).hex(),
                                  string(self.lib.SDL_JoystickName(handle)),
                                  path,
                                  string(self.lib.SDL_JoystickGetSerial(handle)),
                                  self.lib.SDL_JoystickGetVendor(handle),
                                  self.lib.SDL_JoystickGetProduct(handle),
                                  self.lib.SDL_JoystickNumAxes(handle),
                                  self.lib.SDL_JoystickNumButtons(handle),
                                  self.lib.SDL_JoystickNumHats(handle), mapping_text, joystick_link(path)))
        return devices

    def exit_combo_held(self):
        """Back/Select and Start down together on any recognised gamepad."""
        back, start = 4, 6  # SDL_CONTROLLER_BUTTON_BACK, SDL_CONTROLLER_BUTTON_START
        return any(self.lib.SDL_GameControllerGetButton(pad, back) and self.lib.SDL_GameControllerGetButton(pad, start)
                   for pad in self.pads.values())

    def close(self):
        for pad in self.pads.values():
            self.lib.SDL_GameControllerClose(pad)
        self.pads.clear()
        for handle in self.handles.values():
            self.lib.SDL_JoystickClose(handle)
        self.handles.clear()
        self.lib.SDL_Quit()


class ControllerWorker:
    def __init__(self, dispatch, presence=None):
        self.dispatch = dispatch
        # Controller presses keep the desktop from blanking or locking the TV.
        self.presence = presence if presence is not None else screen_awake.Presence()
        self.condition = threading.Condition()
        self.enabled = True
        self.watching = False
        self.stopped = False
        self.generation = 0
        self.thread = threading.Thread(target=self.run, name="game-room-sdl", daemon=True)
        self.thread.start()

    def enable(self, enabled):
        with self.condition:
            if enabled != self.enabled:
                self.generation += 1
            self.enabled = enabled
            self.condition.notify_all()

    def watch(self, watching):
        """While a game runs: check ten times a second for the exit hold, nothing else."""
        with self.condition:
            self.watching = watching
            self.condition.notify_all()

    def stop(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        self.thread.join(timeout=2)

    def run(self):
        sdl = None
        try:
            sdl = SDL()
            previous = None
            active_generation = -1
            last_values = {}
            hold = HoldTimer()
            while True:
                self.presence.expire()
                with self.condition:
                    remaining = self.presence.remaining()
                    if not self.condition.wait_for(lambda: self.enabled or self.watching or self.stopped,
                                                   timeout=None if remaining is None else remaining + 0.1):
                        continue  # Only the screen hold lapsed.
                    if self.stopped:
                        break
                    generation = self.generation
                    watching = self.watching and not self.enabled
                event = Event()
                if watching:
                    # Game input belongs to the game: drain it unread, keep pads current.
                    while sdl.lib.SDL_PollEvent(C.byref(event)):
                        if event.type in (0x605, 0x606):
                            sdl.scan()
                        elif pressed(decode(event)):
                            self.presence.touch()
                    if hold.update(sdl.exit_combo_held(), time.monotonic()):
                        self.dispatch("exit-hold", None, generation)
                    with self.condition:
                        if self.watching and not self.enabled and not self.stopped:
                            self.condition.wait(timeout=0.1)
                    continue
                hold.reset()
                if generation != active_generation:
                    # Discard queued gameplay input on resume; never navigate home
                    # using buttons pressed while another application was active.
                    while sdl.lib.SDL_PollEvent(C.byref(event)):
                        pass
                    active_generation = generation
                    last_values.clear()
                    # A notification queued before focus changed may have been dropped.
                    previous = sdl.scan()
                    self.dispatch("devices", previous, generation)
                # SDL_WaitEventTimeout pumps joystick input every millisecond on
                # this SDL build. A bounded 30 Hz navigation pump avoids that
                # idle cost. No timer or polling runs while the home is inactive.
                for _ in range(256):
                    if not sdl.lib.SDL_PollEvent(C.byref(event)):
                        break
                    if event.type in (0x605, 0x606):
                        devices = sdl.scan()
                        if devices != previous:
                            self.dispatch("devices", devices, generation)
                            previous = devices
                        last_values.clear()
                    raw = decode(event)
                    if raw:
                        instance, (kind, index, value) = raw
                        key = (instance, kind, index)
                        if last_values.get(key) != value:
                            last_values[key] = value
                            if pressed(raw):
                                self.presence.touch()
                            self.dispatch("raw", raw, generation)
                with self.condition:
                    if self.enabled and not self.stopped:
                        self.condition.wait(timeout=0.033)
        except Exception as error:
            self.dispatch("error", str(error), self.generation)
        finally:
            self.presence.stop()
            if sdl:
                sdl.close()


class Navigation:
    """Resolve calibrated bindings. Duplicate events cannot duplicate actions."""
    def __init__(self):
        self.held = {}
        self.last_buttons = {}

    def reset(self):
        self.held.clear()
        self.last_buttons.clear()

    def action(self, instance, raw, mapping, now=None):
        now = time.monotonic() if now is None else now
        kind, index, value = raw
        key = (instance, kind, index)
        previous = self.held.get(key, 0)
        self.held[key] = value
        if not value or previous == value:
            return None
        if kind == "hat" and value not in (1, 2, 4, 8):
            # A diagonal counts as the direction that was just added, so rolling
            # the D-pad from up to up-right moves right.
            added = value & ~previous
            if added not in (1, 2, 4, 8):
                return None
            raw = (kind, index, added)
        action = next((action for action, binding in mapping.items()
                       if isinstance(binding, (list, tuple)) and tuple(binding) == raw), None)
        if action:
            # Optional left-stick bindings navigate like the D-pad.
            action = action.removeprefix("stick-")
        # Direction changes are intentional edges. Debouncing them can drop a
        # quick reversal forever while the stick remains held in the new direction.
        # Held-direction repeats are already bounded by the home repeat timer.
        if action in ("up", "down", "left", "right"):
            return action
        if action and now - self.last_buttons.get(key, float("-inf")) >= 0.12:
            self.last_buttons[key] = now
            return action
        return None
