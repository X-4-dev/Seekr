"""Never delete a local file for a cancel that did not take (H3).

`cancel_and_delete`'s docstring promised:

    Every cancel completes before any delete, so a file is never removed while
    slskd may still write it.

That held only when the cancel SUCCEEDED. `_cancel_one` caught every exception,
logged a warning and returned, and the delete loop then removed the local file
regardless. With slskd still transferring, it re-creates the just-deleted file
under its CLEAN name with nothing tracking it -- copy A of the double-download
shape in docs/handoff-2026-09-19-soularr-double-downloads.md §9, whose re-search
copy B then collides with it and is the one left `_<ticks>`-suffixed.

OBSERVED LIVE 2026-09-20 in test-environment/, the first time anywhere -- it was
0 across all three production stacks:

    [WARNING|slskd_ops|L185] Failed to cancel download ...\\7. Intergalactic.flac
      for gariig
    requests.exceptions.HTTPError: 500 Server Error: Internal Server Error for
      url: .../transfers/downloads/gariig/909c3e48-...?remove=True

Which is exactly the trigger §9 predicted: "an slskd outage or restart, a 5xx,
or a connection reset".

The rule this module pins: a local file is deleted only once the transfer is
confirmed GONE or ENDED. Anything else -- still live, or unreadable -- keeps the
bytes, and the reaper deals with them.
"""
import pytest

import soularr


def _file(name="a.flac", file_id="id-a", username="u"):
    return {"username": username, "id": file_id, "file_dir": "dir",
            "filename": f"dir\\{name}", "size": 100}


@pytest.fixture
def dl_dir(s, monkeypatch, tmp_path):
    """A real download dir holding one file per tracked transfer."""
    monkeypatch.setattr(soularr, "slskd_download_dir", str(tmp_path))
    folder = tmp_path / "dir"
    folder.mkdir()
    return folder


def _write(dl_dir, *names):
    for n in names:
        (dl_dir / n).write_bytes(b"x" * 10)


class TestASuccessfulCancelStillDeletes:
    def test_the_local_file_goes(self, s, mock_slskd, dl_dir):
        _write(dl_dir, "a.flac")
        s.cancel_and_delete([_file()])
        assert not (dl_dir / "a.flac").exists()


class TestACancelThatRaised:
    def test_a_transfer_that_is_gone_is_safe_to_delete(
            self, s, mock_slskd, dl_dir, monkeypatch):
        # slskd 404s the transfer: it no longer exists, so the cancel was moot and
        # nothing can be writing the file. Deleting is correct and keeps the
        # download dir clean.
        _write(dl_dir, "a.flac")
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: True)

        s.cancel_and_delete([_file()])

        assert not (dl_dir / "a.flac").exists()

    def test_a_transfer_still_live_keeps_its_bytes(
            self, s, mock_slskd, dl_dir, monkeypatch, caplog):
        # THE BUG. slskd is still transferring; deleting now is what lets it
        # re-create the file clean and untracked.
        _write(dl_dir, "a.flac")
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: False)
        mock_slskd.transfers.get_download.return_value = {"state": "InProgress"}

        with caplog.at_level("WARNING"):
            s.cancel_and_delete([_file()])

        assert (dl_dir / "a.flac").exists(), "bytes must be kept for the reaper"
        assert "a.flac" in caplog.text

    def test_a_transfer_that_has_ended_is_safe_to_delete(
            self, s, mock_slskd, dl_dir, monkeypatch):
        # The cancel call failed but the transfer is in a terminal state, so
        # nothing is writing the file.
        _write(dl_dir, "a.flac")
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: False)
        mock_slskd.transfers.get_download.return_value = {"state": "Completed, Cancelled"}

        s.cancel_and_delete([_file()])

        assert not (dl_dir / "a.flac").exists()

    def test_a_re_read_that_404s_means_gone_and_is_safe_to_delete(
            self, s, mock_slskd, dl_dir, monkeypatch):
        # Measured live: slskd answers a nonexistent transfer with 404 and an
        # EMPTY body, and slskd_api installs a session-wide raise_for_status hook
        # -- so the re-read RAISES rather than returning anything. That 404 still
        # means slskd no longer holds the transfer, so the file is safe to delete.
        #
        # _download_is_missing's own slow probe cannot see this: it goes through
        # the same hooked session, so it raises and reports "not missing". Its
        # fast path (exc.response.status_code) covers the real cancel_download
        # failure, but this function must not depend on which of the two fired.
        class _Resp:
            status_code = 404

        class _Gone(Exception):
            response = _Resp()

        _write(dl_dir, "a.flac")
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: False)
        mock_slskd.transfers.get_download.side_effect = _Gone()

        s.cancel_and_delete([_file()])

        assert not (dl_dir / "a.flac").exists()

    def test_an_unreadable_slskd_keeps_the_bytes(
            self, s, mock_slskd, dl_dir, monkeypatch):
        # Cancel failed AND the state cannot be read. We do not know whether slskd
        # is still writing, and the reaper can always clean up later -- but an
        # untracked re-created copy is exactly the bug. Keep them.
        _write(dl_dir, "a.flac")
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: False)
        mock_slskd.transfers.get_download.side_effect = RuntimeError("slskd down")

        s.cancel_and_delete([_file()])

        assert (dl_dir / "a.flac").exists()

    def test_one_unconfirmed_cancel_does_not_spare_the_others(
            self, s, mock_slskd, dl_dir, monkeypatch):
        # The decision is PER FILE. An album is usually cancelled as a batch, and
        # holding every file's bytes because one cancel failed would fill the
        # download dir with copies the next grab then collides with.
        _write(dl_dir, "a.flac", "b.flac")

        def cancel(username=None, id=None, remove=None):
            if id == "id-a":
                raise RuntimeError("500")
        mock_slskd.transfers.cancel_download.side_effect = cancel
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: False)
        mock_slskd.transfers.get_download.return_value = {"state": "InProgress"}

        s.cancel_and_delete([_file("a.flac", "id-a"), _file("b.flac", "id-b")])

        assert (dl_dir / "a.flac").exists(), "the unconfirmed one is kept"
        assert not (dl_dir / "b.flac").exists(), "the confirmed one still goes"

    def test_it_holds_when_the_cancels_run_concurrently(
            self, s, mock_slskd, dl_dir, monkeypatch):
        # The operator stop path passes workers > 1, so the confirmation has to
        # survive being computed on a pool thread and read back on the caller's.
        _write(dl_dir, "a.flac", "b.flac")

        def cancel(username=None, id=None, remove=None):
            if id == "id-a":
                raise RuntimeError("500")
        mock_slskd.transfers.cancel_download.side_effect = cancel
        monkeypatch.setattr(soularr.slskd_ops, "_download_is_missing", lambda file, exc: False)
        mock_slskd.transfers.get_download.return_value = {"state": "InProgress"}

        s.cancel_and_delete([_file("a.flac", "id-a"), _file("b.flac", "id-b")],
                            workers=2)

        assert (dl_dir / "a.flac").exists()
        assert not (dl_dir / "b.flac").exists()
