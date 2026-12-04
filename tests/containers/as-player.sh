#!/bin/sh
# Runs as an ordinary user with sudo, in a fresh container. Prints PASS/FAIL lines.
set -u
src=$HOME/download
failed=0
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; failed=1; }
note() { echo "NOTE $*"; }
. /etc/os-release
note "$PRETTY_NAME"

if sh "$src/install.sh" >install.log 2>&1; then pass "install.sh"; else fail "install.sh"; tail -n 25 install.log; exit 1; fi
[ -x "$HOME/.local/bin/game-room" ] && pass "game-room command in ~/.local/bin" || fail "game-room command missing"
[ ! -e "$HOME/.local/share/game-room/app/tools/household" ] && pass "household tools not installed" \
    || fail "household tools were installed"
note "$(/usr/bin/python3 --version 2>&1)"
"$HOME/.local/bin/game-room" --help >/dev/null 2>&1 && pass "game-room --help" || fail "game-room --help"

# Doctor on a virtual X11 display, as on an XFCE desktop.
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE
xvfb-run -a "$HOME/.local/bin/game-room" doctor --json >doctor.json 2>doctor.err
/usr/bin/python3 - doctor.json <<'PY' || failed=1
import json, sys
results = {r["id"]: r for r in json.load(open(sys.argv[1]))}
needed = ("python", "python-bindings", "controllers", "session")
for name in needed:
    r = results[name]
    print(("PASS" if r["status"] == "ok" else "FAIL"), "doctor", name, "·", r["detail"])
r = results["commands"]
# Containers have no systemd, so loginctl alone may be missing.
ok = r["status"] == "ok" or r["detail"] == "Missing tools: loginctl."
print(("PASS" if ok else "FAIL"), "doctor commands ·", r["detail"])
print("NOTE doctor settings ·", results["settings"]["detail"])
sys.exit(0 if all(results[n]["status"] == "ok" for n in needed) and ok else 1)
PY

# Game Room opens its first-run window.
xvfb-run -a -s "-screen 0 1920x1080x24" sh -c '
    "$HOME/.local/bin/game-room" --keyboard-only >gui.log 2>&1 &
    app=$!
    for i in $(seq 1 40); do
        if xwininfo -root -tree 2>/dev/null | grep -q "\"Game Room\""; then
            echo window >window.found; break
        fi
        kill -0 $app 2>/dev/null || break
        sleep 0.5
    done
    kill $app 2>/dev/null; wait $app 2>/dev/null; true'
if [ -f window.found ]; then pass "Game Room window opens (first run)"; else fail "no Game Room window"; tail -n 20 gui.log; fi

# The test suite on this distribution's Python and GTK.
cd "$src"
if xvfb-run -a /usr/bin/python3 -m unittest discover -s tests >"$HOME/tests.log" 2>&1; then
    pass "test suite · $(grep -E '^Ran ' "$HOME/tests.log")"
else
    fail "test suite · $(grep -E '^(Ran |FAILED)' "$HOME/tests.log" | tr '\n' ' ')"
    grep -E '^(ERROR|FAIL):' "$HOME/tests.log" | head -n 20
    # Each distinct reason once, then the first failure in full.
    grep -E '^[A-Za-z_.]*(Error|Exception): ' "$HOME/tests.log" | sort | uniq -c | sort -rn | head -n 15
    # The first failure in full, so the log says why.
    awk '/^(ERROR|FAIL): /{n++} n==1' "$HOME/tests.log" | head -n 60
fi
cd "$HOME"

# Updating keeps settings; uninstalling keeps them too.
mkdir -p "$HOME/.config/game-room" && echo '{"owner": "player"}' >"$HOME/.config/game-room/settings.json"
sh "$src/install.sh" --no-packages >update.log 2>&1 && [ -d "$HOME/.local/share/game-room/app.previous" ] \
    && pass "update keeps the previous copy" || fail "update"
sh "$src/install.sh" --uninstall >uninstall.log 2>&1
[ ! -e "$HOME/.local/bin/game-room" ] && [ ! -e "$HOME/.local/share/game-room/app" ] \
    && [ -f "$HOME/.config/game-room/settings.json" ] && pass "uninstall removes the program, keeps settings" \
    || fail "uninstall"
exit $failed
