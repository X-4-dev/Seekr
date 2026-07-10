#!/usr/bin/env bash
# Seed the seekr-profile-db named volume from the real ../data/seekr.db and mark
# ~WANTED_TARGET albums wanted (owned=0, monitored=1) so Soularr has real work to
# do. Idempotent: recreates the volume from scratch each run.
#
#   ./seed-db.sh            # default 300 wanted
#   WANTED_TARGET=500 ./seed-db.sh
set -euo pipefail

WANTED_TARGET=${WANTED_TARGET:-300}
VOLUME=seekr-profile-db
SRC_DATA="$(cd "$(dirname "$0")/.." && pwd -W)/data"

if [ ! -f "$SRC_DATA/seekr.db" ]; then
  echo "ERROR: $SRC_DATA/seekr.db not found" >&2
  exit 1
fi

echo ">> Recreating volume $VOLUME"
docker volume rm "$VOLUME" >/dev/null 2>&1 || true
docker volume create "$VOLUME" >/dev/null

echo ">> Seeding DB from $SRC_DATA/seekr.db and marking $WANTED_TARGET wanted"
MSYS_NO_PATHCONV=1 docker run --rm \
  -e WANTED_TARGET="$WANTED_TARGET" \
  -v "$SRC_DATA":/src:ro \
  -v "$VOLUME":/db \
  python:3.12-slim bash -c '
set -e
cp /src/seekr.db /db/seekr.db
[ -f /src/seekr.db-wal ] && cp /src/seekr.db-wal /db/seekr.db-wal || true
python - <<PY
import sqlite3, os
target = int(os.environ["WANTED_TARGET"])
c = sqlite3.connect("/db/seekr.db")
c.execute("PRAGMA wal_checkpoint(TRUNCATE)")   # fold copied WAL into the main db
elig = "wanted=1 AND monitored=1 AND owned=0"  # Soularrs wanted-missing filter
cur = c.execute(f"SELECT count(*) FROM albums WHERE {elig}").fetchone()[0]
print("  eligible-wanted before:", cur)
need = max(0, target - cur)
if need:
    # Prefer already-monitored, unowned albums so we do not flip monitored.
    c.execute(
        "UPDATE albums SET wanted=1 WHERE id IN "
        "(SELECT id FROM albums WHERE owned=0 AND monitored=1 AND wanted=0 LIMIT ?)",
        (need,))
    c.commit()
cur = c.execute(f"SELECT count(*) FROM albums WHERE {elig}").fetchone()[0]
still = max(0, target - cur)
if still:
    # Fallback: not enough already-monitored unowned albums; monitor some more.
    c.execute(
        "UPDATE albums SET wanted=1, monitored=1 WHERE id IN "
        "(SELECT id FROM albums WHERE owned=0 AND wanted=0 LIMIT ?)",
        (still,))
    c.commit()
cur = c.execute(f"SELECT count(*) FROM albums WHERE {elig}").fetchone()[0]
print("  eligible-wanted after: ", cur)
c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
c.close()
PY
# The seekr container runs as uid 1000; this seed container runs as root, so
# hand the DB + volume to 1000 or seekr cannot open it read-write.
chown -R 1000:1000 /db
'
echo ">> Done. Bring up the stack with:  docker compose up -d --build"
