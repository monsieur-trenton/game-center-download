"""Report menu/game cursor state from the private gaming display only."""
import ctypes as C
import json
import os
from pathlib import Path
import re
import time

if __package__:
    from .lifecycle import windows
else:
    from lifecycle import windows


class Cursor(C.Structure):
    _fields_ = [("x", C.c_short), ("y", C.c_short), ("width", C.c_ushort), ("height", C.c_ushort),
                ("xhot", C.c_ushort), ("yhot", C.c_ushort), ("serial", C.c_ulong),
                ("pixels", C.POINTER(C.c_ulong))]


def monitor():
    runtime = Path(f"/run/user/{os.getuid()}/game-room-stream")
    state = json.loads((runtime / "ready.json").read_text())
    if not re.fullmatch(r":9[0-9]", state["display"]) or os.geteuid() == 0:
        raise ValueError("Controller context requires the private gaming display.")
    env = dict(os.environ, DISPLAY=state["display"], XAUTHORITY=state["xauthority"])
    os.environ["XAUTHORITY"] = state["xauthority"]
    x, fixes = C.CDLL("libX11.so.6"), C.CDLL("libXfixes.so.3")
    x.XOpenDisplay.argtypes = [C.c_char_p]; x.XOpenDisplay.restype = C.c_void_p
    x.XFree.argtypes = x.XCloseDisplay.argtypes = [C.c_void_p]
    x.XDefaultRootWindow.argtypes = [C.c_void_p]; x.XDefaultRootWindow.restype = C.c_ulong
    x.XGetInputFocus.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p]
    x.XQueryTree.argtypes = [C.c_void_p, C.c_ulong, C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p]
    x.XQueryPointer.argtypes = [C.c_void_p, C.c_ulong, *([C.c_void_p] * 7)]
    x.XGrabPointer.argtypes = [C.c_void_p, C.c_ulong, C.c_int, C.c_uint, C.c_int, C.c_int,
                              C.c_ulong, C.c_ulong, C.c_ulong]
    x.XUngrabPointer.argtypes = [C.c_void_p, C.c_ulong]
    x.XFlush.argtypes = [C.c_void_p]
    fixes.XFixesGetCursorImage.argtypes = [C.c_void_p]
    fixes.XFixesGetCursorImage.restype = C.POINTER(Cursor)
    display = x.XOpenDisplay(state["display"].encode())
    if not display:
        raise ValueError("Private display is unavailable.")
    gameplay = False
    root = x.XDefaultRootWindow(display)
    try:
        while True:
            current = json.loads((runtime / "ready.json").read_text())
            if current["started"] != state["started"]:
                return
            entries = windows(env)
            game = {w["id"] for w in entries if w["title"].lower().startswith("minecraft")
                    and "launcher" not in w["title"].lower()}
            focus, revert = C.c_ulong(), C.c_int()
            x.XGetInputFocus(display, C.byref(focus), C.byref(revert))
            focused = False
            for _ in range(16):
                if focus.value in game:
                    focused = True
                    break
                if focus.value in (0, 1, root):
                    break
                parent, tree_root, children, count = C.c_ulong(), C.c_ulong(), C.c_void_p(), C.c_uint()
                if not x.XQueryTree(display, focus, C.byref(tree_root), C.byref(parent), C.byref(children), C.byref(count)):
                    break
                if children.value:
                    x.XFree(children)
                focus = parent
            image = fixes.XFixesGetCursorImage(display)
            if not image:
                raise ValueError("Private cursor state is unavailable.")
            try:
                size = image.contents.width * image.contents.height
                visible = any((image.contents.pixels[i] >> 24) & 255 for i in range(min(size, 256 * 256)))
            finally:
                x.XFree(image)
            if not focused:
                gameplay = False
            elif not visible:
                gameplay = True
            else:
                pointer_root, child, mask = C.c_ulong(), C.c_ulong(), C.c_uint()
                coords = [C.c_int() for _ in range(4)]
                x.XQueryPointer(display, root, C.byref(pointer_root), C.byref(child),
                                *[C.byref(c) for c in coords], C.byref(mask))
                # GLFW hides the cursor with XFixes; its cursor image can still
                # look opaque. Its explicit pointer grab identifies gameplay.
                # Do not confuse a menu's implicit mouse-button grab with it.
                if not mask.value & 0x1f00:
                    status = x.XGrabPointer(display, root, 0, 0, 1, 1, 0, 0, 0)
                    if status == 0:
                        x.XUngrabPointer(display, 0)
                        x.XFlush(display)
                    gameplay = status == 1  # AlreadyGrabbed by the game.
            print(json.dumps({"gameplay": gameplay, "game_visible": bool(game),
                              "game_focused": focused, "cursor_visible": visible}), flush=True)
            time.sleep(.25)
    except BrokenPipeError:
        pass
    finally:
        x.XCloseDisplay(display)


if __name__ == "__main__":
    monitor()
