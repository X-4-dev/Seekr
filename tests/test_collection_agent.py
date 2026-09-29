"""Tests for the collection agent: byte serving with Range, X-API-Key auth
(fail-closed), and the shared traversal defense — the remote-collection byte
source. Driven through Starlette's TestClient against a temp collection dir."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch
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


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class InventoryEndpointTest(CollectionAgentTest):
    """/inventory parses one artist directory next to the files.

    The parse happens on this side, not the server's, because duration comes
    from the decoded audio header rather than a tag and ID3v1/APEv2 live at the
    file tail -- a server reading file heads over Range GETs would parse some
    albums wrong in silence.
    """

    def _get(self, path, key=_KEY):
        return self.client.get("/inventory", params={"path": path},
                               headers={"X-API-Key": key})

    def test_inventory_returns_the_artists_albums(self):
        r = self._get("Portishead")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["version"], collectioninv.INVENTORY_VERSION)
        self.assertEqual(body["name"], "Portishead")
        self.assertEqual(len(body["albums"]), 1)
        album = body["albums"][0]
        self.assertEqual(album["title"], "Dummy")
        self.assertEqual(album["year"], 1994)
        self.assertEqual(album["reldir"], "Portishead/Dummy (1994)")

    def test_the_file_manifest_rides_along(self):
        album = self._get("Portishead").json()["albums"][0]
        self.assertEqual([f[0] for f in album["files"]], ["01 one.mp3"])
        self.assertEqual(album["files"][0][1], 10)

    def test_the_signature_rides_along(self):
        album = self._get("Portishead").json()["albums"][0]
        self.assertEqual(album["signature"][0], 1)     # one audio file
        self.assertEqual(album["signature"][1], 10)    # ten bytes

    def test_the_track_signal_can_be_declined(self):
        """87% of the cost of this call (measured 2026-09-10 on the production
        collection), and the parse happens HERE -- so the only way the server
        can decline it is to say so on the wire."""
        album = self.client.get(
            "/inventory",
            params={"path": "Portishead", "track_signal": "0"},
            headers={"X-API-Key": _KEY}).json()["albums"][0]
        self.assertEqual(album["track_titles"], [])
        self.assertEqual(album["track_durations"], [])

    def test_declining_it_changes_nothing_else_in_the_payload(self):
        full = self._get("Portishead").json()["albums"][0]
        lean = self.client.get(
            "/inventory",
            params={"path": "Portishead", "track_signal": "0"},
            headers={"X-API-Key": _KEY}).json()["albums"][0]
        for key in ("title", "year", "reldir", "signature", "files",
                    "artist_ids", "genres"):
            self.assertEqual(full[key], lean[key], key)

    def test_omitting_the_parameter_keeps_the_old_payload(self):
        """An older server does not send it, and must not silently lose the
        evidence identity-proof stage 3 depends on. Defaulting to ON is what
        lets this parameter ship without an INVENTORY_VERSION bump."""
        album = self._get("Portishead").json()["albums"][0]
        self.assertIn("track_titles", album)
        self.assertIn("track_durations", album)

    def test_the_track_index_is_its_own_parameter(self):
        """Its own switch, because it is its own full parse of every audio
        file — the same cost track_signal carries. Folding the two together
        meant a caller wanting either paid for both.

        Asserted at the flag rather than at the content: this fixture's
        "audio" is ten bytes of ASCII, which mutagen correctly declines to
        decode, so every parse returns empty here whatever is asked for.
        What the ENDPOINT is responsible for is passing the two switches
        through independently, and that is what this pins.
        """
        seen = {}

        def _spy(root, path, *, with_track_signal=True, with_track_tags=False,
                 known_signatures=None):
            seen.update(signal=with_track_signal, tags=with_track_tags)
            return collectioninv.ArtistInventory(
                version=collectioninv.INVENTORY_VERSION,
                reldir=path, name=path, albums=[])

        with patch.object(collection_agent.collectioninv,
                          "inventory_for_artist_dir", _spy):
            self.client.get(
                "/inventory",
                params={"path": "Portishead", "track_signal": "0",
                        "track_tags": "1"},
                headers={"X-API-Key": _KEY})
        self.assertEqual(seen, {"signal": False, "tags": True})

    def _post(self, body, key=_KEY):
        return self.client.post("/inventory", json=body,
                                headers={"X-API-Key": key})

    def test_post_carries_the_known_signatures_through(self):
        """The incremental scan's cache has to reach the parse, and the parse
        is HERE. A body, not a query string: a mega-folder is thousands of
        albums, which no URL survives."""
        seen = {}

        def _spy(root, path, *, with_track_signal=True, with_track_tags=False,
                 known_signatures=None):
            seen.update(signal=with_track_signal, tags=with_track_tags,
                        known=known_signatures)
            return collectioninv.ArtistInventory(
                version=collectioninv.INVENTORY_VERSION,
                reldir=path, name=path, albums=[])

        with patch.object(collection_agent.collectioninv,
                          "inventory_for_artist_dir", _spy):
            r = self._post({"path": "Portishead", "track_signal": False,
                            "track_tags": True,
                            "known_signatures": {
                                "Portishead/Dummy (1994)": [1, 10, 5]}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, {"signal": False, "tags": True,
                                "known": {"Portishead/Dummy (1994)":
                                          [1, 10, 5]}})

    def test_post_answers_what_get_answers(self):
        got = self._get("Portishead").json()
        posted = self._post({"path": "Portishead"}).json()
        self.assertEqual(got, posted)

    def test_post_is_403_with_the_wrong_key(self):
        self.assertEqual(
            self._post({"path": "Portishead"}, key="wrong").status_code, 403)

    def test_post_is_404_for_a_missing_directory(self):
        self.assertEqual(
            self._post({"path": "Nobody"}).status_code, 404)

    def test_the_track_index_is_off_unless_asked_for(self):
        """Opposite default to track_signal, deliberately. An older SERVER
        never sends track_tags, and it must not be charged for an index it
        will not read; an older AGENT ignores it and returns none, so
        indexing is a no-op until both containers are new."""
        album = self._get("Portishead").json()["albums"][0]
        self.assertEqual(album.get("track_tags", []), [])

    def test_the_version_is_unchanged_by_the_parameter(self):
        """Both shapes are the SAME wire version on purpose: the field is
        always present, and only its contents differ. A version bump here
        would refuse a perfectly readable payload across a staggered
        deploy."""
        for value in ("0", "1"):
            body = self.client.get(
                "/inventory",
                params={"path": "Portishead", "track_signal": value},
                headers={"X-API-Key": _KEY}).json()
            self.assertEqual(body["version"], collectioninv.INVENTORY_VERSION)

    def test_the_payload_round_trips_through_the_parser(self):
        """The server rebuilds this with inventory_from_json, so the endpoint
        and the parser have to agree -- they are the two halves of one wire
        contract and they live in different containers."""
        inv = collectioninv.inventory_from_json(self._get("Portishead").json())
        self.assertEqual(inv.name, "Portishead")
        self.assertEqual(inv.albums[0].title, "Dummy")
        self.assertIsInstance(inv.albums[0].signature, tuple)
        self.assertIsInstance(inv.albums[0].files[0], tuple)

    def _plant_outside(self) -> str:
        """A REAL artist directory just outside the collection root.

        Without this the traversal tests are vacuous: "../etc" does not exist
        as a directory on Windows, so the endpoint 404s whether or not the
        containment check is there, and the test passes for the wrong reason.
        Measured — removing pathsafe.resolve_under left the whole class green.
        The escape target has to EXIST for the guard to be the only thing
        stopping it.
        """
        outside = Path(self._tmp.name).parent / "agent-traversal-target"
        (outside / "Album (2001)").mkdir(parents=True, exist_ok=True)
        (outside / "Album (2001)" / "01.mp3").write_bytes(b"0123456789")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        return outside.name

    def test_a_traversal_path_to_a_real_directory_is_refused(self):
        name = self._plant_outside()
        # Sanity: the target really is reachable on disk from the root.
        self.assertTrue((self.root / ".." / name).resolve().is_dir())
        self.assertEqual(self._get(f"../{name}").status_code, 404)

    def test_a_deeper_traversal_to_a_real_directory_is_refused(self):
        name = self._plant_outside()
        self.assertEqual(
            self._get(f"Portishead/../../{name}").status_code, 404)

    def test_a_backslash_path_is_refused(self):
        """pathsafe rejects backslashes outright: on Windows they are
        separators, so a syntactic gate that only knew about "/" would let a
        Windows-hosted agent be walked out of its root."""
        name = self._plant_outside()
        self.assertEqual(self._get(f"..\\{name}").status_code, 404)

    def test_an_absolute_path_to_a_real_directory_is_refused(self):
        name = self._plant_outside()
        absolute = str(Path(self._tmp.name).parent / name)
        self.assertEqual(self._get(absolute).status_code, 404)

    def test_a_file_is_not_an_artist_directory(self):
        (self.root / "loose.mp3").write_bytes(b"0123456789")
        self.assertEqual(self._get("loose.mp3").status_code, 404)

    def test_a_missing_directory_is_404_not_an_empty_inventory(self):
        """404 and "an artist with no albums" must not look the same: the
        second would let an unmounted collection read as an emptied one, and
        the scan would cache that as fact."""
        self.assertEqual(self._get("Nobody").status_code, 404)

    def test_inventory_is_403_with_the_wrong_key(self):
        self.assertEqual(self._get("Portishead", key="wrong").status_code, 403)

    def test_inventory_is_403_with_no_key_header_at_all(self):
        r = self.client.get("/inventory", params={"path": "Portishead"})
        self.assertEqual(r.status_code, 403)

    def test_inventory_is_503_when_the_agent_has_no_key_configured(self):
        os.environ.pop("SEEKR_COLLECTION_KEY", None)
        self.assertEqual(self._get("Portishead").status_code, 503)

    def test_auth_is_checked_before_the_path_is_resolved(self):
        """A 404 for a wrong key would leak which directories exist to anyone
        who can reach the port."""
        self.assertEqual(self._get("Nobody", key="wrong").status_code, 403)


if __name__ == "__main__":
    unittest.main()
