"""Slow import stage after the library add, for the importguard drive (copy of
the one in tests/test_beets_importguard.py)."""
import json, os, time
from beets.plugins import BeetsPlugin


class GuardStage(BeetsPlugin):
    """After the library add: slow, records each album, and with
    GUARD_STOP_AFTER=N asks importguard to stop once N albums got here."""

    def __init__(self):
        super().__init__()
        self.import_stages = [self.slow]
        self.seen = 0

    def slow(self, session, task):
        if not getattr(task, "is_album", False) or not task.imported_items():
            return
        self.seen += 1
        with open(os.environ.get("GUARD_LOG", "/tmp/guard.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"stage": task.imported_items()[0].album}) + "\n")
        stop_after = int(os.environ.get("GUARD_STOP_AFTER", "0"))
        if stop_after and self.seen == stop_after:
            import beetsplug.importguard as guard
            guard.request_stop()
        time.sleep(float(os.environ.get("GUARD_DELAY", "1.0")))
