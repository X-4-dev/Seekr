"""Tests for the collection agent: byte serving with Range, X-API-Key auth
(fail-closed), and the shared traversal defense — the remote-collection byte
source. Driven through Starlette's TestClient against a temp collection dir."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except Exception:  # pragma: no cover - exercised only without httpx
    _HAS_TESTCLIENT = False

import collection_agent
import collectioninv

_KEY = "shared-secret"
_ENV_VARS = (
    "SEEKR_COLLECTION_ROOT",
    "SEEKR_COLLECTION_KEY",
    "SEEKR_COLLECTION_ALLOW_OPEN",
)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class CollectionAgentTest(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in _ENV_VARS}
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        d = self.root / "Portishead" / "Dummy (1994)"
        d.mkdir(parents=True)
        (d / "01 one.mp3").write_bytes(b"0123456789")
        os.environ["SEEKR_COLLECTION_ROOT"] = str(self.root)
        os.environ["SEEKR_COLLECTION_KEY"] = _KEY
        os.environ.pop("SEEKR_COLLECTION_ALLOW_OPEN", None)
        self.client = TestClient(collection_agent.app)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _read(self, path, **kw):
        headers = {"X-API-Key": _KEY}
        headers.update(kw.pop("headers", {}))
        return self.client.get(f"/read?path={path}", headers=headers, **kw)

    _TRACK = "Portishead/Dummy (1994)/01 one.mp3"

    # --- health ------------------------------------------------------------

    def test_health_open_and_reports_root(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok", "root_present": True})

    # --- auth --------------------------------------------------------------

    def test_read_requires_key(self):
        r = self.client.get(f"/read?path={self._TRACK}")  # no key
        self.assertEqual(r.status_code, 403)

    def test_read_wrong_key_forbidden(self):
        r = self._read(self._TRACK, headers={"X-API-Key": "nope"})
        self.assertEqual(r.status_code, 403)

    def test_non_ascii_key_forbidden_not_500(self):
        # compare_digest on str raises TypeError for non-ASCII; the auth check
        # must compare bytes so a stray header value 403s instead of 500ing.
        r = self.client.get(
            f"/read?path={self._TRACK}",
            headers={b"X-API-Key": "caf\xe9".encode("latin-1")},
        )
        self.assertEqual(r.status_code, 403)

    def test_fails_closed_without_configured_key(self):
        os.environ["SEEKR_COLLECTION_KEY"] = ""
        r = self.client.get(f"/read?path={self._TRACK}",
                            headers={"X-API-Key": _KEY})
        self.assertEqual(r.status_code, 503)

    def test_allow_open_serves_without_key(self):
        os.environ["SEEKR_COLLECTION_KEY"] = ""
        os.environ["SEEKR_COLLECTION_ALLOW_OPEN"] = "1"
        r = self.client.get(f"/read?path={self._TRACK}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")

    # --- byte serving + range ---------------------------------------------

    def test_read_full_file(self):
        r = self._read(self._TRACK)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")
        self.assertEqual(r.headers["accept-ranges"], "bytes")
        self.assertEqual(r.headers["content-length"], "10")

    def test_read_range_partial(self):
        r = self._read(self._TRACK, headers={"Range": "bytes=2-5"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"2345")
        self.assertEqual(r.headers["content-range"], "bytes 2-5/10")
        self.assertEqual(r.headers["content-length"], "4")

    def test_read_suffix_and_open_ended_ranges(self):
        r = self._read(self._TRACK, headers={"Range": "bytes=-3"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"789")
        self.assertEqual(r.headers["content-range"], "bytes 7-9/10")
        r = self._read(self._TRACK, headers={"Range": "bytes=4-"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"456789")

    def test_read_range_clamped(self):
        r = self._read(self._TRACK, headers={"Range": "bytes=8-999"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"89")
        self.assertEqual(r.headers["content-range"], "bytes 8-9/10")

    def test_read_unsatisfiable_range_416(self):
        r = self._read(self._TRACK, headers={"Range": "bytes=99-"})
        self.assertEqual(r.status_code, 416)
        self.assertEqual(r.headers["content-range"], "bytes */10")

    def test_read_malformed_range_serves_full(self):
        for bad in ("bytes=zz", "chunks=0-1", "bytes=5-2", "bytes=-"):
            with self.subTest(range=bad):
                r = self._read(self._TRACK, headers={"Range": bad})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.content, b"0123456789")

    # --- traversal defense + missing --------------------------------------

    def test_read_missing_file_404(self):
        r = self._read("Portishead/Dummy (1994)/nope.mp3")
        self.assertEqual(r.status_code, 404)

    def test_read_directory_is_404(self):
        r = self._read("Portishead/Dummy (1994)")
        self.assertEqual(r.status_code, 404)

    def test_read_rejects_traversal(self):
        (self.root.parent / "secret.txt").write_bytes(b"x")
        for bad in ("../secret.txt", "/etc/passwd",
                    "..%2f..%2fsecret", "Portishead/../../secret.txt"):
            with self.subTest(path=bad):
                r = self._read(bad)
                self.assertEqual(r.status_code, 404)

    # --- stat --------------------------------------------------------------

    def test_stat_reports_size(self):
        r = self.client.get(f"/stat?path={self._TRACK}",
                            headers={"X-API-Key": _KEY})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["size"], 10)
        self.assertIn("mtime", r.json())

    def test_stat_requires_key(self):
        r = self.client.get(f"/stat?path={self._TRACK}")
        self.assertEqual(r.status_code, 403)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ListEndpointTest(CollectionAgentTest):
    """/list enumerates the collection's top level.

    The scan calls this once and then asks for one /inventory per entry, so a
    full remote scan costs roughly one request per artist directory.
    """

    def test_list_returns_artist_dirs(self):
        (self.root / "Aphex Twin").mkdir()
        r = self.client.get("/list", headers={"X-API-Key": _KEY})
        self.assertEqual(r.status_code, 200)
        # Portishead comes from the shared setUp fixture.
        self.assertEqual(r.json()["dirs"], ["Aphex Twin", "Portishead"])

    def test_list_reports_the_inventory_version(self):
        r = self.client.get("/list", headers={"X-API-Key": _KEY})
        self.assertEqual(r.json()["version"],
                         collectioninv.INVENTORY_VERSION)

    def test_loose_files_are_not_artists(self):
        (self.root / "loose.mp3").write_bytes(b"0123456789")
        r = self.client.get("/list", headers={"X-API-Key": _KEY})
        self.assertEqual(r.json()["dirs"], ["Portishead"])

    def test_dotfiles_are_skipped(self):
        (self.root / ".Trash-1000").mkdir()
        r = self.client.get("/list", headers={"X-API-Key": _KEY})
        self.assertEqual(r.json()["dirs"], ["Portishead"])

    def test_list_is_403_with_the_wrong_key(self):
        r = self.client.get("/list", headers={"X-API-Key": "wrong"})
        self.assertEqual(r.status_code, 403)

    def test_list_is_403_with_no_key_header_at_all(self):
        r = self.client.get("/list")
        self.assertEqual(r.status_code, 403)

    def test_list_is_503_when_the_agent_has_no_key_configured(self):
        """Fail closed, exactly as /stat and /read do: an agent with no key is
        misconfigured, not open."""
        os.environ.pop("SEEKR_COLLECTION_KEY", None)
        r = self.client.get("/list", headers={"X-API-Key": _KEY})
        self.assertEqual(r.status_code, 503)


if __name__ == "__main__":
    unittest.main()
