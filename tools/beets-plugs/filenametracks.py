"""Fill in missing track numbers and titles from an album's filenames.

With no track number and no title in the tags, beets tells an album's tracks apart by
length alone, and a difference inside `match.track_length_grace` (10s) costs nothing.
Tracks within 10s of each other are exact ties, which beets hands out in file order,
so an album it identified correctly is imported with those tracks swapped. Seen on the
Soularr stacks and the music server (2026-09-28): Maria McKee - High Dive, 8 of 14
tracks swapped in pairs, every pair within 10s.

beets' `fromfilename` reads `01 - Title.flac`. It cannot read
`Artist - Album - 01 - Title.flac`: that parses as artist - title - tag, the "tag"
differs per file so it gives up, and falls back to the whole filename as the title
with no track number. The tracks then land right, but the album scores 51.5% instead
of 82.4%, low enough to park.

This plugin looks for the track number *column*: a number, then a separator, then a
title, after text that is identical in every filename of the album (usually nothing,
or `Artist - Album - `). Every filename has to fit, and no two files in one folder may
share a number, or nothing changes. Only a track number of 0 and an empty title are
filled, plus a title that is the whole filename (what `fromfilename` leaves behind), so
real tags always win. It changes nothing else, and never raises into an import.

List it before `fromfilename` in `plugins:`: both run at `import_task_start`, in that
order, and titles filled here are ones `fromfilename` then leaves alone.

The music server's copy is tools/beets-plugs/filenametracks.py, kept byte-identical.
"""
import os
import re

from beets.plugins import BeetsPlugin
from beets.util import displayable_path

_SEPARATORS = r"\s._\-)\]"

# A track number, optionally disc-track (`1-03`), that starts the name or follows a
# separator (so `(2003)` never yields `003`), then separators, then a non-empty title.
_NUMBER = re.compile(
    rf"(?<![^{_SEPARATORS}(\[])(?:(?P<disc>\d{{1,2}})-)?(?P<track>\d{{1,3}})"
    rf"[{_SEPARATORS}]+(?P<title>\S.*)$"
)


def _candidates(stem):
    """{prefix: (disc, track, title)} for every place a track number could start."""
    found = {}
    for pos in range(len(stem)):
        m = _NUMBER.match(stem, pos)
        if m:
            found[stem[:pos]] = (int(m["disc"] or 0), int(m["track"]), m["title"].strip())
    return found


def parse(paths):
    """[(disc, track, title)] for each path, from one number column shared by every
    filename, or None if there is no such column. The shortest shared prefix wins, so
    `01 - 99 Luftballons` is track 1, not track 99."""
    stems, folders = [], []
    for path in paths:
        path = displayable_path(path)
        stems.append(os.path.splitext(os.path.basename(path))[0])
        folders.append(os.path.dirname(path))
    per_file = [_candidates(stem) for stem in stems]
    shared = set.intersection(*(set(c) for c in per_file)) if per_file else set()
    for prefix in sorted(shared, key=len):
        parsed = [c[prefix] for c in per_file]
        keys = {(folder, disc, track) for folder, (disc, track, _) in zip(folders, parsed)}
        if len(keys) == len(parsed):
            return parsed
    return None


class FilenameTracks(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.register_listener("import_task_start", self.filename_task)

    def filename_task(self, task, session):
        # Only a better guess at the tags: failing must not fail the import.
        try:
            self._fill(task.items)
        except Exception as exc:
            self._log.warning("could not read track numbers from filenames: {}", exc)

    def _fill(self, items):
        def stem(item):
            return os.path.splitext(os.path.basename(displayable_path(item.path)))[0]

        def title_missing(item):
            return not item.title or item.title == stem(item)

        if not any(item.track == 0 or title_missing(item) for item in items):
            return
        parsed = parse([item.path for item in items])
        if parsed is None:
            return
        filled = 0
        for item, (disc, track, title) in zip(items, parsed):
            changed = False
            if title_missing(item):
                item.title = title
                changed = True
            if item.track == 0:
                item.track = track
                changed = True
                if disc and not item.disc:
                    item.disc = disc
            filled += changed
        if filled:
            self._log.info("track numbers/titles from filenames for {} of {} files",
                           filled, len(items))
