"""Stand-in metadata source for the importguard drive (copy of the one in
tests/test_beets_importguard.py)."""
import json, os, time
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin
from beets.plugins import BeetsPlugin


class GuardSrc(MetadataSourcePlugin):
    def candidates(self, items, artist, album, va_likely):
        # As slow as a real lookup, so albums reach the library add one by
        # one rather than all at once.
        time.sleep(float(os.environ.get("GUARD_LOOKUP_DELAY", "0.3")))
        tracks = [TrackInfo(title=i.title, track_id=f"{album}-{n}", index=n,
                            length=i.length)
                  for n, i in enumerate(sorted(items, key=lambda i: i.track), 1)]
        yield AlbumInfo(tracks=tracks, album=album, album_id=f"id-{album}",
                        artist="Guard Artist", artist_id="guard",
                        data_source=self.data_source)

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
