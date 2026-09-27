"""
Remove the wanted albums from one stack's beets library, so an end-to-end run
processes them fully instead of beets diverting them as duplicates.

Reads "artist<TAB>title" lines on stdin (the wanted list) and deletes every
library album whose albumartist and album match after normalisation. Library
rows only -- never files. One process and one transaction: a `beet remove` per
album takes minutes on this box and holds the library lock long enough to fail
a concurrent import, so run this while the stack's Soularr is STOPPED.

Runs inside the Soularr image, which has beets:
    docker run --rm -i --user 1000:1000 -v "<stack dir>:/data" \
        -v "<this file>:/tool/forget.py:ro" --entrypoint python \
        seekr-soularr:latest /tool/forget.py /data/musiclibrary.db < wanted.tsv

start-test-env.sh does this for both stacks.
"""
import re
import sys
import unicodedata

from beets.library import Library


def norm(s):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", s or "").lower())


wanted = set()
for line in sys.stdin:
    parts = line.rstrip("\r\n").split("\t")
    if len(parts) == 2:
        wanted.add((norm(parts[0]), norm(parts[1])))

lib = Library(sys.argv[1])
doomed = [a for a in lib.albums() if (norm(a.albumartist), norm(a.album)) in wanted]
with lib.transaction():
    for album in doomed:
        print(f"  forgot {album.id}: {album.albumartist} - {album.album}")
        album.remove(delete=False, with_items=True)
print(f"{sys.argv[1]}: removed {len(doomed)} album(s) matching {len(wanted)} wanted; "
      f"{len(lib.albums())} left")
