#!/bin/sh
# Runs as root in a fresh container: make an ordinary user, then test as them.
set -eu
if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    # Only what a desktop already has, plus a virtual display for the window check.
    apt-get install -y -qq sudo xvfb xauth x11-utils tar >/dev/null
elif command -v dnf >/dev/null 2>&1; then
    dnf install -y -q sudo xorg-x11-server-Xvfb xauth xwininfo tar which findutils procps-ng >/dev/null
elif command -v pacman >/dev/null 2>&1; then
    pacman -Syu --noconfirm --needed -q sudo xorg-server-xvfb xorg-xauth xorg-xwininfo tar which >/dev/null
elif command -v zypper >/dev/null 2>&1; then
    zypper --non-interactive --quiet install sudo xvfb-run xauth xwininfo tar which shadow >/dev/null
fi
useradd -m -s /bin/sh player
echo 'player ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/player
mkdir /home/player/download
tar -xf /source.tar -C /home/player/download
chown -R player:player /home/player/download
exec su - player -c 'sh /home/player/download/tests/containers/as-player.sh'
