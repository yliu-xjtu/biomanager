"""Offline regression tests for automatic journal matching vs. manual search."""
import sys
import unittest
from types import ModuleType
from unittest.mock import Mock, patch

from core.journal_if_database import (
    JOURNAL_IF_DATABASE,
    get_impact_factor_from_db,
    search_journal_in_db,
)
from core.journal_impact import batch_query_impact_factors, query_impact_factor


class ImpactQualityTests(unittest.TestCase):
    def setUp(self):
        # Exercise the optional provider without relying on its installation or data.
        core = ModuleType("impact_factor.core")
        core.Factor = Mock()
        self.search = core.Factor.return_value.search
        self.search.return_value = []
        modules = patch.dict(sys.modules, {"impact_factor.core": core})
        modules.start()
        self.addCleanup(modules.stop)

    def test_each_local_title_resolves_to_its_own_entry(self):
        for title, factor in JOURNAL_IF_DATABASE.items():
            with self.subTest(title=title):
                self.assertEqual(get_impact_factor_from_db(title.upper()), factor)

    def test_partial_titles_are_searchable_but_never_used_for_assignment(self):
        matches = search_journal_in_db("Nature C")
        self.assertIn("nature communications", {row["journal_name"] for row in matches})
        self.assertEqual(search_journal_in_db("   "), [])
        for title in ["Nature C", "Biomedical Science", "IEEE Transactions", "Pattern Recognition Letters"]:
            with self.subTest(title=title):
                self.assertIsNone(query_impact_factor(title))

    def test_known_aliases_and_provider_unavailable(self):
        self.search.side_effect = RuntimeError("unavailable")
        with self.assertLogs("core.journal_impact", level="WARNING"):
            self.assertEqual(query_impact_factor(" IEEE   Trans. Smart Grid "),
                             JOURNAL_IF_DATABASE["ieee transactions on smart grid"])
        with patch.dict(sys.modules, {"impact_factor.core": None}):
            self.assertEqual(query_impact_factor("Nat. Commun."),
                             JOURNAL_IF_DATABASE["nature communications"])
            self.assertIsNone(query_impact_factor("Nat. Commun. Letters"))

    def test_provider_must_identify_the_complete_venue(self):
        self.search.return_value = [
            {"journal": "Nature", "factor": 90},
            {"journal": "Nature Communications Biology", "factor": 20},
            {"journal": "NATURE   COMMUNICATIONS", "factor": "12.3"},
        ]
        self.assertEqual(query_impact_factor("Nat. Commun."), 12.3)
        self.search.assert_called_once_with("Nature Communications")

    def test_unidentified_nonfinite_and_conflicting_values_are_rejected(self):
        title = "Example Journal"
        self.search.return_value = [
            None, {"factor": 77}, {"journal": "Example", "journal_abbr": title, "factor": 9},
            *({"journal": title, "factor": value}
              for value in (None, True, "N/A", 0, -1, float("nan"), "inf")),
        ]
        self.assertIsNone(query_impact_factor(title))
        self.search.return_value = [{"journal": "Nature Communications", "factor": 3},
                                    {"journal": "Nat. Commun.", "factor": 4}]
        with self.assertLogs("core.journal_impact", level="WARNING"):
            self.assertIsNone(query_impact_factor("Nature Communications"))

    @patch("core.journal_impact.time.sleep")
    def test_batch_skips_partial_and_unidentified_results(self, _sleep):
        self.search.return_value = [{"journal": "Energy Policy", "factor": 3}]
        self.assertEqual(batch_query_impact_factors(["Energy", "Energy P", "Energy", ""]),
                         {"Energy": JOURNAL_IF_DATABASE["energy"]})
