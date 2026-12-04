"""GameCube library and isolated, user-local Dolphin launch adapter."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import struct
import subprocess
import zlib

from . import pads, settings
from .audio_output import tv_output
from .storage import create_ini, private_dir, retarget_ini, wait_lock

APP = 'org.DolphinEmu.dolphin-emu'
BASE = Path.home() / '.local/share/game-room/gamecube'
LIBRARY = settings.library('GameCube')
EXTENSIONS = {'.iso', '.gcm', '.rvz', '.gcz', '.ciso', '.wia'}


def games(library=None):
    folder = LIBRARY if library is None else Path(library)
    if not folder.exists():
        return []
    root = folder.resolve()
    return sorted((p for p in folder.rglob('*') if p.is_file() and p.suffix.lower() in EXTENSIONS
                   and p.resolve().is_relative_to(root)), key=lambda p: str(p.relative_to(folder)).casefold())


def disc_header(image, size=8):
    """Return the first bytes of the GameCube disc header, read through the
    container formats Dolphin accepts (plain ISO/GCM, RVZ/WIA, CISO, GCZ).
    Returns b"" when the format is unknown or damaged."""
    with Path(image).open('rb') as f:
        start = f.read(0x60)
        magic = start[:4]
        if magic in (b'RVZ\x01', b'WIA\x01'):
            # Header 1 is 0x48 bytes; header 2 copies the disc header at offset 0x10.
            return start[0x58:0x58 + size] if len(start) >= 0x58 + size else b''
        if magic == b'CISO':
            f.seek(8)
            if f.read(1) != b'\x01':
                return b''
            f.seek(0x8000)
            return f.read(size)
        if magic == b'\x01\xc0\x0b\xb1':
            # GCZ: 32-byte header, then u64 block pointers and u32 hashes per block.
            if len(start) < 32:
                return b''
            compressed_size, _, block_size, blocks = struct.unpack_from('<QQII', start, 8)
            if not blocks or block_size < size:
                return b''
            f.seek(32)
            first = struct.unpack('<Q', f.read(8))[0]
            following = struct.unpack('<Q', f.read(8))[0] if blocks > 1 else None
            data_start = 32 + blocks * 12
            uncompressed = bool(first & (1 << 63))
            first &= ~(1 << 63)
            end = (following & ~(1 << 63)) if following is not None else compressed_size
            f.seek(data_start + first)
            block = f.read(max(0, min(end - first, block_size + 64)))
            try:
                return (block if uncompressed else zlib.decompress(block))[:size]
            except zlib.error:
                return b''
        return start[:size]


def disc_id(image):
    """Six-character game ID (for example b"GZ2E01"), or b"" if unreadable."""
    header = disc_header(image, 6)
    return header if re.fullmatch(rb'[A-Z0-9]{6}', header) else b''


def has_nkit_suffix(image):
    return image.stem.casefold().endswith('.nkit')


def prepare(base=None, library=None):
    base = private_dir(BASE if base is None else base)
    library = LIBRARY if library is None else Path(library)
    library.mkdir(mode=0o700, parents=True, exist_ok=True)
    user = private_dir(base / 'User')
    config = private_dir(user / 'Config')
    create_ini(config / 'Dolphin.ini', {
        'Analytics': {'Enabled': 'False', 'PermissionAsked': 'True'},
        'Core': {'GFXBackend': 'OGL', 'DSPHLE': 'True', 'CPUThread': 'True', 'SIDevice0': '6'},
        'General': {'ISOPaths': '1', 'ISOPath0': str(library), 'RecursiveISOPaths': 'True'},
        'Interface': {'ConfirmStop': 'True'},
    })
    create_ini(config / 'GFX.ini', {'Hardware': {'VSync': 'True'},
                                    'Settings': {'InternalResolution': '1', 'MSAA': '1',
                                                 'SSAA': 'False', 'ShaderCompilationMode': '0'}})
    bindings = {'Device': 'SDL/0/Logitech Dual Action',
                'Buttons/A': '`Button S`', 'Buttons/B': '`Button E`',
                'Buttons/X': '`Button W`', 'Buttons/Y': '`Button N`',
                'Buttons/Z': '`Shoulder R`', 'Buttons/Start': '`Start`',
                'Main Stick/Up': '`Left Y+`', 'Main Stick/Down': '`Left Y-`',
                'Main Stick/Left': '`Left X-`', 'Main Stick/Right': '`Left X+`',
                'Main Stick/Dead Zone': '15.0',
                'C-Stick/Up': '`Right Y+`', 'C-Stick/Down': '`Right Y-`',
                'C-Stick/Left': '`Right X-`', 'C-Stick/Right': '`Right X+`',
                'C-Stick/Dead Zone': '15.0',
                'D-Pad/Up': '`Pad N`', 'D-Pad/Down': '`Pad S`',
                'D-Pad/Left': '`Pad W`', 'D-Pad/Right': '`Pad E`',
                'Triggers/L': '`Trigger L`', 'Triggers/R': '`Trigger R`',
                'Triggers/L-Analog': '`Trigger L`', 'Triggers/R-Analog': '`Trigger R`'}
    create_ini(config / 'GCPadNew.ini', {'GCPad1': bindings})
    create_ini(config / 'Hotkeys.ini', {'Hotkeys': {'Device': bindings['Device'],
                                                   'General/Exit': 'hold(`Back`, 2)'}})
    return user


def command(image=None, user=None, base=None, library=None, fullscreen=True):
    base = BASE if base is None else Path(base)
    library = LIBRARY if library is None else Path(library)
    user = base / 'User' if user is None else Path(user)
    args = ['flatpak', 'run', '--user', '--nofilesystem=host', '--nofilesystem=home',
            f'--filesystem={base}', f'--filesystem={library}:ro', APP, '--user', str(user)]
    if image is not None:
        path = Path(image).resolve()
        if path not in [p.resolve() for p in games(library)]:
            raise ValueError('Choose a supported image from the GameCube library.')
        args += ['--batch', '--exec', str(path), '--config', f'Dolphin.Display.Fullscreen={fullscreen}',
                 '--config', 'Dolphin.Interface.ConfirmStop=False']
        if has_nkit_suffix(Path(image)):
            # Game Room presents this notice before handing off controller input.
            args += ['--config', 'Dolphin.Interface.SkipNKitWarning=True']
    return args


def use_player_one(user, record=None):
    """Dolphin names controllers SDL/<n>/<name>; give player 1 the controller used to choose the game."""
    everyone = pads.players(record or pads.RECORD)
    if not everyone or "\n" in everyone[0]["name"] or not everyone[0]["name"].strip():
        return False
    device = f"SDL/{pads.same_name_index(everyone[0], everyone)}/{everyone[0]['name']}"
    config = Path(user) / 'Config'
    changed = retarget_ini(config / 'GCPadNew.ini', 'GCPad1', r'^(\s*)SDL/\d+/.*?(\s*)$', lambda m: m[1] + device + m[2])
    return retarget_ini(config / 'Hotkeys.ini', 'Hotkeys', r'^(\s*)SDL/\d+/.*?(\s*)$', lambda m: m[1] + device + m[2]) or changed


def launch(image=None):
    user = prepare()
    use_player_one(user)
    with (BASE / 'session.lock').open('a') as lock:
        try:
            # A just-finished save backup holds this lock briefly; a second Dolphin holds it for good.
            wait_lock(lock, 20)
        except BlockingIOError:
            raise RuntimeError('Dolphin is already open from Game Room, or its save backup is still running. '
                               'Close Dolphin or try again in a moment.')
        env = tv_output(os.environ, require_hdmi=False)
        args = command(image, user, fullscreen=env.get('XRDP_SESSION') != '1')
        if env.get('XRDP_SESSION') == '1':
            # Remote settings/tests must not consume the TV's gamepad.
            args[3:3] = ['--nodevice=all', '--device=dri']
        with (BASE / 'dolphin.log').open('w') as log:
            return subprocess.call(args, env=env, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', nargs='?')
    parser.add_argument('--prepare', action='store_true')
    args = parser.parse_args()
    if args.prepare:
        print(prepare())
        return 0
    try:
        return launch(args.image)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    raise SystemExit(main())
