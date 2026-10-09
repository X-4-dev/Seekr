#!/usr/bin/env bash
#
# run.sh - drive genius-backfill.sh end to end in a throwaway debian:12
#          container (the music server's release: util-linux setpriv/flock,
#          Python 3.11, beets 2.14.1 in a venv) on a library of silent MP3s.
#          systemd-run/systemctl are stubs that run the unit's command in the
#          foreground; no request leaves the container (Genius is never
#          really asked: lyricsgenius is not installed). See inside.sh.
#          Needs Docker and network (apt and pip inside the container).
#
# Usage: tools/music-server-scripts/genius-backfill/test-drive/run.sh

set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
gb="$(dirname -- "$here")"
autotag="$(dirname -- "$gb")/autotag"
plugs="$(cd -- "$gb/../../beets-plugs" && pwd)"
if command -v cygpath >/dev/null; then
    here="$(cygpath -w "$here")"; gb="$(cygpath -w "$gb")"
    autotag="$(cygpath -w "$autotag")"; plugs="$(cygpath -w "$plugs")"
    export MSYS_NO_PATHCONV=1
fi
docker run --rm -v "$here:/drive:ro" -v "$gb:/gb:ro" -v "$autotag:/autotag:ro" \
    -v "$plugs:/plugs:ro" debian:12 bash /drive/inside.sh
