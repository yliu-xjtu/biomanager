"""模拟用户按 DOI 主动核对资助号，不访问网络。"""
import unittest
from unittest.mock import patch

from core.funding_extract import GrantHit
from core.funding_online import lookup_grants


class CrossrefFundingTests(unittest.TestCase):
    def setUp(self):
        self.fetch = self.enterContext(patch("core.resolver.make_request"))
        self.title = "配电网多源量测的联合状态估计"
        self.doi = "10.1234/paper.001"
        self.work = {"DOI": self.doi.upper(), "title": ["Joint estimation in a distribution grid"],
                     "original-title": [self.title]}
        self.fetch.return_value = {"message": self.work}

    def test_doi_only_and_bilingual_titles(self):
        self.work["funder"] = [
            {"name": "Foundation 1", "award": ["2021YFA1234", "０００１２０"]},
            {"name": "Foundation 2", "award": ["2021yfa1234", "CBET–0756451", "QR/AB1/002"]},
        ]
        self.assertEqual(lookup_grants("https://doi.org/" + self.doi, self.title), [
            GrantHit("2021YFA1234", 0, "Foundation 1"), GrantHit("000120", 0, "Foundation 1"),
            GrantHit("CBET-0756451", 0, "Foundation 2"), GrantHit("QR/AB1/002", 0, "Foundation 2"),
        ])
        self.fetch.assert_called_once_with("https://api.crossref.org/works/" + self.doi, timeout=10, retries=1)

    def test_missing_funding_is_distinct_from_failure(self):
        self.assertEqual(lookup_grants(self.doi, self.title), [])
        self.work["funder"] = [{"name": "No award number"}, {"award": []}]
        self.assertEqual(lookup_grants(self.doi, self.title), [])
        for response in (None, [], {"message": None}, {"message": {}},
                         {"status": "failed", "message": self.work}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.fetch.return_value = response
                lookup_grants(self.doi, self.title)

    def test_reject_mismatched_records_and_never_fall_back_to_title_search(self):
        with self.assertRaises(ValueError):
            lookup_grants("no doi", self.title)
        self.fetch.assert_not_called()
        with self.assertRaises(ValueError):
            lookup_grants("10.1234/other", self.title)
        with self.assertRaises(ValueError):
            lookup_grants(self.doi, "A study of acoustic recognition in whales")
        self.assertEqual(self.fetch.call_count, 2)

    def test_bad_award_data_never_becomes_numbers(self):
        unsafe = [None, {}, 1234, "2023, 2024", "A35；444", "1\n7", "=1+5", "A" * 96 + "1",
                  "https://example.org/1234", "doi.org/10.1234/5678", "10.1234/5678", "无编号",
                  "1234\x00", "A\u202e4"]
        for field in ("invalid", [None], [{"award": "12345"}], [{"award": unsafe}]):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.work["funder"] = field
                lookup_grants(self.doi, self.title)
        self.work["funder"] = [{"name": "<img src=x>", "award": unsafe + ["ABC-2026"]}]
        self.assertEqual(lookup_grants(self.doi, self.title), [GrantHit("ABC-2026", 0, "")])
