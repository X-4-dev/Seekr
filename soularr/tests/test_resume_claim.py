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
        value shape. The bytes stay on disk and the next run retries."""
        def _boom(ids):
            raise RuntimeError("seekr down")
        monkeypatch.setattr(s, "resume_claims_remote", _boom)
        s.claims.reset()
        assert s.claims.may_import(7) is False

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
        try:
            s.resume_claims_remote([7])
            raised = False
        except Exception:
            raised = True
        assert raised

    def test_an_empty_request_asks_nothing(self, s, monkeypatch):
        def _post(*a, **k):
            raise AssertionError("should not have been called")
        monkeypatch.setattr(s.seekr.requests, "post", _post)
        assert s.resume_claims_remote([]) == []
