"""A file slskd will never accept again poisons every retry of that album+peer.

Diagnosed 2026-09-20 from Downloader1's compose log (95-file Benny Golson box set,
peer VirginiaCreeper). One track was cancelled while its slskd *enqueue task* was
still running, which left the transfer registered in the Soulseek client but absent
from slskd's own store. slskd then refused every later enqueue of it:

    WRN Ignoring concurrent download enqueue attempt; transfer for <file> from
        <peer> is tracked by the Soulseek client but not slskd

That ghost has no slskd id and never appears in transfers.get_downloads(), so
Soularr can neither see it nor cancel it. `requested_filenames` still holds 95
names, slskd only ever registers 94, and the "whole requested set registered" test
becomes unreachable. Every round therefore ended:

    Only 94 of 95 enqueued file(s) for VirginiaCreeper registered in slskd before
    registration stalled ... Abandoning the whole grab

and — because an enqueue stall charged the peer nothing — the re-search picked the
same poisoned candidate again. Five rounds, ~45 minutes, then every candidate was
exhausted, the album was denylisted and dropped from the Seekr wanted list with 52
of its files already on disk.

The fix has two halves, one per class below: charge the peer so the re-search moves
on, and say in the log which files slskd never accepted.
"""
import pytest

import soularr


def _dir(*ids):
    return {"directories": [{
        "directory": "dir",
        "files": [{"filename": f"dir\\t{i}.flac", "id": f"id{i}", "size": 100}
                  for i in ids],
    }]}


def _request(*ids):
    return [{"filename": f"dir\\t{i}.flac", "size": 100} for i in ids]


@pytest.fixture
def blocklist_on(monkeypatch):
    """Enable the download blocklist with a threshold above 1.

    The suite default is disabled with max_peer_download_failures = 1, which would
    make "charged the threshold" and "charged one failure" indistinguishable — the
    exact distinction these tests exist to pin.
    """
    monkeypatch.setattr(soularr, "enable_download_blocklist", True)
    monkeypatch.setattr(soularr, "max_peer_download_failures", 3)
    return soularr.download_blocklist


class TestThePeerIsCharged:
    def test_a_file_slskd_never_accepted_excludes_the_peer_from_the_album(
            self, s, mock_slskd, blocklist_on):
        # The ghost is deterministic: until slskd restarts, this peer can never
        # supply this album again. So it is charged the full threshold -- the same
        # treatment _coverage_ok gives a folder that is short of the tracklist --
        # rather than one failure that would still allow two more doomed rounds.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1, 2)

        assert s.slskd_do_enqueue("u", _request(1, 2, 3), "dir", album_id=17681537) is None

        assert s.is_album_user_blocked(
            blocklist_on, 17681537, "u", s.max_peer_download_failures)

    def test_an_unreadable_slskd_does_not_charge_the_peer(
            self, s, mock_slskd, blocklist_on):
        # Giving up because slskd went unreadable says nothing about the peer.
        # Charging it here would exclude good peers from albums during any slskd
        # blip -- the same outage shape that once emptied the wanted list.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.side_effect = (
            [_dir(1)] + [RuntimeError("slskd down")] * (s.ENQUEUE_STALL_POLLS + 2)
        )

        assert s.slskd_do_enqueue("u", _request(1, 2, 3), "dir", album_id=17681537) is None

        assert not s.is_album_user_blocked(
            blocklist_on, 17681537, "u", s.max_peer_download_failures)

    def test_without_an_album_id_nothing_is_charged(self, s, mock_slskd, blocklist_on):
        # monitor's single-file requeue enqueues without an album context. It must
        # keep working unchanged rather than charging a peer against album None.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1, 2)

        assert s.slskd_do_enqueue("u", _request(1, 2, 3), "dir") is None

        assert blocklist_on == {}

    def test_the_charge_is_skipped_when_the_blocklist_is_disabled(
            self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(soularr, "enable_download_blocklist", False)
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1, 2)

        assert s.slskd_do_enqueue("u", _request(1, 2, 3), "dir", album_id=1) is None

        assert soularr.download_blocklist == {}

    def test_a_blocklist_write_that_raises_still_abandons_the_grab(
            self, s, mock_slskd, blocklist_on, monkeypatch):
        # Best-effort, like _block_rollback_peers: a diagnostic must never turn a
        # handled enqueue failure into an exception out of the admit path.
        def boom(*args, **kwargs):
            raise OSError("disk full")
        monkeypatch.setattr(soularr, "save_download_blocklist", boom)
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1, 2)

        assert s.slskd_do_enqueue("u", _request(1, 2, 3), "dir", album_id=1) is None
        # And both registered files are still walked back.
        assert sorted(
            c.kwargs["id"] for c in mock_slskd.transfers.cancel_download.call_args_list
        ) == ["id1", "id2"]


class TestTheAlbumIdReachesTheEnqueue:
    """The charge is only worth anything if the admit path passes an album id.

    Driven through try_enqueue against the REAL slskd_do_enqueue rather than a
    stub, because a stub would pass whatever signature the test wrote and prove
    nothing about the call site.
    """

    def _album(self):
        return {"id": 17681537, "title": "Album", "artistName": "Artist"}

    def test_try_enqueue_charges_the_peer_for_a_ghosted_file(
            self, s, mock_slskd, blocklist_on, monkeypatch):
        directory = {"files": [{"filename": "t1.flac"}, {"filename": "t3.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        # slskd accepts t1 and never accepts t3 - the ghost.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1)

        ok, _ = s.try_enqueue(
            self._album(), [{"title": "t"}],
            {"u": {"flac": ["dir"]}}, "flac")

        assert ok is False
        assert s.is_album_user_blocked(
            blocklist_on, 17681537, "u", s.max_peer_download_failures)


class TestTheWarningNamesTheFiles:
    def test_it_names_the_files_slskd_never_accepted(self, s, mock_slskd, caplog):
        # "registration stalled" alone reads like a transient slowness, which is
        # what sent five rounds at the same dead candidate. The file slskd refused
        # is the whole diagnosis and Soularr already knows which one it is.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1, 2)

        with caplog.at_level("WARNING"):
            s.slskd_do_enqueue("u", _request(1, 2, 3), "dir")

        assert "t3.flac" in caplog.text
        assert "t1.flac" not in caplog.text

    def test_it_points_at_the_stuck_transfer_and_the_way_out(self, s, mock_slskd, caplog):
        # The operator-facing half: this state is unreachable through slskd's API
        # and only a restart clears it, so the log has to say so.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1, 2)

        with caplog.at_level("WARNING"):
            s.slskd_do_enqueue("u", _request(1, 2, 3), "dir")

        assert "restart" in caplog.text.lower()

    def test_a_long_shortfall_is_truncated(self, s, mock_slskd, caplog):
        # A peer that registers almost nothing would otherwise put the whole
        # tracklist in one log line -- 95 paths on the box set that found this bug.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = _dir(1)

        with caplog.at_level("WARNING"):
            s.slskd_do_enqueue("u", _request(*range(1, 21)), "dir")

        named = [n for n in range(2, 21) if f"t{n}.flac" in caplog.text]
        assert len(named) == 5
        assert "+14 more" in caplog.text
