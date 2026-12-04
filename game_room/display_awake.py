"""Keep the local gaming display awake, retaining explicit screen locking."""
import os
import subprocess
from .startup import local_session


def apply(env=None):
    env = dict(os.environ if env is None else env)
    if not local_session(env, os.getuid()):
        return False
    for args in (['xset', 's', 'off'], ['xset', 's', 'noblank'],
                 ['xset', 'dpms', '0', '0', '0'], ['xset', '-dpms']):
        subprocess.run(args, env=env, check=True, capture_output=True, timeout=5)
    return True


def main():
    apply()
    return 0


if __name__ == '__main__':
    main()
