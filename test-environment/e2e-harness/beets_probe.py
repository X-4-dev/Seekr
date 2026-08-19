"""Read-only probe: what does beets' autotagger actually decide about an album
folder, under whichever config BEETSDIR points at?

Mutates nothing -- it calls the autotag API directly instead of `beet import`, so
no files move, no library row is written. Prints the loaded plugin list (the thing
that decides whether a metadata source exists at all), then the best candidate and
the recommendation for each folder given on the command line.

    docker exec -e BEETSDIR=/data/beets soularr python /tmp/beets_probe.py "/media/to_review/Radiohead - OK Computer (1997)"
"""
import sys
import os

from beets import config, plugins, util
from beets.autotag import match as autotag_match
from beets.importer import ImportSession
from beets import library
from beets.util import syspath


def probe(folder):
    from beets.importer import ImportTask
    import mediafile

    items = []
    for root, _dirs, names in os.walk(folder):
        for name in sorted(names):
            path = os.path.join(root, name)
            try:
                items.append(library.Item.from_path(syspath(path)))
            except (mediafile.UnreadableFileError, OSError):
                pass
    print(f"\n=== {folder}")
    print(f"    readable audio items: {len(items)}")
    if not items:
        return
    art = items[0].albumartist or items[0].artist
    alb = items[0].album
    print(f"    tags say: artist={art!r} album={alb!r}")
    try:
        prop = autotag_match.tag_album(items)
    except Exception as exc:  # noqa: BLE001 - diagnostic
        print(f"    tag_album RAISED {type(exc).__name__}: {exc}")
        return
    if isinstance(prop, tuple):
        prop = prop[-1]
    cands = list(prop.candidates)
    print(f"    candidates: {len(cands)}   recommendation: {prop.recommendation}")
    for cand in cands[:5]:
        info = cand.info
        print(
            f"      dist={cand.distance.distance:.4f} "
            f"src={info.data_source} {info.artist!r} - {info.album!r} "
            f"({info.year}) tracks={len(info.tracks)} "
            f"missing={len(cand.extra_items)}/{len(cand.extra_tracks)} "
            f"mb={info.album_id}"
        )
        keys = sorted(cand.distance.keys())
        print(f"        penalties: {keys}")


def main():
    config.read()
    try:
        plugins.load_plugins(config["plugins"].as_str_seq())
    except TypeError:
        plugins.load_plugins()
    plugins.send("pluginload")
    loaded = [p.name for p in plugins.find_plugins()]
    print(f"BEETSDIR={os.environ.get('BEETSDIR')}")
    print(f"loaded plugins: {loaded or 'NONE'}")
    print(f"strong_rec_thresh: {config['match']['strong_rec_thresh'].get()}")
    for folder in sys.argv[1:]:
        probe(folder)


if __name__ == "__main__":
    main()
