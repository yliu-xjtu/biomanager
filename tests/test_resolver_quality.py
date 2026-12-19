"""只用模拟的 Crossref / OpenAlex 响应验证自动补全边界。"""

import unittest
from unittest.mock import patch

from core import resolver


class ResolverQualityTests(unittest.TestCase):
    def setUp(self):
        request = patch.object(resolver, "make_request", return_value=None)
        self.request = request.start()
        self.addCleanup(request.stop)
        self.local = dict(title="Accurate state estimation for power systems", year=2025,
                          authors="Yang Liu; Ming Zhang", venue="IEEE Transactions on Power Systems")
        self.match = dict(self.local, doi="10.1234/ABC", authors="Liu, Yang; Zhang, Ming")

    def resolve(self, local, crossref, openalex=()):
        with patch.object(resolver, "query_crossref", return_value=crossref), \
                patch.object(resolver, "query_openalex", return_value=openalex):
            return resolver.resolve_doi(local)

    def test_explicit_doi_is_never_replaced_by_title_search(self):
        for doi, message in [("10.1234/x", None), ("bad doi", None),
                             ("10.1234/x", {"DOI": "10.1234/y"}),
                             ("10.1234/x", {"title": ["Missing DOI"]})]:
            with self.subTest(doi=doi, message=message):
                self.request.return_value = {"message": message}
                self.assertIsNone(resolver.query_crossref_by_doi(doi))
                with patch.object(resolver, "query_crossref") as search, \
                        patch.object(resolver, "query_openalex") as second:
                    self.assertIsNone(resolver.resolve_doi(dict(self.local, doi=doi))[0])
                    search.assert_not_called()
                    second.assert_not_called()

    def test_doi_lookup_preserves_identity_and_flags_title_conflicts(self):
        self.request.return_value = {"message": {"DOI": "10.1234/abc", "title": [self.local["title"]]}}
        local = dict(self.local, doi="https://doi.org/10.1234/ABC")
        self.assertEqual(resolver.resolve_doi(local)[:3], ("10.1234/ABC", 100, "doi_lookup"))
        self.request.return_value["message"]["title"] = ["Improving speech recognition in noisy rooms"]
        doi, score, source, result = resolver.resolve_doi(local)
        self.assertIsNone(doi)
        self.assertLess(score, 80)
        self.assertEqual((source, result["doi"]), ("review", "10.1234/abc"))

    def test_incomplete_titles_are_not_explicit_conflicts(self):
        for title in [None, "scan_2025_03.pdf", "Untitled", "Edited", "Accurate state estimation…"]:
            self.assertFalse(resolver.titles_conflict(title, self.local["title"]), title)
        self.assertFalse(resolver.titles_conflict("配电网多源状态估计", "配电网多源状态估计：模型和分析"))
        self.assertTrue(resolver.titles_conflict("配电网多源状态估计", "水电工程安全风险分析"))

    def test_title_author_year_can_match_without_a_venue(self):
        local = dict(self.local, year="2025", venue="")
        doi, score, source, _ = self.resolve(local, [self.match])
        self.assertEqual((doi, score, source), (self.match["doi"], 80, "auto"))
        chinese = dict(title="配 电 网：基于量测的状态估计", authors="刘 洋", year=2025)
        remote = dict(chinese, title="配电网基于量测的状态估计", authors="刘洋", doi="10.1234/zh")
        self.assertEqual(self.resolve(chinese, [remote])[:3], ("10.1234/zh", 80, "auto"))

    def test_year_and_venue_evidence_use_both_publication_dates_and_exact_aliases(self):
        local = dict(self.local, year="2023", venue="IEEE Trans. Power Syst.")
        candidate = dict(self.match, year_online=2023)
        self.assertEqual(resolver.calculate_confidence(local, candidate), 100)
        self.assertLess(resolver.calculate_confidence(local, self.match), 80)
        generic = dict(local, venue="IEEE", authors=None)
        self.assertEqual(resolver.calculate_confidence(generic, generic), 60)

    def test_conflicting_versions_cannot_be_rescued_by_other_fields(self):
        for first, second in [("version 1.2", "version 1.3"), ("Part I", "Part II"), ("118 buses", "14 buses"),
                              ("第七版", "第八版"), ("GPT-3", "GPT-4")]:
            with self.subTest(first=first):
                a = self.local["title"] + " " + first
                b = self.local["title"] + " " + second
                self.assertTrue(resolver.titles_conflict(a, b))
                self.assertIsNone(self.resolve(dict(self.local, title=a), [dict(self.match, title=b)])[0])

    def test_weak_evidence_and_conflicts_require_review(self):
        for candidate in [
            dict(self.match, title="An alternative estimation approach for power systems"),
            dict(self.match, authors="Liu, Wei"), dict(self.match, year=2010),
            dict(self.match, venue="IEEE Transactions on Signal Processing"),
            dict(self.match, doi="invalid"), dict(self.match, doi=None),
        ]:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.resolve(self.local, [candidate])[0])
        for title in ["Editorial", "Untitled", "paper.pdf", "A", "2025-02", "Introduction", "前言"]:
            self.assertIsNone(self.resolve(dict(self.local, title=title), [dict(self.match, title=title)])[0])

    def test_near_ties_are_reviewed_after_grouping_equivalent_dois(self):
        same = dict(self.match, doi="https://doi.org/10.1234/abc")
        self.assertEqual(self.resolve(self.local, [self.match], [same])[:3], ("10.1234/ABC", 100, "auto"))
        other = dict(self.match, doi="10.1234/XYZ", title=self.local["title"] + "s")
        for candidate in [other, dict(other, title=self.local["title"])]:
            doi, score, source, _ = self.resolve(self.local, [self.match, same], [candidate])
            self.assertIsNone(doi)
            self.assertLess(score, 80)
            self.assertEqual(source, "review")

    def test_malformed_nested_metadata_does_not_hide_valid_records(self):
        self.request.return_value = {"message": {"items": [
            "bad", None, {"title": "Full title", "author": [None, "bad", {"name": "Study Group"}],
                          "DOI": {}, "published-print": {"date-parts": ["2020"]},
                          "issued": {"date-parts": [[2024]]}, "container-title": [None], "URL": {}}
        ]}}
        record, = resolver.query_crossref("Title")
        self.assertEqual((record["title"], record["year"], record["authors"]), ("Full title", 2024, "Study Group"))
        self.assertIsNone(record["doi"])
        self.assertEqual((record["venue"], record["url"]), ("", ""))
        self.request.return_value = {"results": [
            [], {"title": {}, "publication_year": "bad", "authorships": ["bad", {"author": []}],
                 "primary_location": {"source": "bad"}, "doi": False}
        ]}
        work, = resolver.query_openalex("Title")
        self.assertEqual((work["title"], work["authors"], work["venue"], work["year"]), ("", "", "", None))
        for result in [[], "error", {"message": [], "results": "invalid"}]:
            self.request.return_value = result
            self.assertEqual(resolver.query_crossref("x"), [])
            self.assertEqual(resolver.query_openalex("x"), [])
            self.assertIsNone(resolver.query_crossref_by_doi("10.1234/abc"))

    def test_author_names_are_not_reversed_twice(self):
        for raw, expected in [("Liu, Yang", "Liu, Yang"), ("Yang Liu", "Liu, Yang"),
                              ("World Health Organization", "World Health Organization"),
                              ("Juan de la Cruz", "de la Cruz, Juan"), ("王明", "王明")]:
            self.assertEqual(resolver.format_author_from_display_name(raw), expected)
        self.assertEqual(resolver.format_author_from_parts(" 李 ", " 明 "), "李明")
        self.assertEqual(resolver.format_author_from_parts(None, " Alice "), "Alice")

    def test_publication_type_uses_words_and_specific_venue_names(self):
        for venue in ["IEEE Transactions on Aerospace and Electronic Systems", "Proceedings of the IEEE",
                      "The VLDB Journal", "IEEE Access", "计算机学报", "Nature Communications", "Knowl.-Based Syst."]:
            self.assertEqual(resolver.detect_publication_type(venue), "journal", venue)
        for venue in ["NeurIPS", "IEEE Symposium on Security and Privacy", "全国自动化学术会议"]:
            self.assertEqual(resolver.detect_publication_type(venue), "conference", venue)
        for venue in ["Springer", "special issue", "ACM", None]:
            self.assertEqual(resolver.detect_publication_type(venue), "other", venue)
