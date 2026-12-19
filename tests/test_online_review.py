"""在线比对使用虚构的 Crossref 与 OpenAlex 响应，不需要服务凭据。"""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

import requests

from core import resolver
from core.local_review import exclude_duplicate_dois
from core.online_review import suggest_online


class OnlineReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.db.get_paper_by_doi.return_value = None
        self.title = "Tracking Bird Migration Across Temperate Wetlands"
        self.paper = dict(id=6, title=self.title, authors="Eva Stone", venue="Ecology Quarterly",
                          notes="private note", file_path="/private/library.pdf")
        self.cross = {
            "title": [self.title], "DOI": "10.1234/EXAMPLE", "container-title": ["Ecology Quarterly"],
            "published-print": {"date-parts": [[2025]]}, "published-online": {"date-parts": [[2024]]},
            "author": [{"given": "Eva", "family": "Stone"}], "volume": 17,
            "URL": "https://example.invalid/unrelated",
        }
        self.alex = {
            "title": self.title, "doi": "https://doi.org/10.1234/example", "publication_year": 2024,
            "primary_location": {"source": {"display_name": "Ecology Quarterly"}},
            "authorships": [{"author": {"display_name": "Eva Stone"}},
                            {"author": {"display_name": "Mia Hill"}}],
            "biblio": {"first_page": 25, "last_page": 31, "issue": 3},
        }
        mocker = patch("core.resolver.make_request")
        self.fetch = mocker.start()
        self.addCleanup(mocker.stop)

    def title_search(self, paper=None, *, cross=None, alex=None):
        self.fetch.side_effect = [{"message": {"items": [self.cross] if cross is None else cross}},
                                  {"results": [self.alex] if alex is None else alex}]
        return suggest_online(self.db, paper or self.paper)

    def test_title_only_search_enriches_ordered_authors_and_formal_year(self):
        result = self.title_search()
        self.assertEqual(result.values, dict(doi="10.1234/EXAMPLE", authors="Stone, Eva; Hill, Mia",
                                             year=2025, volume="17", issue="3", pages="25-31"))
        self.assertEqual(result.defaults, set(result.values) - {"authors"})
        self.assertIn("2024", result.note)
        self.assertIn("Crossref", result.note)
        self.assertIn("OpenAlex", result.note)
        calls = self.fetch.call_args_list
        self.assertEqual(calls[0].args[1], {"query.bibliographic": self.title, "rows": 5})
        self.assertEqual(calls[1].args[1]["search.title"], self.title)
        self.assertNotIn("private", str(calls))
        self.assertNotIn("Stone", str(calls))

    def test_known_doi_fallback_and_validation(self):
        local = dict(self.paper, doi="10.1234/Example")
        self.fetch.side_effect = [None, self.alex]
        result = suggest_online(self.db, local)
        self.assertNotIn("doi", result.values)
        self.assertEqual(result.values["pages"], "25-31")
        self.assertEqual(result.values["url"], "https://doi.org/10.1234/Example")
        self.assertNotIn(self.title, str(self.fetch.call_args_list))
        self.assertIn("OpenAlex", result.note)
        for other in ({"doi": "10.1234/other"}, {"title": "Inland Fisheries and Reservoir Management"}):
            self.fetch.side_effect = [None, {**self.alex, **other}]
            self.assertFalse(suggest_online(self.db, local).values)
        self.fetch.side_effect = [{"message": self.cross}, None]
        linked = dict(local, url="https://example.invalid/fulltext")
        self.assertNotIn("url", suggest_online(self.db, linked).values)

    def test_missing_doi_and_unverified_candidates(self):
        for value in ("person.pdf", "《某期刊》网络首发论文", "Ecology Quarterly 3 (2022) 122–145",
                      "Journal homepage: example.invalid", "/private/folder/name", "Untitled"):
            self.assertFalse(suggest_online(self.db, dict(self.paper, title=value)).values)
        self.assertFalse(suggest_online(self.db, dict(self.paper, doi="invalid")).values)
        self.fetch.assert_not_called()
        for title in ("Completely Unrelated Article", self.title + " Part II"):
            result = self.title_search(cross=[dict(self.cross, title=[title])], alex=[])
            self.assertFalse(result.values)
        self.assertFalse(self.title_search(cross=[dict(self.cross, DOI="bad")], alex=[]).values)

    def test_split_title_repair_is_manual_and_not_part_of_network_query(self):
        paper = dict(self.paper, title="Tracking Bird Migration", authors="Across Temperate Wetlands")
        result = self.title_search(paper)
        self.assertEqual(result.values["title"], self.title)
        self.assertIn("Hill", result.values["authors"])
        self.assertIn("续行", result.note)
        self.assertFalse(result.defaults)
        self.assertNotIn("Wetlands", str(self.fetch.call_args_list))
        self.assertFalse(self.title_search(dict(paper, authors="Eva Stone")).values)

    def test_exact_title_insufficient_evidence_does_not_auto_select(self):
        paper = dict(self.paper, authors="Eva Stone, Member, Society", venue=None)
        result = self.title_search(paper)
        self.assertEqual(result.values["year"], 2025)
        self.assertFalse(result.defaults)
        self.assertFalse(replace(result, note="refresh").defaults)

    def test_two_different_dois_or_mismatched_same_doi_titles(self):
        result = self.title_search(alex=[dict(self.alex, doi="10.1234/another")])
        self.assertFalse(result.values)
        self.assertIn("多个 DOI", result.note)
        self.assertFalse(self.title_search(alex=[dict(self.alex, title="Fishing at Sea in Winter")]).values)

    def test_overlapping_doi_is_not_offered(self):
        self.db.get_paper_by_doi.return_value = dict(id=112)
        result = self.title_search()
        self.assertFalse(result.values)
        self.assertFalse(result.defaults)
        self.assertIn("#112", result.note)
        self.assertIn("版本", result.note)
        self.db.get_paper_by_doi.return_value = None
        results = [self.title_search(dict(self.paper, id=i)) for i in (5, 6)]
        exclude_duplicate_dois(results)
        for item in results:
            self.assertNotIn("doi", item.values)
            self.assertNotIn("url", item.values)

    def test_conflicting_authors_dates_or_pages_cannot_be_preselected(self):
        for overrides in ({"publication_year": 2019}, {"authorships": self.alex["authorships"][1:]},
                          {"biblio": {"volume": 1}}):
            result = self.title_search(alex=[{**self.alex, **overrides}])
            self.assertFalse(result.defaults)
            self.assertIn("不一致", result.note)

    def test_early_access_page_placeholders_are_not_offered(self):
        for page in ("1-1", "1 – 1"):
            result = self.title_search(cross=[dict(self.cross, page=page)],
                                       alex=[dict(self.alex, biblio={"first_page": 1, "last_page": 1})])
            self.assertNotIn("pages", result.values)
        result = self.title_search(cross=[dict(self.cross, page="1-1")])
        self.assertEqual(result.values["pages"], "25-31")

    def test_article_numbers_subtitles_and_nested_crossref_issue(self):
        self.cross.pop("published-print")
        self.cross.update({"title": ["Tracking Birds"], "subtitle": ["Findings in Spring"],
                           "journal-issue": {"issue": 5, "published-print": {"date-parts": [[2025]]}},
                           "article-number": "e0023"})
        self.fetch.return_value = {"message": self.cross}
        fields = resolver.query_crossref_by_doi("10.1234/example")
        self.assertEqual(fields["title"], "Tracking Birds: Findings in Spring")
        self.assertEqual((fields["pages"], fields["issue"]), ("e0023", "5"))
        self.assertEqual(fields["year"], 2025)


class NetworkPrivacyTests(unittest.TestCase):

    def test_request_errors_do_not_log_queries_and_permanent_failures_are_not_retried(self):
        response = requests.Response()
        response.status_code = 404
        error = requests.HTTPError("private-title proxy-secret", response=response)
        with patch("requests.get", side_effect=error) as get, self.assertLogs("core.resolver") as logs:
            self.assertIsNone(resolver.make_request("https://example.invalid/private-title"))
        get.assert_called_once()
        self.assertIn("404", str(logs.output))
        self.assertNotIn("private", str(logs.output))
        self.assertNotIn("secret", str(logs.output))
