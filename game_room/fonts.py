"""Make Game Room's bundled fonts available to this process only (no system install)."""
import ctypes
import ctypes.util
from pathlib import Path

from . import ASSETS

FONT_DIR = ASSETS / "fonts"
_registered = False


def register(directory=FONT_DIR):
    """Add the bundled fonts to fontconfig's application set; harmless if unavailable."""
    global _registered
    if _registered:
        return True
    name = ctypes.util.find_library("fontconfig")
    if not name or not Path(directory).is_dir():
        return False
    try:
        fc = ctypes.CDLL(name)
        fc.FcConfigAppFontAddDir.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        fc.FcConfigAppFontAddDir.restype = ctypes.c_int
        _registered = bool(fc.FcConfigAppFontAddDir(None, str(directory).encode()))
    except (OSError, AttributeError):
        return False
    return _registered
