"""tools/sync_telemetry_report.py — the reader for a full sync's telemetry
file (sync.sync_all_artists writes it; see sync._SyncTelemetry)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools import sync_telemetry_report as rpt


def _artist(i, name, **timings):
    return {"t": "artist", "i": i, "id": i, "name": name, "albums": 10,
            "tracks": 2, "deduped": 0, "art": 0, "errors": 0,
            "error_sample": [], "timings": timings, "pool_tasks": 2,
            "pool_queued_s": 3.0, "pool_run_s": 1.0, "at": float(i)}


def _hb(at, done, queue, discogs_req, discogs_wait, mb_req=0, hits=0):
    return {"t": "hb", "at": at, "done": done, "album_queue": queue,
            "sources": {"discogs": {"req": discogs_req, "wait_s": discogs_wait,
                                    "429": hits},
                        "musicbrainz": {"req": mb_req, "wait_s": 0.0, "429": 0}}}


RECORDS = [
    {"t": "start", "at": 0.0, "utc": "2026-10-02T10:00:00+00:00",
     "artists": 2, "total": 5, "workers": 4, "params": {"track_scope": "missing"}},
    _artist(1, "Mozart", listings=100.0, list_discogs=100.0, tracks=40.0, art=5.0),
    _artist(2, "Small", listings=1.0, list_discogs=1.0, tracks=2.0),
    _hb(60.0, 1, 30, discogs_req=120, discogs_wait=600.0, mb_req=60),
    _hb(120.0, 2, 5, discogs_req=60, discogs_wait=60.0, hits=3),
    {"t": "end", "at": 120.0, "artists": 2, "albums": 20, "tracks": 4, "errors": 0},
]


class ReportTest(unittest.TestCase):
    def _run(self, lines: list[str], *args) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sync-20261002T100000Z.jsonl"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rpt.main([tmp, *args])  # the directory: newest file is read
            return out.getvalue()

    def test_summarises_phases_pool_pacing_and_heaviest_artists(self):
        out = self._run([json.dumps(r) for r in RECORDS], "--top", "1")
        self.assertIn("2 done of 2 selected (5 in library)", out)
        self.assertIn("album tasks  4", out)
        self.assertIn("mean 1.50s per task", out)  # 6s queued over 4 tasks
        self.assertIn("max 30", out)  # queue depth
        # discogs: 180 requests over 120 s, 660 s waited -> 3.67 s each.
        self.assertIn("discogs", out)
        self.assertIn("180 requests,    90.0/min, avg wait 3.67s, 3 429s", out)
        top = out.split("Top 1 artists")[1]
        self.assertIn("Mozart", top)
        self.assertNotIn("Small", top)

    def test_a_durations_run_reports_what_it_filled_and_its_rate(self):
        recs = [dict(r) for r in RECORDS]
        recs[0] = dict(recs[0], params={"track_scope": "missing",
                                        "fill_durations": True,
                                        "durations_only": True})
        recs[1] = dict(recs[1], durations=7, durations_unreachable=1)
        recs[2] = dict(recs[2], durations=3, durations_unreachable=0)
        out = self._run([json.dumps(r) for r in recs])
        # 4 album tasks over 120 s.
        self.assertIn("10 track durations filled; 1 album(s) left unstamped "
                      "for a source outage; 4 album tasks = 0.0/s", out)

    def test_a_pipeline_run_counts_its_albums_apart_from_the_album_pool(self):
        recs = [dict(r) for r in RECORDS]
        recs[0] = dict(recs[0], params={"track_scope": "missing",
                                        "fill_durations": True})
        recs[1] = dict(recs[1], durations=7, durations_unreachable=0,
                       dur_tasks=200, dur_queued_s=400.0, dur_run_s=100.0)
        recs[2] = dict(recs[2], durations=3, durations_unreachable=0,
                       dur_tasks=40, dur_queued_s=80.0, dur_run_s=20.0)
        recs[3] = dict(recs[3], stage_queues={"deezer": 900, "musicbrainz": 10})
        recs[4] = dict(recs[4], stage_queues={"deezer": 100, "musicbrainz": 0})
        out = self._run([json.dumps(r) for r in recs])
        # The rate is the pipeline's 240 albums over 120 s, not the pool's 4.
        self.assertIn("240 album tasks = 2.0/s", out)
        self.assertIn("album tasks  4", out)  # the album pool, unchanged
        pipe = out.split("Duration pipeline")[1]
        self.assertIn("albums       240: queued 8m00s", pipe)
        self.assertIn("deezer       stage queue median 900, p95 900, max 900", pipe)
        # The pacing table's queue column counts the stages too: 30 + 910.
        self.assertIn("   940  ", out.split("Source pacing")[1])

    def test_a_plain_sync_has_no_durations_line(self):
        out = self._run([json.dumps(r) for r in RECORDS])
        self.assertNotIn("durations filled", out)

    def test_a_torn_last_line_and_no_end_record_are_reported(self):
        lines = [json.dumps(r) for r in RECORDS[:-1]] + ['{"t": "artist", "na']
        out = self._run(lines, "--top", "1")
        self.assertIn("skipped unparseable line", out)
        self.assertIn("NO end record", out)
