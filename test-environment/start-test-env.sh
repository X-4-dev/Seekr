#!/usr/bin/env bash
# Bring the test environment up CLEAN for a drive: Seekr plus both download stacks
# on the perf slskd fork, fresh disposable Soulseek accounts, empty download trees,
# and a wanted set of well-known albums that will be processed end to end.
#
#   ./start-test-env.sh                  # the usual end-to-end run
#   ./start-test-env.sh --per-artist 2   # smaller wanted set (default 4 per artist)
#   ./start-test-env.sh --keep-wanted    # keep Seekr's current wanted set and beets libraries
#   ./start-test-env.sh --build          # rebuild the seekr and soularr images first
#
# Every run:
#   1. checks the slskd image (pulled if it is a registry image) reports a real
#      version: the fork's placeholder 0.0.1.65534 is a canary build, and Soularr
#      misreads it as an old slskd and fails every album
#   2. stops both download stacks and DELETES their per-run state: download,
#      incomplete, staging and output trees, Soularr's journals, and the slskd
#      database volumes (a new account must not inherit queued transfers: slskd
#      re-requests them on start, under new ids, with nothing tracking them)
#   3. gives each slskd a NEW random Soulseek username and password in .env:
#      Soulseek is P2P, and an account that downloads without sharing gets blocked
#   4. starts Seekr (seeding its DB volume first if it is missing: ~25 minutes)
#   5. unless --keep-wanted: un-owns and wants PER_ARTIST albums each by household
#      names (unown-popular.py), and removes those albums from both stacks' beets
#      libraries so beets imports them instead of diverting them as duplicates
#   6. builds the fake share both slskd offer, if missing (make-fake-share.sh: hosts
#      with an anti-leecher plugin refuse users who share too little), starts
#      both slskd, waits for each to log in, then starts both Soularr
#
# Then keep the disk from filling:  ./sweep-output.sh --loop 300  (in the background)
# See README.md "Everyday use" and the notes at the top of docker-compose.yml.
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd -W 2>/dev/null || pwd)"   # Windows-style path for docker -v under Git Bash

PER_ARTIST=4
KEEP_WANTED=0
BUILD=0
while [ $# -gt 0 ]; do
  case "$1" in
    --per-artist) PER_ARTIST=$2; shift 2 ;;
    --keep-wanted) KEEP_WANTED=1; shift ;;
    --build) BUILD=1; shift ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

step() { echo; echo "==> $*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

[ -f .env ] || die ".env is missing; it carries the API keys and the Soulseek accounts (see README.md)"
docker info >/dev/null 2>&1 || die "Docker is not running"

# Set KEY=VALUE in .env, replacing an existing line or appending one.
set_env() {
  local key=$1 value=$2 tmp
  tmp=$(mktemp)
  awk -v k="$key" -v v="$value" 'BEGIN{done=0} $0 ~ "^"k"=" {print k"="v; done=1; next} {print} END{if(!done) print k"="v}' .env > "$tmp"
  cat "$tmp" > .env
  rm -f "$tmp"
}

random_hex() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-"$1"; }

# --- 1. images ---------------------------------------------------------------
step "Checking images"
SLSKD_IMAGE=${SLSKD_IMAGE:-$(sed -n 's/^SLSKD_IMAGE=//p' .env | tail -1)}
SLSKD_IMAGE=${SLSKD_IMAGE:-registry.example/slskd:perf3}
if [[ "$SLSKD_IMAGE" == */* ]]; then
  docker pull -q "$SLSKD_IMAGE" >/dev/null || echo "    WARNING: could not pull $SLSKD_IMAGE; using the local copy if there is one"
fi
docker image inspect "$SLSKD_IMAGE" >/dev/null 2>&1 || die "slskd image $SLSKD_IMAGE is not available"
version=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$SLSKD_IMAGE")
case "$version" in
  ""|0.0.1*|*65534*)
    die "$SLSKD_IMAGE reports version '${version}': a canary placeholder. Soularr reads it as a pre-0.22.2 slskd" \
        "and fails every album. Build it with the fork's tests/perf/build-image.sh (it sets the version), or set" \
        "SLSKD_IMAGE in .env to an image that has one" ;;
esac
echo "    slskd: $SLSKD_IMAGE ($version)"
if [ "$BUILD" = 1 ] || ! docker image inspect seekr-soularr:latest >/dev/null 2>&1 \
   || ! docker image inspect seekr-seekr:latest >/dev/null 2>&1; then
  # The version /api/status reports (F-03 of the 2026-09-28 config drive).
  SOULARR_VERSION="$(git describe --always --dirty 2>/dev/null || echo unknown)" \
    docker compose build seekr soularr
fi

# --- 2. stop and reset the download stacks -----------------------------------
step "Stopping the download stacks"
docker compose stop -t 90 soularr soularr2 >/dev/null 2>&1 || true
docker compose rm -sf slskd slskd2 >/dev/null 2>&1 || true
for v in slskd1-data slskd2-data; do
  if docker volume inspect "$v" >/dev/null 2>&1; then
    docker volume rm "$v" >/dev/null || die "could not remove volume $v (is a container still using it?)"
  fi
done

step "Clearing per-run state"
MSYS_NO_PATHCONV=1 docker run --rm -v "$HERE/media:/m1" -v "$HERE/media2:/m2" \
  -v "$HERE/slskd:/s1" -v "$HERE/slskd2:/s2" alpine sh -c '
  for m in /m1 /m2; do
    for d in slskd_downloads slskd_incomplete beets_staging completed to_review duplicates discarded _orphans music_download; do
      [ -d "$m/$d" ] && find "$m/$d" -mindepth 1 -maxdepth 1 ! -name .gitkeep -exec rm -rf {} +
    done
  done
  # slskd data, downloads and incomplete used to live under /app on the bind mount; now
  # the databases are on volumes and the rest is in the media trees. Logs are per run.
  for s in /s1 /s2; do
    rm -rf "$s/data" "$s/downloads" "$s/incomplete"
    [ -d "$s/logs" ] && find "$s/logs" -mindepth 1 -delete
  done
  true'
# Every *.json in a Soularr var dir is run state (journals, tallies, latches such as
# disk_pause.json, which is restored at startup). A glob rather than a list: the list
# missed disk_pause, corruptions, chat_captcha and more as features added them, and
# one drive's state leaked into the next (config drive 2026-09-28, F-19). Kept:
# config.ini, instance_id (the fleet identity), the beets library, logs, stats.db.
for d in soularr soularr2; do
  rm -f "$d"/*.json "$d"/*.tmp "$d"/.soularr.lock \
        "$d"/failure_list.txt "$d"/rejected_users.txt "$d"/corrupt_users.txt
done
echo "    download trees, slskd databases and Soularr journals cleared"

free_mb=$(df -m . | awk 'NR==2{print $4}')
[ "$free_mb" -ge 4000 ] || die "only ${free_mb} MB free after clearing; a drive needs several GB (see the README's disk notes)"
[ "$free_mb" -ge 8000 ] || echo "    WARNING: only ${free_mb} MB free; sweep often"

# --- 3. disposable Soulseek accounts ------------------------------------------
step "New Soulseek accounts"
user1="seekrtest$(random_hex 10)"; user2="seekrtest$(random_hex 10)"
set_env SLSKD1_SLSK_USERNAME "$user1"; set_env SLSKD1_SLSK_PASSWORD "$(random_hex 20)"
set_env SLSKD2_SLSK_USERNAME "$user2"; set_env SLSKD2_SLSK_PASSWORD "$(random_hex 20)"
echo "    stack 1: $user1"
echo "    stack 2: $user2"

step "Preparing media trees and beets configs"
./prepare-env.sh | sed 's/^/    /'

# --- 4. Seekr -----------------------------------------------------------------
if ! docker volume inspect seekr-profile-db >/dev/null 2>&1; then
  step "Seeding Seekr's database volume (first run: ~25 minutes)"
  ./seed-db.sh
fi
step "Starting Seekr"
docker compose up -d --no-deps seekr >/dev/null
deadline=$((SECONDS + 1800))
until [ "$(docker inspect -f '{{.State.Health.Status}}' seekr 2>/dev/null)" = healthy ]; do
  [ "$(docker inspect -f '{{.State.Running}}' seekr)" = true ] || die "seekr stopped; see: docker compose logs seekr"
  [ $SECONDS -lt $deadline ] || die "seekr not healthy after 30 minutes; see: docker compose logs seekr"
  sleep 10
done
echo "    healthy"

# --- 5. wanted set, and the beets libraries forget it --------------------------
if [ "$KEEP_WANTED" = 0 ]; then
  step "Wanted set: $PER_ARTIST album(s) per artist"
  marked=$(docker compose exec -T -e PER_ARTIST="$PER_ARTIST" seekr python < unown-popular.py)
  echo "    ${marked%%$'\n'*}"
  wanted=$(mktemp)
  trap 'rm -f "$wanted"' EXIT
  docker compose exec -T seekr python -c '
import sqlite3
c = sqlite3.connect("file:/db/seekr.db?mode=ro", uri=True, timeout=60)
rows = c.execute("SELECT ar.name, al.title FROM albums al JOIN artists ar ON ar.id = al.artist_id "
                 "WHERE al.wanted = 1 AND al.monitored = 1 AND al.owned = 0")
for artist, title in rows:
    print(artist + chr(9) + title)
' > "$wanted"
  step "Removing the wanted albums from both beets libraries"
  for d in soularr soularr2; do
    [ -f "$d/musiclibrary.db" ] || { echo "    $d: no beets library yet"; continue; }
    MSYS_NO_PATHCONV=1 docker run --rm -i --user 1000:1000 -v "$HERE/$d:/data" \
      -v "$HERE/forget-wanted-in-beets.py:/tool/forget.py:ro" --entrypoint python \
      seekr-soularr:latest /tool/forget.py /data/musiclibrary.db < "$wanted" | tail -1 | sed "s/^/    $d: /"
  done
fi

# --- 6. the download stacks ----------------------------------------------------
step "Fake share (for anti-leecher hosts)"
./make-fake-share.sh

step "Starting both slskd"
# a new named volume is owned by root, and slskd runs as uid 1000: create the volumes
# (with their containers) first and hand them over, or slskd cannot write its databases
docker compose create slskd slskd2 >/dev/null 2>&1
for v in slskd1-data slskd2-data; do
  MSYS_NO_PATHCONV=1 docker run --rm -v "$v:/d" alpine chown 1000:1000 /d
done
docker compose up -d --no-deps slskd slskd2 >/dev/null 2>&1
for pair in "slskd $user1" "slskd2 $user2"; do
  set -- $pair
  deadline=$((SECONDS + 180))
  until docker logs "$1" 2>&1 | grep -q "Logged in to the Soulseek server as $2"; do
    if [ $SECONDS -ge $deadline ]; then
      docker logs --tail 20 "$1" >&2
      die "$1 did not log in as $2 within 3 minutes"
    fi
    sleep 5
  done
  echo "    $1 logged in as $2"
done

step "Starting both Soularr"
docker compose up -d --no-deps soularr soularr2 >/dev/null
echo "    started"

echo
echo "Up. Seekr http://127.0.0.1:8000, Soularr APIs :8265 and :8266. $(df -m . | awk 'NR==2{print $4}') MB free."
echo "Now keep the disk from filling:  ./sweep-output.sh --loop 300   (in the background)"
echo "Stop the drive:  docker compose stop -t 90 soularr soularr2 && docker compose stop slskd slskd2"
