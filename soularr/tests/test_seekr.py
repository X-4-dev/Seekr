"""Tests for the Seekr wanted-list HTTP helpers."""
from unittest.mock import MagicMock

import pytest
import requests


class TestDeleteFromWanted:
    def test_success(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001/"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is True
        url = delete.call_args.args[0]
        assert url == "http://seekr:8001/albums/5/wanted"

    def test_request_exception_returns_false(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        monkeypatch.setattr(s.requests, "delete",
                            MagicMock(side_effect=requests.exceptions.ConnectionError("down")))
        assert s.delete_from_wanted(5) is False

    def test_transient_failure_is_retried_then_succeeds(self, s, monkeypatch):
        # A missed DELETE leaves the album wanted (and re-downloadable mid-stream),
        # so transient failures are retried before giving up.
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(side_effect=[requests.exceptions.Timeout("slow"), resp])
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is True
        assert delete.call_count == 2

    def test_persistent_failure_gives_up_after_retries(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        delete = MagicMock(side_effect=requests.exceptions.ConnectionError("down"))
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is False
        assert delete.call_count == 3

    def test_definitive_4xx_is_not_retried(self, s, monkeypatch):
        # A 4xx is a definitive answer (bad key / unknown album) — retrying the
        # same request can't change it.
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.status_code = 403
        err = requests.exceptions.HTTPError("403 Forbidden")
        err.response = resp
        resp.raise_for_status.side_effect = err
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is False
        assert delete.call_count == 1

    def test_sends_api_key_header_when_set(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.seekr_api_key = "secret"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        s.delete_from_wanted(5)
        assert delete.call_args.kwargs["headers"] == {"X-API-Key": "secret"}

    def test_omits_api_key_header_when_unset(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.seekr_api_key = None
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        s.delete_from_wanted(5)
        assert delete.call_args.kwargs["headers"] == {}

    def test_403_handled_like_any_request_exception(self, s, monkeypatch):
        # A Seekr that enforces the key 403s a keyless call; it must be swallowed
        # like any other RequestException (return False, never raise).
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("403 Forbidden")
        monkeypatch.setattr(s.requests, "delete", MagicMock(return_value=resp))
        assert s.delete_from_wanted(5) is False

    def test_http_error_returns_false(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("404")
        monkeypatch.setattr(s.requests, "delete", MagicMock(return_value=resp))
        assert s.delete_from_wanted(5) is False


class TestGetRecords:
    def _resp(self, payload):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = payload
        return resp

    def test_returns_records(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        records = [{"id": 1}, {"id": 2}]
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=self._resp(records)))
        assert s.get_records() == records

    def test_truncates_to_max(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 2
        records = [{"id": i} for i in range(5)]
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=self._resp(records)))
        result = s.get_records()
        assert len(result) == 2

    def test_request_error_returns_empty(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        monkeypatch.setattr(s.requests, "get",
                            MagicMock(side_effect=requests.exceptions.Timeout("slow")))
        assert s.get_records() == []

    def test_invalid_json_returns_empty(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = ValueError("bad json")
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=resp))
        assert s.get_records() == []

    def test_non_list_payload_returns_empty(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        monkeypatch.setattr(s.requests, "get",
                            MagicMock(return_value=self._resp({"not": "a list"})))
        assert s.get_records() == []

    def test_sends_api_key_header_when_set(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        s.seekr_api_key = "secret"
        get = MagicMock(return_value=self._resp([]))
        monkeypatch.setattr(s.requests, "get", get)
        assert s.get_records() == []
        assert get.call_args.kwargs["headers"] == {"X-API-Key": "secret"}

    def test_omits_api_key_header_when_unset(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        s.seekr_api_key = None
        get = MagicMock(return_value=self._resp([]))
        monkeypatch.setattr(s.requests, "get", get)
        assert s.get_records() == []
        assert get.call_args.kwargs["headers"] == {}

    def test_403_returns_empty_without_key(self, s, monkeypatch):
        # Seekr enforcing SEEKR_API_KEY 403s a keyless pull; get_records must log
        # and return [] like any other RequestException (no raise).
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("403 Forbidden")
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=resp))
        assert s.get_records() == []
