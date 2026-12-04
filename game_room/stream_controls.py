"""Controller keyboard/mouse profiles scoped to the owned Moonlight window."""
import json
import os
from pathlib import Path
import subprocess
import re
import select
import tempfile
import threading
import time
import xml.etree.ElementTree as E

from .controller import SDL
from . import pads
from .lifecycle import process_family
from .storage import load_json, private_dir

MAPPER = Path.home() / ".local/share/game-room-controller-mapper/squashfs-root/AppRun"


def profile_text(selected=1):
    root = E.Element("gamecontroller", configversion="19", appversion="3.6.2")
    E.SubElement(root, "profilename").text = "Game Room stream controls"
    E.SubElement(root, "keyPressTime").text = "80"
    sets = E.SubElement(root, "sets")

    def bind(parent, tag, index, slots, name=""):
        item = E.SubElement(parent, tag, index=str(index))
        if name:
            E.SubElement(item, "actionname").text = name
        E.SubElement(item, "mousespeedx").text = "24"
        E.SubElement(item, "mousespeedy").text = "24"
        E.SubElement(item, "mousemode").text = "cursor"
        E.SubElement(item, "mouseacceleration").text = "linear"
        E.SubElement(item, "wheelspeedy").text = "4"
        target = E.SubElement(item, "slots")
        for mode, code in slots:
            slot = E.SubElement(target, "slot")
            E.SubElement(slot, "code").text = hex(code) if mode == "keyboard" else str(code)
            E.SubElement(slot, "mode").text = mode

    def recovery(mode):
        bind(mode, "button", 5, [("hold", 1500), ("keyboard", 0x1000021),
                                ("keyboard", 0x1000023), ("keyboard", 0x1000020),
                                ("keyboard", 0x51)], "Hold Back / Select to return to Game Room")

    prince = selected in (4, 5)
    for index, game in ((1, False), (2, True), (4, True), (5, True)):
        if selected != index:
            continue
        mode = E.SubElement(sets, "set", index="1")
        E.SubElement(mode, "name").text = "Minecraft" if game else "Menus"
        for stick_index in (1, 2):
            stick = E.SubElement(mode, "stick", index=str(stick_index))
            E.SubElement(stick, "deadZone").text = "8000"
            E.SubElement(stick, "maxZone").text = "32767"
            E.SubElement(stick, "diagonalRange").text = "45"
            for direction, key, mouse in ((1, 0x57, 1), (3, 0x44, 4), (5, 0x53, 2), (7, 0x41, 3)):
                bind(stick, "stickbutton", direction,
                     [("keyboard", key)] if game and stick_index == 1 else [("mousemovement", mouse)])
        dpad = E.SubElement(mode, "dpad", index="1")
        for direction, key in ((1, 0x1000013), (2, 0x1000014), (4, 0x1000015), (8, 0x1000012)):
            bind(dpad, "dpadbutton", direction, [("keyboard", key)])
        for trigger_index, mouse in ((1, 3), (2, 1)):
            trigger = E.SubElement(mode, "trigger", index=str(trigger_index))
            E.SubElement(trigger, "deadZone").text = "4000"
            E.SubElement(trigger, "maxZone").text = "32767"
            E.SubElement(trigger, "throttle").text = "positivehalf"
            bind(trigger, "triggerbutton", 2, [("mousebutton", mouse)])
        bindings = {1: [("keyboard", 0x20)] if game else [("mousebutton", 1)],
                    2: [("keyboard", 0x1000000)], 3: [("keyboard", 0x45)],
                    4: [("keyboard", 0x1000034)] if game else [("keyboard", 0x1000004)],
                    7: [("keyboard", 0x1000000)], 8: [("keyboard", 0x1000020)],
                    10: [("mousebutton", 4)], 11: [("mousebutton", 5)]}
        if prince:
            mode.find("name").text = "The Sands of Time" if selected == 4 else "The Two Thrones"
            bindings.update({2: [("keyboard", 0x43)], 4: [("keyboard", 0x1000004)],
                             10: [("keyboard", 0x52)], 11: [("keyboard", 0x46)]})
            if selected == 5:
                bindings[8] = [("keyboard", 0x58)]  # Left stick press resets the camera.
        for button, slots in bindings.items():
            bind(mode, "button", button, slots)
        # Moonlight's own disconnect shortcut leaves the host game running.
        recovery(mode)
        # Kept after the recovery binding to match the station's existing
        # hand-made profiles byte for byte, so regeneration is a no-op there.
        bind(mode, "button", 9, [("keyboard", 0x51 if prince else 0x5A)], "Alternate view" if prince else "Z")
    if selected == 3:
        recovery(E.SubElement(sets, "set", index="1"))  # Recovery while stream context reconnects.
    return E.tostring(root, encoding="unicode", xml_declaration=True)


def write_profile(path, text):
    """Atomically replace a generated profile only when its content differs."""
    path = Path(path)
    try:
        if path.read_text() == text:
            path.chmod(0o600)
            return False
    except FileNotFoundError:
        pass
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return True


def configured_controller():
    """Select only a device with an existing Game Room calibration."""
    mappings = load_json(Path.home() / ".config/game-room/controllers.json", {})
    sdl = SDL()
    try:
        devices = [d for d in sdl.scan() if d.guid in mappings]
        by_identity = {(d.guid, d.path): d for d in devices}
        recorded = pads.players()
        if recorded:
            player = recorded[0]
            current = by_identity.get((player.get("guid"), player.get("path")))
            if current:
                return current
        return pads.preferred(devices, pads.primary_preference()) or next(iter(devices), None)
    finally:
        sdl.close()


class Focus:
    def __init__(self, env):
        from Xlib import display
        self.connection = display.Display(env["DISPLAY"])
        self.root = self.connection.screen().root
        self.active_atom = self.connection.intern_atom("_NET_ACTIVE_WINDOW")
        self.pid_atom = self.connection.intern_atom("_NET_WM_PID")

    def owned_active(self, viewer_pid):
        from Xlib import Xatom
        from Xlib.error import BadWindow
        active = self.root.get_full_property(self.active_atom, Xatom.WINDOW)
        if active is None or not len(active.value) or not active.value[0]:
            return None
        window = self.connection.create_resource_object("window", int(active.value[0]))
        try:
            owner = window.get_full_property(self.pid_atom, Xatom.CARDINAL)
        except BadWindow:
            return None  # Moonlight can recreate its window during startup.
        if owner is None or not len(owner.value):
            return None
        pid = int(owner.value[0])
        if pid == viewer_pid or pid in process_family(viewer_pid):
            return window.id
        return None

    def close(self):
        self.connection.close()


class Mapper:
    def __init__(self, process, config, env, controller, executable=MAPPER):
        self.process, self.config, self.env, self.controller = process, config, dict(env), controller
        self.executable = str(executable)
        active = []
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                if proc.stat().st_uid == os.getuid() and (proc / "exe").resolve().name == "antimicrox":
                    active.append(proc)
            except OSError:
                continue
        if active:
            raise RuntimeError("Close the existing AntiMicroX window before opening Game Room streaming.")
        # AntiMicroX 3.6.2's string identifier path passes a boolean to the
        # numeric overload. Resolve the documented numeric index explicitly.
        listing = subprocess.check_output([self.executable, "--list"], env=env, text=True, timeout=8)
        matches = [index for index, guid in re.findall(r"Index:\s+(\d+)\s+UniqueID:[^\n]*\n\s+GUID:\s+(\w+)", listing)
                   if guid == controller]
        if len(matches) != 1:
            raise RuntimeError("Reconnect the calibrated controller before opening the stream.")
        self.controller = matches[0]
        self.base = private_dir(Path.home() / ".config/game-room/stream-controls")
        self.profiles = {}
        for mode, name in ((0, "inactive"), (1, "menus"), (2, "minecraft"), (3, "recovery"),
                           (4, "sands-of-time"), (5, "two-thrones")):
            profile = self.base / (name + ".gamecontroller.xml")
            # Existing stations must receive profile_text() changes too.
            write_profile(profile, profile_text(mode))
            self.profiles[mode] = profile
        self.env["XDG_CONFIG_HOME"] = str(private_dir(self.base / "mapper"))
        # Never restore a prior active mapping before focus is checked.
        (self.base / "mapper/antimicrox/antimicrox_settings.ini").unlink(missing_ok=True)
        self.stopping = threading.Event()
        self.context, self.last_context = None, 0
        self.mapped, self.window = 3, None
        self.error = None
        self.log = (self.base / "mapper.log").open("w")
        self.child = subprocess.Popen([self.executable, "--hidden", "--no-tray", "--profile", str(self.profiles[3]),
                                       "--profile-controller", self.controller, "--eventgen", "xtest"],
                                      env=self.env, stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log)

    def set_mode(self, mode):
        if mode == self.mapped:
            return
        if self.child.poll() is not None:
            self.mapped = 0
            return
        # Loading an empty profile releases held outputs; --unload does not
        # release an already-held key in AntiMicroX 3.6.2.
        error = None
        for delay in (0, .25, .75):
            if delay:
                time.sleep(delay)
            try:
                self.load(mode)
                self.mapped, self.failures = mode, 0
                return
            except (OSError, subprocess.SubprocessError) as failure:
                error = failure
        self.failures = getattr(self, "failures", 0) + 1
        if mode != 3 and self.failures < 3:
            # Keep Hold Back / Select available and retry on the next check
            # instead of ending a working stream after one slow load.
            try:
                self.load(3)
                self.mapped = 3
                return
            except (OSError, subprocess.SubprocessError):
                pass
        raise error

    def load(self, mode):
        args = ["--profile", str(self.profiles[mode]), "--profile-controller", self.controller]
        subprocess.run([self.executable, "--hidden", "--no-tray", *args], env=self.env, stdin=subprocess.DEVNULL,
                       stdout=self.log, stderr=self.log, timeout=4, check=True)

    def start(self, monitor_command):
        self.reader = threading.Thread(target=self.read_context, args=(monitor_command,), daemon=True)
        self.reader.start()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def read_context(self, command):
        # Each host heartbeat is one JSON line. Read bytes so select and Python
        # never disagree about whether a complete record is still buffered.
        while not self.stopping.is_set():
            try:
                with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=self.log, bufsize=0) as monitor:
                    pending = b""
                    deadline = time.monotonic() + 8
                    try:
                        while not self.stopping.is_set() and time.monotonic() < deadline:
                            if not select.select([monitor.stdout], [], [], .5)[0]:
                                continue
                            chunk = os.read(monitor.stdout.fileno(), 4096)
                            if not chunk:
                                break
                            *lines, pending = (pending + chunk).split(b"\n")
                            if len(pending) > 4096:
                                break
                            for line in lines:
                                value = json.loads(line)
                                if isinstance(value, dict) and type(value.get("gameplay")) is bool:
                                    self.context, self.last_context = value, time.monotonic()
                                    deadline = self.last_context + 8
                    finally:
                        monitor.terminate()
                        try:
                            monitor.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            monitor.kill()
            except (OSError, ValueError):
                pass
            self.last_context = 0
            self.stopping.wait(2)

    def run(self):
        focus = None
        try:
            focus = Focus(self.env)
            while not self.stopping.wait(.1) and self.process.poll() is None:
                if self.child.poll() is not None:
                    raise RuntimeError("Stream controller mapping stopped. Reopen the stream to retry.")
                # Moonlight replaces its startup window with the stream;
                # also re-evaluate ownership after window recreation.
                self.window = focus.owned_active(self.process.pid)
                mode = 0
                if self.window:
                    mode = (2 if self.context["gameplay"] else 1) if self.context and time.monotonic() - self.last_context < 1 else 3
                if mode == 1 and self.context.get("sands"):
                    mode = 4
                elif mode == 1 and self.context.get("two_thrones"):
                    mode = 5
                self.set_mode(mode)
        except Exception as error:
            if not self.stopping.is_set() and self.process.poll() is None:
                self.log.write(f"Controller monitor stopped: {type(error).__name__}: {error}\n")
                self.log.flush()
                self.error = "Stream controller mapping needs attention. Close and reopen the stream."
        finally:
            try:
                self.set_mode(0)
            except (OSError, subprocess.SubprocessError):
                pass
            if focus:
                focus.close()

    def close(self):
        self.stopping.set()
        if hasattr(self, "reader"):
            self.reader.join()
        if hasattr(self, "thread"):
            self.thread.join(timeout=5)
        try:
            self.set_mode(0)
        except (OSError, subprocess.SubprocessError):
            pass
        if self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        self.log.close()
