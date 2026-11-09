"""Shape checks for the shipped CrowdSec scenarios (crowdsec/scenarios/).

CrowdSec itself isn't available here, so these pin the filter lines whose
meaning a review settled on, so an edit can't quietly narrow them."""

from __future__ import annotations

import unittest
from pathlib import Path

_SCENARIOS = Path(__file__).resolve().parent.parent / "crowdsec" / "scenarios"


class ResetTokenScenarioTest(unittest.TestCase):
    def setUp(self):
        self.text = (_SCENARIOS / "seekr-reset-token-bf.yaml").read_text(
            encoding="utf-8")

    def test_counts_get_and_post(self):
        # GET /reset-password with a dead token answers 400 too (the invalid
        # page), so a scanner of links counts, not only form submits.
        self.assertIn("evt.Meta.http_verb in ['GET', 'POST']", self.text)
        self.assertNotIn("evt.Meta.http_verb == 'POST'", self.text)

    def test_status_400_and_capacity_unchanged(self):
        self.assertIn("evt.Meta.http_status == '400'", self.text)
        self.assertIn("capacity: 10", self.text)


if __name__ == "__main__":
    unittest.main()
