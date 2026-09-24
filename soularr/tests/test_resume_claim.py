"""The import seam asks for its lease back before doing the irreversible act.

A stack that restarts finishes the albums already in its own staging tree. But
a clean stop RELEASED those leases, so by the time it imports, another stack may
hold them -- and the import is the irreversible act, the one that puts the album
in the collection.

MEASURED 2026-09-01 in the two-stack test environment: stack 1 imported album
340686 eight seconds after stack 2 claimed it, so stack 2 went on to re-download
an album stack 1 had just filed.

The existing fence asks claims.is_abandoned(), which is set only when a RENEW
comes back saying the album was lost. A restart is not that case: claims.reset()
clears _held AND _abandoned, so the album is not abandoned, it is simply not
held. The fence was asking the wrong question.
"""
import pytest


class TestReclaimForImport:
    def test_holding_the_lease_needs_no_network_call(self, s):
        """The common path. An album this worker already holds is imported
        without asking Seekr anything."""
        s.claims.reset()
        s.claims.track([7])
        calls = []
        s.claims.resume_claim = lambda ids: calls.append(ids) or []
        assert s.claims.may_import(7) is True
        assert calls == []

    def test_an_album_not_held_is_re_claimed(self, s, monkeypatch):
        s.claims.reset()
        asked = []
        monkeypatch.setattr(s, "resume_claims_remote",
                            lambda ids: asked.append(list(ids)) or [{"id": 7}])
        assert s.claims.may_import(7) is True
        assert asked == [[7]]
        # Granted albums are held again, so the heartbeat renews them for the
        # rest of the import.
        assert 7 in s.claims.held()

    def test_an_album_another_stack_now_holds_is_refused(self, s, monkeypatch):
        s.claims.reset()
        monkeypatch.setattr(s, "resume_claims_remote", lambda ids: [])
        assert s.claims.may_import(7) is False
        assert 7 not in s.claims.held()

    def test_a_seekr_outage_refuses_rather_than_assumes(self, s, monkeypatch):
        """Fail CLOSED. The whole design is that a worker which cannot reach
        Seekr goes idle rather than rogue; importing on the strength of an
        unanswered question is exactly the failure-converted-into-a-plausible-
        value shape. The bytes stay on disk and the next run retries.

        RAISES rather than returning False since 2026-09-02. Returning False said
        "Seekr answered no", which let recover_pending_imports treat the album as
        cleanly finished and reach `del loaded[album_id]` -- so an outage silently
        dropped every interrupted import from the journal and orphaned its staged
        bytes, making the "next run retries" sentence above untrue.
        """
        def _boom(ids):
            raise RuntimeError("seekr down")
        monkeypatch.setattr(s, "resume_claims_remote", _boom)
        s.claims.reset()
        with pytest.raises(s.claims.ClaimUnavailable):
            s.claims.may_import(7)

    def test_a_second_album_does_not_pay_another_connect_timeout(self, s, monkeypatch):
        """One outage answers for the whole pass.

        resume_claims_remote carries a 30s connect timeout and may_import asks per
        album, so N journaled imports against a dead Seekr cost N x 30s of serial
        dead time before the daemon does any work (MEASURED 2026-09-02: two
        albums, sixty seconds). The breaker makes that one timeout, not N.
        """
        asked = []

        def _boom(ids):
            asked.append(list(ids))
            raise RuntimeError("seekr down")
        monkeypatch.setattr(s, "resume_claims_remote", _boom)
        s.claims.reset()
        for album_id in (7, 8, 9):
            with pytest.raises(s.claims.ClaimUnavailable):
                s.claims.may_import(album_id)
        assert asked == [[7]], "only the first album may touch the network"

    def test_an_answer_closes_the_breaker_immediately(self, s, monkeypatch):
        """A blip must not idle the stack for the whole breaker window."""
        s.claims.reset()
        s.claims._block_resume()
        monkeypatch.setattr(s, "resume_claims_remote", lambda ids: [{"id": 7}])
        # Still blocked, so this album is refused without a call...
        with pytest.raises(s.claims.ClaimUnavailable):
            s.claims.may_import(7)
        # ...but an operator/heartbeat success reopens the road.
        s.claims._unblock_resume()
        assert s.claims.may_import(7) is True

    def test_an_abandoned_album_is_refused_without_asking(self, s, monkeypatch):
        """A renew already told us we lost it. Re-claiming would take it back
        from the stack Seekr gave it to."""
        s.claims.reset()
        s.claims.track([7])
        s.claims._abandon([7])
        asked = []
        monkeypatch.setattr(s, "resume_claims_remote",
                            lambda ids: asked.append(ids) or [{"id": 7}])
        assert s.claims.may_import(7) is False
        assert asked == []

    def test_a_missing_album_id_is_allowed(self, s):
        """Not every import path carries an id (older records, manual force
        imports). Refusing those would break importing entirely, and they are
        not the fleet case."""
        s.claims.reset()
        assert s.claims.may_import(None) is True


class TestResumeClaimsRemote:
    def test_posts_the_ids_and_returns_the_granted_albums(self, s, monkeypatch):
        seen = {}

        class _Resp:
            def raise_for_status(self): pass
            def json(self): return {"albums": [{"id": 7, "media": []}]}

        def _post(url, headers=None, json=None, timeout=None):
            seen["url"] = url
            seen["json"] = json
            return _Resp()

        monkeypatch.setattr(s.seekr.requests, "post", _post)
        s.seekr_host_url = "http://seekr:8000"
        s.worker_name = "stack1"
        got = s.resume_claims_remote([7, 8])
        assert seen["url"].endswith("/wanted/claim/resume")
        assert seen["json"] == {"worker": "stack1", "album_ids": [7, 8]}
        assert [a["id"] for a in got] == [7]

    def test_a_transport_failure_RAISES(self, s, monkeypatch):
        """The caller must tell "Seekr says another stack holds it" from "Seekr
        could not be answered". Returning [] for both would make an outage look
        like a refusal and strand every resumed album silently."""
        import requests as _requests

        def _post(*a, **k):
            raise _requests.exceptions.ConnectionError("down")

        monkeypatch.setattr(s.seekr.requests, "post", _post)
        s.seekr_host_url = "http://seekr:8000"
        s.worker_name = "stack1"
        # The transport error itself, not "anything": an `except Exception`
        # here also passed on a TypeError or NameError inside the function.
        with pytest.raises(_requests.exceptions.ConnectionError):
            s.resume_claims_remote([7])

    def test_an_empty_request_asks_nothing(self, s, monkeypatch):
        def _post(*a, **k):
            raise AssertionError("should not have been called")
        monkeypatch.setattr(s.seekr.requests, "post", _post)
        assert s.resume_claims_remote([]) == []


class TestDropFromWantedOrdering:
    """The lease is released AFTER the album leaves the wanted list, not before.

    Releasing first opens a window in which the album is unclaimed and still
    wanted, so another stack can claim it -- and then this stack's DELETE lands
    and un-wants it underneath the new holder. The other stack has already spent
    a claim slot, and will spend a search, on an album that was leaving the queue
    the whole time.

    MEASURED 2026-09-01: album 340686 was claimed by stack 2 at 05:16:33 and
    un-wanted by stack 1 at 05:17:51, from exactly this window.

    Holding the lease a few hundred milliseconds longer is the whole cost. The
    release still happens whichever way the DELETE goes -- this worker is
    finished with the album either way -- which is what stops a failed DELETE
    pinning the lease until it expires.
    """

    def _run(self, s, monkeypatch, delete_ok):
        order = []
        monkeypatch.setattr(s.claims, "release",
                            lambda ids: order.append(("release", list(ids))))
        monkeypatch.setattr(s, "delete_from_wanted",
                            lambda aid, reason=None: order.append(("delete", aid)) or delete_ok)
        monkeypatch.setattr(s, "record_failed_wanted_delete", lambda aid, reason=None: None)
        album = {"album_id": 7, "artist": "A", "title": "T"}
        result = s.importer._drop_from_wanted(album, "imported")
        return order, result

    def test_the_delete_happens_before_the_release(self, s, monkeypatch):
        order, result = self._run(s, monkeypatch, delete_ok=True)
        assert [step for step, _ in order] == ["delete", "release"], order
        assert result is True

    def test_the_release_still_happens_when_the_delete_fails(self, s, monkeypatch):
        """A failed DELETE must not pin the lease until it expires: this worker
        is done with the album either way, and the album stays wanted for
        whoever picks it up next."""
        order, result = self._run(s, monkeypatch, delete_ok=False)
        assert [step for step, _ in order] == ["delete", "release"], order
        assert result is False
