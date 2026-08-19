#!/usr/bin/env bash
# Seed the seekr-profile-db named volume from the real ../data/seekr.db and mark
# ~WANTED_TARGET albums wanted (owned=0, monitored=1) so Soularr has real work to
# do. Idempotent: recreates the volume from scratch each run.
#
#   ./seed-db.sh                        # default 300 wanted
#   WANTED_TARGET=500 ./seed-db.sh
#   VOLUME=seekr-scratch-db ./seed-db.sh   # seed a throwaway volume instead
#
# THE COPY IS VERIFIED, AND THAT IS NOT PARANOIA.
#
# This script used to `cp` the multi-GB database into the volume and trust it.
# On 2026-08-15 that produced a SILENTLY CORRUPT copy on this box: the source
# verified `ok`, the copy was byte-for-byte the same SIZE, and `quick_check`
# on the copy reported b-tree pages referenced twice. A bulk read of a >1GB
# file across Docker Desktop's Windows file sharing is the suspect. Nothing
# downstream would have noticed -- the container starts, most queries work,
# and whatever you then measured in this environment would be quietly wrong.
#
# So the copy now goes through SQLite's own page-level backup API where that
# is safe, and EVERY path ends in a mandatory quick_check that aborts the seed
# rather than handing you a bad database. A failed copy is retried.
#
# The WAL is why this is not simply "always use backup()". Reading a source
# read-only requires immutable=1, and immutable=1 does NOT read -wal -- so
# backing up straight from a source with a hot WAL would silently seed a
# database missing every transaction still sitting in it. A clean container
# stop does not checkpoint, so that WAL is routinely non-empty. When one is
# present we therefore copy both files and let SQLite replay the WAL on first
# open, exactly as before; the new quick_check covers that path too.
set -euo pipefail

WANTED_TARGET=${WANTED_TARGET:-300}
VOLUME=${VOLUME:-seekr-profile-db}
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
python - <<PY
import os, shutil, sqlite3, sys

SRC = "/src/seekr.db"
DST = "/db/seekr.db"
target = int(os.environ["WANTED_TARGET"])
has_wal = os.path.exists(SRC + "-wal")


def fresh_dst():
    for p in (DST, DST + "-wal", DST + "-shm"):
        if os.path.exists(p):
            os.remove(p)


def copy_once():
    """One attempt at an intact copy. See the header for why the WAL case
    cannot use the backup API."""
    fresh_dst()
    if has_wal:
        shutil.copyfile(SRC, DST)
        shutil.copyfile(SRC + "-wal", DST + "-wal")
        c = sqlite3.connect(DST)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # fold the WAL in
        c.close()
    else:
        src = sqlite3.connect("file:%s?immutable=1" % SRC, uri=True)
        dst = sqlite3.connect(DST)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()


def verify():
    c = sqlite3.connect(DST)
    rows = c.execute("PRAGMA quick_check(20)").fetchall()
    c.close()
    report = "\n".join(str(r[0]) for r in rows).strip()
    return report == "ok", report


how = "cp + WAL replay" if has_wal else "backup API"
for attempt in (1, 2, 3):
    print("  copy attempt %d (%s)" % (attempt, how), flush=True)
    copy_once()
    ok, report = verify()
    if ok:
        print("  integrity: ok")
        break
    print("  INTEGRITY FAILED: %s" % report.splitlines()[0][:160], flush=True)
else:
    sys.exit("ERROR: no intact copy after 3 attempts -- refusing to seed a "
             "corrupt database (see seed-db.sh header)")

c = sqlite3.connect(DST)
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
