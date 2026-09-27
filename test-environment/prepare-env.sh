#!/usr/bin/env bash
#
# First-run preparation for the profiling test environment — the two setup steps
# that are NOT the database (see seed-db.sh for that). Both fix failures whose
# defining feature is that they are silent:
#
#   1. media/ directory permissions. On Docker Desktop the bind-mounted host
#      dirs surface as root:root 0755, but soularr and slskd run as uid 1000.
#      The first symptom is a completed album that cannot be moved into
#      to_review — and soularr's park is followed by delete_from_wanted, so the
#      album ends up in neither the library, the wanted list, nor the review
#      queue, with its audio stranded in the hidden .staging dir.
#
#   2. The beets config at soularr/beets/config.yaml. run.sh seeds this from
#      the image ONLY when it is absent and never reconciles it afterwards, and
#      the image's copy carries `directory: /processed` — a path this stack does
#      not mount. Two failure modes follow:
#        - a config left over from before 2026-07-11 has `plugins: []`, and
#          since beets 2.12 MusicBrainz IS a plugin, so beets has no metadata
#          source at all: every album scores zero candidates and parks in
#          needs-review. 0% import rate, reported per album as "no confident
#          MusicBrainz match".
#        - `directory: /processed` files confident matches into a container
#          path with no bind mount, so imported albums vanish on `down`, and the
#          move is a cross-mount byte copy rather than a rename (the whole point
#          of the single-parent media/ mount).
#
# Idempotent and safe to re-run. It never overwrites a beets config without
# saying so, and it verifies the result rather than assuming it.
#
#   ./prepare-env.sh              # prepare, keeping any existing beets config
#   ./prepare-env.sh --force      # also replace an existing beets config
#
# Requires the soularr image to be built (docker compose build soularr), since
# the beets config and the `beet` binary are both read out of it.
set -euo pipefail

cd "$(dirname "$0")"
HERE="$(pwd -W 2>/dev/null || pwd)"   # Windows-style path for docker -v on MSYS

FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

IMAGE="seekr-soularr:latest"

# One entry per stack, "<media dir>:<soularr data dir>". Adding stack 3 is one
# more entry here and nothing else: the fleet design is explicit that N will
# rise, and every failure this script prevents is per-stack. A stack whose
# beets config was never prepared imports NOTHING, and says so only as a
# per-album "no confident MusicBrainz match".
STACKS="media:soularr media2:soularr2"

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "ERROR: $IMAGE is not built. Run:  docker compose build soularr" >&2
    exit 1
fi

# --- 1. media ownership, per stack -------------------------------------------
# Done from inside a container so it applies to the mount as the services see
# it, which is the only view that matters.
for entry in $STACKS; do
    MEDIA="${entry%%:*}"
    echo "==> Preparing $MEDIA/ for uid 1000"
    MSYS_NO_PATHCONV=1 docker run --rm -v "$HERE/$MEDIA:/media"         --user 0:0 --entrypoint sh "$IMAGE" -c '
set -e
for d in slskd_downloads slskd_incomplete completed to_review duplicates discarded; do
    mkdir -p "/media/$d"
    chown 1000:1000 "/media/$d" 2>/dev/null || true
    chmod 0775 "/media/$d" 2>/dev/null || true
    # Write-probe leftovers from THIS script, including the older .wtest name.
    # A run killed between the touch and the rm leaves one behind for ever, and
    # a zero-byte dotfile in a media tree is the kind of thing someone later
    # spends ten minutes deciding is not a real file. Harmless where they land
    # (PN never removes a completed ROOT, so a stray dotfile there blocks
    # nothing) -- removed because unexplained files cost attention, not because
    # they break anything.
    rm -f "/media/$d/.writetest" "/media/$d/.wtest" 2>/dev/null || true
done
# Prove it: a container running as 1000 must be able to create a file in each.
'
    MSYS_NO_PATHCONV=1 docker run --rm -v "$HERE/$MEDIA:/media"         --user 1000:1000 --entrypoint sh "$IMAGE" -c '
fail=0
for d in slskd_downloads slskd_incomplete completed to_review duplicates discarded; do
    if touch "/media/$d/.writetest" 2>/dev/null; then
        rm -f "/media/$d/.writetest"
        echo "    ok       /media/$d"
    else
        echo "    NOT WRITABLE BY uid 1000: /media/$d"
        fail=1
    fi
done
exit $fail'
done

# PN's gather destination -- where the fleet's output converges. Not a stack's
# tree: it is written by the PN pipeline from the Windows host, not by any
# container, so it is created but not chowned to uid 1000.
mkdir -p media/music_download
echo "    ok       media/music_download (PN gather destination)"

# --- 2 & 3. beets config, per stack ------------------------------------------
# Seeded and VERIFIED per stack. A stack whose beets config loads no metadata
# source cannot import a single album, and says so only as a per-album "no
# confident MusicBrainz match" -- so every stack is verified, not just the first.
#
# run.sh seeds this file on FIRST BOOT only and never reconciles it afterwards,
# and the image's copy carries `directory: /processed`, a path this stack does
# not mount. So this must run BEFORE a new stack's Soularr is started.
TOKEN="$(grep -E '^DISCOGS_TOKEN=' .env 2>/dev/null | cut -d= -f2- || true)"

for entry in $STACKS; do
    MEDIA="${entry%%:*}"
    SDIR="${entry##*:}"
    BEETS_CFG="$SDIR/beets/config.yaml"

    echo "==> Preparing $BEETS_CFG"
    mkdir -p "$SDIR/beets"

    if [ -f "$BEETS_CFG" ] && [ "$FORCE" -eq 0 ]; then
        echo "    exists; keeping it (pass --force to replace). Verifying below."
    else
        if [ -f "$BEETS_CFG" ]; then
            cp "$BEETS_CFG" "$BEETS_CFG.bak.$(date +%Y%m%d%H%M%S)"
            echo "    replacing; previous copy kept as $BEETS_CFG.bak.*"
        fi
        # Read the image's config and apply the two deltas this stack needs:
        #   directory  -> media/completed, so it matches config.ini processed_dir
        #                 AND stays inside the single media mount (rename, not copy)
        #   user_token -> the DISCOGS_TOKEN from .env, which run.sh can only inject
        #                 during its own first-boot seed
        MSYS_NO_PATHCONV=1 docker run --rm --entrypoint sh "$IMAGE" -c             "sed -e 's|^directory: .*|directory: /media/completed|'                  -e 's|^\( *user_token:\).*|\1 ${TOKEN}|' /app/beets/config.yaml"             > "$BEETS_CFG"
        echo "    written from $IMAGE (directory=/media/completed, discogs token $([ -n "$TOKEN" ] && echo set || echo BLANK))"
    fi

    echo "==> Verifying beets plugins load for $SDIR"
    # -l /tmp/beetsprobe.db, and it is load-bearing: the config points beets'
    # library at /data/musiclibrary.db, and this mount is READ-ONLY, so on a
    # stack whose library does not exist yet beets exits with "database file
    # ... cannot not be opened" and prints no plugins line at all. That reads
    # exactly like a config with no metadata source. Stack 1 passed only
    # because its library already existed. Overriding the library keeps the
    # mount read-only and creates nothing in the stack's data dir.
    PLUGINS="$(MSYS_NO_PATHCONV=1 docker run --rm         -v "$HERE/$SDIR:/data:ro" -e BEETSDIR=/data/beets         --entrypoint beet "$IMAGE" -l /tmp/beetsprobe.db version 2>/dev/null         | grep -i '^plugins:' || true)"
    echo "    $PLUGINS"
    case "$PLUGINS" in
        *musicbrainz*) ;;
        *)
            echo "" >&2
            echo "ERROR: $BEETS_CFG loads no musicbrainz plugin. Since beets 2.12" >&2
            echo "that IS the metadata source, so every album on this stack would" >&2
            echo "park in needs-review with a 0% import rate. Re-run with --force." >&2
            exit 1
            ;;
    esac
    case "$PLUGINS" in
        *discogs*) ;;
        *) echo "    WARNING: discogs plugin not loaded (blank DISCOGS_TOKEN in .env?)" ;;
    esac

    DIRECTORY="$(grep -E '^directory:' "$BEETS_CFG" || true)"
    echo "    $DIRECTORY"
    case "$DIRECTORY" in
        *"/media/completed"*) ;;
        *)
            echo "ERROR: $BEETS_CFG 'directory' is not /media/completed, so imported" >&2
            echo "albums would land outside the $MEDIA/ mount. Re-run with --force." >&2
            exit 1
            ;;
    esac
done

echo "==> Ready. Next: ./seed-db.sh (first run only), then docker compose up -d --build"
