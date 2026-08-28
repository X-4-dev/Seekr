"""
A rejection from one peer must not kill a healthy transfer at another.

handle_rejected used to keep the album alive only while some file was InProgress.
A multi-disk release can be served by different peers, so a refusal from the peer
holding disc 1 cancelled disc 2's perfectly good QUEUED transfer at another peer
and sent the whole release back to be re-searched from scratch.

That rule was deliberately narrow: deferring on a queued sibling used to hang the
album forever, because nothing bounded a permanently-queued file. _mark_queue_wedged
now bounds it unconditionally, so the deferral is safe — and these tests pin both
halves: the album survives, AND it is still bounded.
"""
import threading


def _f(fid, name, user, state, transferred=0):
    return {"username": user, "id": fid, "filename": name, "file_dir": "d",
            "size": 10,
            "status": {"state": state, "bytesTransferred": transferred,
                       "averageSpeed": 0}}


def _status_by_id(mapping):
    def side_effect(username, file_id):
        state, transferred = mapping[file_id]
        return {"state": state, "bytesTransferred": transferred,
                "averageSpeed": 0}
    return side_effect


def _album(files):
    return {"title": "T", "artist": "A", "reserved_users": ["u", "v"],
            "files": files}


class TestRejectionDoesNotKillAnotherPeersTransfer:
    def _common(self, s, monkeypatch):
        s.max_user_rejections = 3
        s.queued_grace_polls = 10
        s.enable_download_blocklist = False
        s.user_rejections = {}
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_rejections", lambda p, r: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete",
                            lambda files: cancelled.append(files))
        return cancelled

    def test_queued_at_another_peer_survives(self, s, mock_slskd, monkeypatch):
        cancelled = self._common(s, monkeypatch)
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Rejected", 0),
            "b": ("Queued, Remotely", 0),
        })
        grab_list = {1: _album([_f("a", "fa", "u", "Completed, Rejected"),
                                _f("b", "fb", "v", "Queued, Remotely")])}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert 1 in grab_list, (
            "peer u's refusal must not cancel peer v's queued disc"
        )
        assert cancelled == []
        # The refusal is still counted against the peer that made it.
        assert s.user_rejections.get("u") and len(s.user_rejections["u"]) == 1

    def test_queued_at_the_rejecting_peer_still_fails_fast(
            self, s, mock_slskd, monkeypatch):
        # A refusal means that peer's queue is full, so its OTHER queued tracks
        # are going nowhere either — the album should not wait on them.
        cancelled = self._common(s, monkeypatch)
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Rejected", 0),
            "b": ("Queued, Remotely", 0),
        })
        grab_list = {1: _album([_f("a", "fa", "u", "Completed, Rejected"),
                                _f("b", "fb", "u", "Queued, Remotely")])}
        failed = []
        s._poll_cycle(grab_list, failed, [], threading.Lock())
        assert 1 not in grab_list, "same-peer album must still fail immediately"
        assert cancelled
        assert [a["id"] for a in failed] == [1]

    def test_inprogress_at_the_rejecting_peer_still_protects(
            self, s, mock_slskd, monkeypatch):
        # Unchanged: a transfer already moving bytes is real progress, even from
        # the peer that refused a different track.
        cancelled = self._common(s, monkeypatch)
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Rejected", 0),
            "b": ("InProgress", 500),
        })
        grab_list = {1: _album([_f("a", "fa", "u", "Completed, Rejected"),
                                _f("b", "fb", "u", "InProgress", 500)])}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert 1 in grab_list
        assert cancelled == []

    def test_the_deferral_is_still_bounded(self, s, mock_slskd, monkeypatch):
        # The critical guarantee. Deferring on a queued sibling is only safe
        # because the wedge bound now runs for albums carrying a problem file
        # too. Without that this album would poll forever.
        cancelled = self._common(s, monkeypatch)
        s.queued_grace_polls = 3
        s.max_file_retries = 0          # exhausted -> straight to giving up
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Rejected", 0),
            "b": ("Queued, Remotely", 0),
        })
        grab_list = {1: _album([_f("a", "fa", "u", "Completed, Rejected"),
                                _f("b", "fb", "v", "Queued, Remotely")])}
        failed = []
        for poll in range(1, 30):
            s._poll_cycle(grab_list, failed, [], threading.Lock())
            if 1 not in grab_list:
                break
        assert 1 not in grab_list, (
            "the deferred album must still be released once peer v's disc "
            "proves wedged — otherwise this is the old infinite hang"
        )
        assert poll >= 3, "it must not be killed before the grace elapses"
        assert [a["id"] for a in failed] == [1]
