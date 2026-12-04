#!/bin/sh
# Install Game Room on clean distributions in throwaway containers, as a new user would.
#
#   tests/containers/run.sh                 Ubuntu 22.04, 24.04, 26.04, Fedora, Arch, openSUSE
#   tests/containers/run.sh fedora:latest   just one
#
# Each container gets the checked-in files of this copy, creates an ordinary
# user with sudo, runs install.sh and then tests/containers/as-player.sh.
# Nothing outside the container is changed; containers are removed afterwards.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
[ "$#" -gt 0 ] || set -- ubuntu:22.04 ubuntu:24.04 ubuntu:26.04 fedora:latest archlinux:latest opensuse/tumbleweed
results=$(mktemp -d "${TMPDIR:-/tmp}/game-room-containers.XXXXXX")
# Files git knows or would add: never ignored ones (household reports, caches).
(cd "$root" && git ls-files -z -co --exclude-standard | grep -zv '^reports/private' | tar --null -T - -cf "$results/source.tar")
status=0
for image in "$@"; do
    log="$results/$(printf '%s' "$image" | tr ':/' '--').log"
    printf '== %s\n' "$image"
    if docker run --rm --network bridge -v "$results/source.tar:/source.tar:ro" \
            -v "$here/inside.sh:/inside.sh:ro" "$image" sh /inside.sh >"$log" 2>&1; then
        grep -E '^(PASS|FAIL|NOTE) ' "$log" || true
        printf '   ok · full log: %s\n' "$log"
    else
        grep -E '^(PASS|FAIL|NOTE) ' "$log" || tail -n 30 "$log"
        printf '   FAILED · full log: %s\n' "$log"
        status=1
    fi
done
exit $status
