#!/usr/bin/env bash
#
# run.sh - stop real `beet import`s the way the music server would, in a
#          throwaway debian:12 container (the server's release: its util-linux
#          runuser/setpriv, coreutils timeout, Python 3.11, beets 2.14.1 in a
#          venv). See inside.sh for the scenarios. Needs Docker and network
#          (apt and pip inside the container).
#
# Usage: tools/beets-plugs/importguard-drive/run.sh

set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
plugs="$(dirname -- "$here")"
# Git Bash on Windows: hand Docker Windows paths, and stop MSYS rewriting
# the container-side ones.
if command -v cygpath >/dev/null; then
    here="$(cygpath -w "$here")"
    plugs="$(cygpath -w "$plugs")"
    export MSYS_NO_PATHCONV=1
fi
docker run --rm -v "$here:/drive:ro" -v "$plugs:/plugs:ro" debian:12 \
    bash /drive/inside.sh
