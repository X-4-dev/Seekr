#!/usr/bin/env bash
#
# run.sh - drive the real autotag.sh, autotag-gate.sh and autotag-ctl.sh
#          through the lyrics-step scenarios in a throwaway python:3.14-slim
#          container. beet, docker and rclone are stubs (this directory), and
#          `beets` is a fake module, so nothing outside the container is read
#          or written. Prints PASS/FAIL per check, then ALL PASS or SOME FAILED.
#
# Usage: test-drive/run.sh        (from anywhere; needs Docker)

set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
src="$(dirname -- "$here")"
# Git Bash on Windows: hand Docker Windows paths, and stop MSYS rewriting
# the container-side ones.
if command -v cygpath >/dev/null; then
    here="$(cygpath -w "$here")"
    src="$(cygpath -w "$src")"
    export MSYS_NO_PATHCONV=1
fi
docker run --rm -v "$here:/drive:ro" -v "$src:/src:ro" python:3.14-slim \
    bash /drive/scenarios.sh
