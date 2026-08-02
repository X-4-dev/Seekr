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
#          under beets 2.12 MusicBrainz IS a plugin, so beets has no metadata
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
BEETS_CFG="soularr/beets/config.yaml"

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "ERROR: $IMAGE is not built. Run:  docker compose build soularr" >&2
    exit 1
fi

# --- 1. media/ ownership ----------------------------------------------------
# Done from inside a container so it applies to the mount as the services see
# it, which is the only view that matters.
echo "==> Preparing media/ for uid 1000"
MSYS_NO_PATHCONV=1 docker run --rm -v "$HERE/media:/media" \
    --user 0:0 --entrypoint sh "$IMAGE" -c '
set -e
for d in slskd_downloads completed to_review duplicates; do
    mkdir -p "/media/$d"
    chown 1000:1000 "/media/$d" 2>/dev/null || true
    chmod 0775 "/media/$d" 2>/dev/null || true
done
# Prove it: a container running as 1000 must be able to create a file in each.
'
MSYS_NO_PATHCONV=1 docker run --rm -v "$HERE/media:/media" \
    --user 1000:1000 --entrypoint sh "$IMAGE" -c '
fail=0
for d in slskd_downloads completed to_review duplicates; do
    if touch "/media/$d/.writetest" 2>/dev/null; then
        rm -f "/media/$d/.writetest"
        echo "    ok       /media/$d"
    else
        echo "    NOT WRITABLE BY uid 1000: /media/$d"
        fail=1
    fi
done
exit $fail'

# --- 2. beets config --------------------------------------------------------
echo "==> Preparing $BEETS_CFG"
mkdir -p soularr/beets

if [ -f "$BEETS_CFG" ] && [ "$FORCE" -eq 0 ]; then
    echo "    exists; keeping it (pass --force to replace). Verifying below."
else
    if [ -f "$BEETS_CFG" ]; then
        cp "$BEETS_CFG" "$BEETS_CFG.bak.$(date +%Y%m%d%H%M%S)"
        echo "    replacing; previous copy kept as $BEETS_CFG.bak.*"
    fi
    # Read the image's config and apply the two deltas this stack needs:
    #   directory  -> media/completed, so it matches config.ini processed_dir
    #                 AND stays inside the single media/ mount (rename, not copy)
    #   user_token -> the DISCOGS_TOKEN from .env, which run.sh can only inject
    #                 during its own first-boot seed
    TOKEN="$(grep -E '^DISCOGS_TOKEN=' .env 2>/dev/null | cut -d= -f2- || true)"
    MSYS_NO_PATHCONV=1 docker run --rm --entrypoint sh "$IMAGE" -c \
        "sed -e 's|^directory: .*|directory: /media/completed|' \
             -e 's|^\\( *user_token:\\).*|\\1 ${TOKEN}|' /app/beets/config.yaml" \
        > "$BEETS_CFG"
    echo "    written from $IMAGE (directory=/media/completed, discogs token \
$([ -n "$TOKEN" ] && echo set || echo BLANK))"
fi

# --- 3. verify the beets config actually works ------------------------------
# The whole point. A config that loads no metadata source cannot import a single
# album, and says so only as a per-album "no confident MusicBrainz match".
echo "==> Verifying beets plugins load"
PLUGINS="$(MSYS_NO_PATHCONV=1 docker run --rm \
    -v "$HERE/soularr:/data:ro" -e BEETSDIR=/data/beets \
    --entrypoint beet "$IMAGE" version 2>/dev/null | grep -i '^plugins:' || true)"
echo "    $PLUGINS"
case "$PLUGINS" in
    *musicbrainz*) ;;
    *)
        echo "" >&2
        echo "ERROR: the beets config loads no musicbrainz plugin. Under beets" >&2
        echo "2.12 that IS the metadata source, so every album would park in" >&2
        echo "needs-review with a 0% import rate. Re-run with --force." >&2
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
        echo "ERROR: beets 'directory' is not /media/completed, so imported" >&2
        echo "albums would land outside the media/ mount. Re-run with --force." >&2
        exit 1
        ;;
esac

echo "==> Ready. Next: ./seed-db.sh (first run only), then docker compose up -d --build"
