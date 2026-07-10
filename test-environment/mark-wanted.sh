#!/usr/bin/env bash
# Replace Seekr's wanted list with a curated set of studio albums from the
# artists in wanted-artists.txt. Runs against the LIVE seekr container, so the
# stack can stay up. Soularr applies the new list at its next wanted refresh —
# restart soularr to apply immediately.
#
#   ./mark-wanted.sh                 # PER_ARTIST=15 (~300 albums for 20 artists)
#   PER_ARTIST=25 ./mark-wanted.sh
set -euo pipefail
PER_ARTIST=${PER_ARTIST:-15}
HERE="$(cd "$(dirname "$0")" && pwd)"

if ! docker ps --format '{{.Names}}' | grep -qx seekr; then
  echo "ERROR: the 'seekr' container is not running (start the stack first)." >&2
  exit 1
fi

# Read the artist list (skip comments/blanks) into an array, then stream the
# marker script over stdin and pass the artists as argv. Avoids docker cp and the
# MSYS path-conversion of container-side paths on Windows/git-bash.
ARTISTS=()
while IFS= read -r line; do
  ARTISTS+=("$line")
done < <(grep -vE '^[[:space:]]*(#|$)' "$HERE/wanted-artists.txt")

if [ "${#ARTISTS[@]}" -eq 0 ]; then
  echo "ERROR: no artists in wanted-artists.txt" >&2
  exit 1
fi

docker exec -i -e PER_ARTIST="$PER_ARTIST" seekr python - "${ARTISTS[@]}" < "$HERE/mark_wanted.py"

echo
echo "Apply now with:  docker compose restart soularr"
