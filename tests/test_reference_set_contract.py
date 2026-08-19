"""The CLI's reference-set builder must satisfy the server's model.

The CLI ships standalone -- stdlib + requests, no repo imports -- so the wire
schema is written twice. matching.py is the precedent for what happens next:
two hand-kept copies drift and nothing notices. This test is the tripwire.
"""

from __future__ import annotations

import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

import referenceset
from main import ReferenceReleaseModel, ReferenceSetModel

_CLI = Path(__file__).resolve().parent.parent / "seekr"


def _load_cli():
    return SourceFileLoader("_seekr_cli_contract", str(_CLI)).load_module()


class ReferenceSetContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = _load_cli()

    def test_cli_declares_the_same_schema_version(self):
        self.assertEqual(
            self.cli.REFERENCE_SET_VERSION, referenceset.SCHEMA_VERSION,
            "CLI and server disagree on the reference-set schema version")

    def test_cli_payload_validates_against_the_server_model(self):
        album = self.cli.AlbumMeta(
            title="Discovery", year=2001, path="/x",
            artist_ids=["c8b03190-306c-4120-bb0b-6f2ebfc06ea9"],
            mb_release_group_ids=["rg-1"],
            tag_album_ids=["rel-1"],
        )
        album.barcode = "724384960629"
        album.catalognum = "7243 8496062 9"
        album.label = "Virgin"
        album.track_titles = ["One More Time", "Aerodynamic"]
        album.track_durations = [320, 212]

        payload = self.cli._build_reference_set({"Discovery": album})
        model = ReferenceSetModel(**payload)     # raises if the shapes differ

        self.assertEqual(model.version, referenceset.SCHEMA_VERSION)
        self.assertEqual(len(model.releases), 1)
        release = model.releases[0]
        self.assertEqual(release.barcode, "724384960629")
        self.assertEqual(release.label, "Virgin")
        self.assertEqual(release.track_durations, [320, 212])

    def test_every_server_field_is_one_the_cli_can_emit(self):
        """A field the server accepts but the CLI never fills is either dead
        weight or a forgotten wire-up. Fail loudly rather than guess which."""
        emitted = set(self.cli.REFERENCE_RELEASE_KEYS)
        accepted = set(ReferenceReleaseModel.model_fields)
        self.assertEqual(
            emitted, accepted,
            f"CLI-only fields: {emitted - accepted or 'none'}; "
            f"server-only fields: {accepted - emitted or 'none'}")

    def test_cli_and_server_agree_on_what_counts_as_evidence(self):
        """is_empty() on the server and the CLI's omit-if-no-evidence rule
        must use the same key set, or the CLI sends releases the server
        considers worthless -- or worse, withholds ones it wants."""
        self.assertEqual(
            set(self.cli._EVIDENCE_KEYS), set(referenceset._EVIDENCE_KEYS))

    def test_cli_and_server_agree_on_sentinel_labels(self):
        """Both sides scrub '[no label]'. If only one did, a release would
        pass the CLI's catno+label gate and be stripped server-side, which
        looks like data loss rather than a disagreement."""
        self.assertEqual(
            set(self.cli._SENTINEL_LABELS), set(referenceset._SENTINEL_LABELS))


if __name__ == "__main__":
    unittest.main()
