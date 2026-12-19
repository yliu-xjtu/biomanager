"""入库前核对只用合成首页和桩，不访问远端服务。"""
import unittest
from unittest.mock import Mock

from core.import_paper import improve_paper
from core.model_review import LIMIT

TITLE = "Daily rainfall predictions across regions"
FIRST = "Alice North"
AUTHORS = FIRST + "; Bob West; Carmen Blue"
VENUE = "Journal of Meteorology"
DOI = "10.1234/example"
FULL = {"title": TITLE, "authors": AUTHORS, "venue": VENUE, "year": 2024, "doi": DOI}
TEXT = f"{VENUE} 12 (2024) 20-52\n{TITLE}\n{AUTHORS}\nAbstract"
SINGLE = {**FULL, "authors": FIRST}


class ImportPaperTests(unittest.TestCase):
    def setUp(self):
        self.services = Mock(can_ocr=True, can_model=True, solo_verified=False)
        self.services.index.return_value = {}
        self.services.ocr.return_value = ""
        self.services.model.return_value = {}

    def review(self, fields, text="", **extra):
        meta = {"text": text, **fields, **extra}
        before = meta.copy(), fields.copy()
        changes = improve_paper(meta, fields, self.services)
        self.assertEqual(before, (meta, fields))
        self.assertLessEqual(changes.keys(), {"title", "authors", "venue", "year"})
        return changes

    def test_complete_and_local_repairs_do_not_call_any_service(self):
        self.assertFalse(self.review(FULL, TEXT))
        self.assertEqual(self.review(SINGLE, TEXT), {"authors": AUTHORS})
        self.assertEqual(self.review({**SINGLE, "authors": "North, Alice"}, TEXT), {"authors": AUTHORS})
        self.assertFalse(self.services.mock_calls)

    def test_recovers_author_column_used_for_title_continuation(self):
        head, tail = "Daily rainfall predictions", "Hidden in Concurrent Forecasts"
        text = f"{VENUE} 12 (2024) 20-52\n{head}\n{tail}\nAuthors: {AUTHORS}\nAbstract"
        expected = {"title": head + " " + tail, "authors": AUTHORS, "year": 2024, "venue": VENUE}
        self.assertEqual(self.review({"title": head, "authors": tail}, text), expected)
        existing = {**FULL, "title": expected["title"], "authors": tail}
        self.assertEqual(self.review(existing, text), {"authors": AUTHORS})
        self.assertFalse(self.services.mock_calls)

    def test_imprint_is_not_added_to_missing_title(self):
        text = f"Engineering 12 (2024) 20-52\n{TITLE}\n{AUTHORS}\nAbstract"
        self.assertEqual(self.review({}, text), {"title": TITLE, "year": 2024, "venue": "Engineering",
                                                "authors": AUTHORS})
        self.assertFalse(self.services.mock_calls)

    def test_header_checked_model_can_parse_unusual_name_separator(self):
        self.services.can_ocr = False
        self.services.model.return_value = {"authors": AUTHORS}
        text = f"{TITLE}\nAlice North • Bob West • Carmen Blue\nAbstract"
        self.assertEqual(self.review(SINGLE, text), {"authors": AUTHORS})
        self.services.model.assert_called_once_with(text)
        self.services.offer.assert_not_called()

    def test_longer_embedded_author_list_needs_evidence_before_abstract(self):
        text = f"{TITLE}\nAlice North • Bob West • Carmen Blue\nAbstract"
        self.assertEqual(self.review(SINGLE, text, authors=AUTHORS), {"authors": AUTHORS})
        self.assertFalse(self.services.mock_calls)
        self.assertFalse(self.review(SINGLE, f"{TITLE}\n{FIRST}\nAbstract\n{AUTHORS}", authors=AUTHORS))
        self.services.offer.assert_called_once_with("authors", AUTHORS)

    def test_local_ocr_is_not_treated_as_native_pdf_text(self):
        self.services.can_ocr = False
        self.services.model.return_value = FULL.copy()
        self.assertFalse(self.review(SINGLE, TEXT, local_ocr=True))
        self.services.offer.assert_called_once_with("authors", AUTHORS)

    def test_matching_index_extends_existing_byline_without_changing_doi(self):
        self.services.index.return_value = {**FULL, "url": "https://example.invalid"}
        self.assertEqual(self.review(SINGLE), {"authors": AUTHORS})
        self.services.index.assert_called_once()
        self.services.ocr.assert_not_called()
        self.services.model.assert_not_called()

    def test_matching_index_can_confirm_a_single_author(self):
        self.services.index.return_value = SINGLE.copy()
        self.assertFalse(self.review(SINGLE))
        self.assertTrue(self.services.solo_verified)
        self.services.ocr.assert_not_called()
        self.services.model.assert_not_called()

    def test_ocr_and_text_checked_model_can_extend_confirmed_lead_author(self):
        self.services.ocr.return_value = "# " + TITLE + "\nAlice North<sup>1</sup>, Bob West², and Carmen Blue³\nAbstract"
        self.services.model.return_value = FULL.copy()
        self.assertEqual(self.review(SINGLE), {"authors": AUTHORS})
        self.services.ocr.assert_called_once()
        self.services.model.assert_called_once()
        self.services.offer.assert_not_called()

    def test_only_ocr_without_corroboration_is_offered(self):
        self.services.ocr.return_value = TEXT
        self.services.can_model = False
        self.assertFalse(self.review(SINGLE))
        self.services.offer.assert_called_once_with("authors", AUTHORS)
        self.services.model.assert_not_called()

    def test_ocr_and_model_without_confirming_title_still_need_review(self):
        self.services.ocr.return_value = f"Authors: {AUTHORS}\nAbstract"
        self.services.model.return_value = {"authors": AUTHORS}
        self.assertFalse(self.review(SINGLE))
        self.services.offer.assert_called_once_with("authors", AUTHORS)

    def test_no_model_only_author_injection_from_body_or_reference(self):
        self.services.can_ocr = False
        self.services.model.return_value = FULL
        text = f"{TITLE}\n{FIRST}\nAbstract\nBob West\nReferences\nCarmen Blue\n" + "text " * 800
        self.assertFalse(self.review(SINGLE, text))
        self.assertEqual(self.services.model.call_args.args[0], text[:LIMIT])

    def test_incompatible_author_or_author_order_is_a_review_candidate(self):
        self.services.index.return_value = {**FULL, "authors": "Bob West; Alice North"}
        self.assertFalse(self.review(SINGLE))
        self.services.offer.assert_called_once_with("authors", "Bob West; Alice North")
        self.assertFalse(self.services.solo_verified)
        self.services.problem.assert_called_once()

    def test_no_composition_of_disagreeing_ocr_and_model(self):
        self.services.ocr.return_value = TEXT
        self.services.model.return_value = {**FULL, "authors": "Alice North; Carmen Blue; Bob West"}
        self.assertFalse(self.review(SINGLE))
        self.services.offer.assert_called_once_with("authors", AUTHORS)
        self.services.problem.assert_called_once()

    def test_ocr_from_wrong_document_never_goes_to_model_or_candidates(self):
        self.services.ocr.return_value = f"DOI: 10.1234/different\n{TEXT}"
        self.assertFalse(self.review(SINGLE))
        self.services.model.assert_not_called()
        self.services.offer.assert_not_called()
        self.services.problem.assert_called_once()

    def test_skip_external_lookup_for_ambiguous_doi_or_different_titles(self):
        self.assertFalse(self.review(SINGLE, TEXT, doi_uncertain=True))
        self.assertFalse(self.review(SINGLE, TEXT, title="Tuning acoustic instruments by hand"))
        self.assertFalse(self.review(SINGLE, f"DOI: 10.1234/different\n{TEXT}"))
        for service in (self.services.index, self.services.model, self.services.ocr):
            service.assert_not_called()

    def test_untrusted_model_cannot_change_identifier_year_or_valid_venue(self):
        self.services.model.return_value = {**FULL, "year": 2999, "venue": "Random Journal",
                                            "url": "https://example.invalid", "doi": "10.1234/other"}
        self.assertFalse(self.review({**FULL, "year": None}, f"{TITLE}\n{AUTHORS}\nAbstract"))
        self.services.offer.assert_not_called()
