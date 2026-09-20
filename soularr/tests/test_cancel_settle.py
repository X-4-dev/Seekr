"""Don't cancel a transfer while slskd is still enqueueing it.

Cancelling a download whose slskd EnqueueAsync task is still running strands it:
slskd's Soulseek client keeps the transfer, slskd's own store never records it,
and from then on slskd refuses every re-enqueue of that file with

    Ignoring concurrent download enqueue attempt; transfer for <file> from
    <peer> is tracked by the Soulseek client but not slskd

The stranded transfer has no slskd id and never appears in
transfers.get_downloads(), so Soularr can neither see nor cancel it. It survives
until slskd restarts. See test_enqueue_ghost_transfer.py for what it then does
to the album, and slskd's own stack frame for where the cancel lands:

    System.Threading.Tasks.TaskCanceledException: A task was canceled.
       at slskd.Transfers.Downloads.DownloadService...<<EnqueueAsync>b__11>d.MoveNext()

MEASURED, from Downloader1's compose log (2026-09-20, 95-file album, 2970 state
transitions):

  * At the 09:59:24 mass cancel exactly ONE file was in 'Queued, Locally' --
    03 - Avalon.flac -- and it is the only transfer that ghosted. The other 51
    live files were all 'Queued, Remotely' and cancelled cleanly.
  * Across 189 files the enqueue task NEVER completed before the transfer had
    left 'Requested'. 189 of 189.

So "state is still Queued, Locally or Requested" is exactly "the enqueue task is
still running", and that is the window this module keeps cancels out of.

Fleet scale (three stacks, ~2 days): 36 births, 88 later refusals, arriving in
batches of up to 12 files of one album -- a mass cancel racing slskd's way
through a large enqueue, not twelve individually wedged files.
"""
import pytest

import soularr


def _downloads(*pairs, directory="dir"):
    """A get_downloads payload: (filename, state) pairs."""
    return {"directories": [{
        "directory": directory,
        "files": [{"filename": f, "id": f"id-{f}", "state": st, "size": 100}
                  for f, st in pairs],
    }]}


def _tracked(*names, username="u"):
    return [{"username": username, "filename": n, "id": f"id-{n}",
             "file_dir": "dir", "size": 100} for n in names]


@pytest.fixture
def settle_on(monkeypatch):
    monkeypatch.setattr(soularr, "cancel_settle_grace", 10)
    # No real sleeping: these tests assert on polling behaviour, not wall clock.
    monkeypatch.setattr(soularr.slskd_ops.time, "sleep", lambda _s: None)
    return soularr


class TestWaitOutMidEnqueue:
    def test_a_transfer_past_the_enqueue_is_not_waited_for(self, s, mock_slskd, settle_on):
        # 'Queued, Remotely' means the enqueue task has completed. Cancelling is
        # safe and must not be delayed -- this is the overwhelmingly common case.
        mock_slskd.transfers.get_downloads.return_value = _downloads(("a", "Queued, Remotely"))
        s.wait_out_mid_enqueue(_tracked("a"))
        assert mock_slskd.transfers.get_downloads.call_count == 1

    @pytest.mark.parametrize("state", ["Queued, Locally", "Requested"])
    def test_it_waits_while_a_transfer_is_still_enqueueing(
            self, s, mock_slskd, settle_on, state):
        # Both states mean a live EnqueueAsync task. Measured: the enqueue task
        # never completed before the transfer left 'Requested', 189 of 189.
        mock_slskd.transfers.get_downloads.side_effect = [
            _downloads(("a", state)),
            _downloads(("a", state)),
            _downloads(("a", "Queued, Remotely")),
        ]
        s.wait_out_mid_enqueue(_tracked("a"))
        assert mock_slskd.transfers.get_downloads.call_count == 3

    def test_it_gives_up_after_the_grace_and_lets_the_cancel_through(
            self, s, mock_slskd, settle_on, monkeypatch):
        # A genuinely wedged transfer must not hold the caller for ever. Past the
        # grace we cancel anyway and accept the ghost: leaving it live would mean
        # an untracked download filling a folder no album owns, which is what
        # _abandon() exists to prevent. The album is charged to the peer, so the
        # ghost no longer costs the album (see test_enqueue_ghost_transfer.py).
        clock = {"t": 0.0}
        monkeypatch.setattr(soularr.slskd_ops.time, "monotonic",
                            lambda: clock.__setitem__("t", clock["t"] + 4) or clock["t"])
        mock_slskd.transfers.get_downloads.return_value = _downloads(("a", "Queued, Locally"))
        s.wait_out_mid_enqueue(_tracked("a"))
        assert mock_slskd.transfers.get_downloads.call_count <= 4

    def test_a_grace_of_zero_disables_the_wait(self, s, mock_slskd, monkeypatch):
        # Restores the old behaviour byte-for-byte, and costs slskd nothing.
        monkeypatch.setattr(soularr, "cancel_settle_grace", 0)
        s.wait_out_mid_enqueue(_tracked("a"))
        mock_slskd.transfers.get_downloads.assert_not_called()

    def test_an_unreadable_slskd_does_not_hold_the_cancel(self, s, mock_slskd, settle_on):
        # If slskd can't be read we cannot tell mid-enqueue from anything else.
        # Cancelling blind is better than hanging: cancel_and_delete is on the
        # shutdown and operator-stop paths.
        mock_slskd.transfers.get_downloads.side_effect = RuntimeError("slskd down")
        s.wait_out_mid_enqueue(_tracked("a"))

    def test_a_transfer_slskd_does_not_list_is_not_waited_for(self, s, mock_slskd, settle_on):
        # Already gone, or never registered. Either way there is nothing to wait
        # for and waiting would burn the whole grace on every such file.
        mock_slskd.transfers.get_downloads.return_value = _downloads(("b", "Queued, Remotely"))
        s.wait_out_mid_enqueue(_tracked("a"))
        assert mock_slskd.transfers.get_downloads.call_count == 1

    def test_it_waits_for_every_peer_of_a_multi_peer_album(self, s, mock_slskd, settle_on):
        # A multi-disc album is supplied by several peers and cancel_and_delete
        # takes them all at once; a per-peer read is needed for each.
        seen = []

        def by_peer(username=None):
            seen.append(username)
            return _downloads(("a", "Queued, Remotely"))
        mock_slskd.transfers.get_downloads.side_effect = by_peer
        s.wait_out_mid_enqueue(_tracked("a", username="u1") + _tracked("a", username="u2"))
        assert sorted(seen) == ["u1", "u2"]


class TestEveryCancelPathWaits:
    def test_cancel_and_delete_waits_before_it_cancels(
            self, s, mock_slskd, settle_on, monkeypatch, tmp_path):
        # Ordering is the whole point: a wait that happens after the cancel is
        # no wait at all. Recorded against one shared log.
        monkeypatch.setattr(soularr, "slskd_download_dir", str(tmp_path))
        order = []
        mock_slskd.transfers.get_downloads.side_effect = (
            lambda username=None: order.append("wait") or _downloads(("a", "Queued, Remotely")))
        mock_slskd.transfers.cancel_download.side_effect = (
            lambda **kw: order.append("cancel"))

        s.cancel_and_delete(_tracked("a"))

        assert order == ["wait", "cancel"]

    def test_an_abandoned_grab_waits_before_it_cancels(
            self, s, mock_slskd, settle_on, monkeypatch):
        # _abandon() is the single most dangerous cancel there is: its files were
        # enqueued seconds ago, so they are the MOST likely to still be
        # mid-enqueue. This is the path that produced the batch ghosts.
        monkeypatch.setattr(soularr, "enable_download_blocklist", False)
        order = []
        polls = {"n": 0}

        def downloads(username=None):
            polls["n"] += 1
            # Registration never completes: 1 of 2 files, so the grab is abandoned.
            order.append("poll")
            return _downloads(("dir\\t1.flac", "Queued, Remotely"))
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.side_effect = downloads
        mock_slskd.transfers.cancel_download.side_effect = (
            lambda **kw: order.append("cancel"))

        files = [{"filename": "dir\\t1.flac", "size": 1},
                 {"filename": "dir\\t2.flac", "size": 1}]
        assert s.slskd_do_enqueue("u", files, "dir") is None
        # The last poll before the first cancel is the settle read.
        assert "cancel" in order
        assert order[order.index("cancel") - 1] == "poll"
