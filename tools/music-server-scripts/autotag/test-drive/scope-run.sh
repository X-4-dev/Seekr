#!/usr/bin/env bash
#
# scope-run.sh - drive autotag.sh's memory cap (README, "The memory cap") in a
#                booted Debian 12 systemd container: the run re-execs into
#                autotag-run-<pid>.scope, everything it starts stays there, the
#                fallbacks warn, and the cap really holds page cache (a 512 MiB
#                read under 64M, against an uncapped control). Same stubs as
#                run.sh. Prints PASS/FAIL per check, then ALL PASS or SOME FAILED.
#
# Usage: test-drive/scope-run.sh   (from anywhere; needs Docker, runs --privileged)

set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
src="$(dirname -- "$here")"
docker build -q -t autotag-scope-drive "$here/scope" >/dev/null
if command -v cygpath >/dev/null; then
    here="$(cygpath -w "$here")"
    src="$(cygpath -w "$src")"
    export MSYS_NO_PATHCONV=1
fi
name="autotag-scope-drive-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1' EXIT
# --cgroupns=private: the container sees its own cgroup tree, so the paths the
# checks expect (0::/system.slice/...) match the server's.
docker run -d --name "$name" --privileged --cgroupns=private \
    --tmpfs /run --tmpfs /run/lock \
    -v "$here:/drive:ro" -v "$src:/src:ro" autotag-scope-drive >/dev/null
for _ in $(seq 60); do
    st="$(docker exec "$name" systemctl is-system-running 2>/dev/null || true)"
    [[ "$st" == running || "$st" == degraded ]] && break
    sleep 1
done
docker exec "$name" bash /drive/scope/scenarios.sh
