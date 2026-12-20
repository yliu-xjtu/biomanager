"""使用虚构题录核对中文 DOI、双语出版信息和智能选择边界。"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from core import resolver
from core.doi import valid_doi
from core.metadata import prepare_batch, suggest
from core.online_review import suggest_online
from core.publication_update import suggest_publication
from core.smart_review import SmartOptions, suggest_smart
from db.database import Database
from ui.add_paper_dialog import AddPaperDialog
from ui.metadata_dialog import MetadataDialog

TITLE = "配电网多源量测的联合状态估计"
OTHER = "多源数据在海洋测绘中的应用"
DOI = "10.1234/abc.2024.010"
PAPER = {"id": 1, "doi": DOI, "title": TITLE, "authors": "李明", "year": 2024, "venue": "示例学报"}


class ChineseDOITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.request = resolver.make_request
        self.fetch = self.enterContext(patch("core.resolver.make_request"))
        self.cross = {
            "title": ["Joint estimation in a distribution grid"], "original-title": [TITLE],
            "DOI": DOI.upper(), "type": "journal-article",
            "container-title": ["Example Journal", "示例学报"],
            "author": [{"family": "李", "given": "明"}, {"family": "王", "given": "芳"}],
            "published-online": {"date-parts": [[2024]]},
            "published-print": {"date-parts": [[2025]]}, "volume": "9", "issue": "1",
            "page": "22-25", "URL": "file:///untrusted",
        }
        self.alex = {
            "title": TITLE, "doi": "https://doi.org/" + DOI,
            "primary_location": {"source": {"display_name": "示例学报"}},
            "publication_year": 2025,
            "authorships": [{"raw_author_name": "李明"}, {"raw_author_name": "王芳"}],
            "biblio": {"volume": 9, "issue": 1, "first_page": 22, "last_page": 25},
        }

    def database(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "library.db"
        return Database(str(path))

    def test_fullwidth_header_does_not_rewrite_valid_unicode_or_join_fragments(self):
        self.assertEqual(valid_doi("ＤＯＩ：１０．１２３４／ａｂｃ．２０２４．０１０"), DOI)
        self.assertEqual(valid_doi("DOI：10.1234/中文Ａ文"), "10.1234/中文Ａ文")
        self.assertIsNone(valid_doi("ＤＯＩ：１０．１２３４／Ａ Ｂ"))

    def test_original_title_and_same_language_journal_used_for_all_modes(self):
        self.fetch.return_value = {"message": self.cross}
        for mode in ("find", "doi"):
            result = suggest(PAPER, mode)
            self.assertEqual(result.values["authors"], "李明; 王芳")
            self.assertEqual(result.values["url"], f"https://doi.org/{DOI}")
            self.assertTrue({"year", "authors", "volume", "issue", "pages"} <= result.defaults)
            self.assertFalse({"title", "venue"} & result.values.keys())
        self.assertIn("volume", suggest_publication(PAPER).defaults)
        self.assertEqual(resolver.resolve_doi(PAPER)[3]["title"], TITLE)
        self.assertNotIn(TITLE, str(self.fetch.call_args_list))
        self.assertNotIn("李明", str(self.fetch.call_args_list))

    def test_openalex_singleton_fallback_only_accepts_same_doi(self):
        for review in (lambda: suggest(PAPER, "doi"), lambda: suggest_publication(PAPER)):
            self.fetch.side_effect = [None, self.alex]
            result = review()
            self.assertIn("OpenAlex", result.note)
            self.assertEqual(result.values["pages"], "22-25")
            self.assertIn("api.openalex.org/works/https://doi.org/" + DOI, self.fetch.call_args.args[0])
            self.fetch.side_effect = [None, dict(self.alex, doi="10.1234/other")]
            self.assertFalse(review().values)
        self.fetch.side_effect = [self.alex]
        self.assertEqual(resolver.query_openalex(DOI)[0]["title"], TITLE)
        self.assertNotIn(TITLE, str(self.fetch.call_args_list))

    def test_title_search_uses_only_title_and_keeps_local_evidence_for_matching(self):
        self.fetch.side_effect = [{"message": {"items": [self.cross]}}, {"results": []}]
        doi, _, source, match = resolver.resolve_doi(dict(PAPER, doi=None))
        self.assertEqual((doi.lower(), source, match["title"]), (DOI, "auto", TITLE))
        self.assertEqual(self.fetch.call_args_list[0].args[1]["query.bibliographic"], TITLE)
        self.assertNotIn("李明", str(self.fetch.call_args_list))
        self.assertNotIn("publication_year", str(self.fetch.call_args_list))

    def test_only_foreign_title_is_manual_and_requires_additional_evidence(self):
        del self.cross["original-title"]
        self.fetch.side_effect = [{"message": self.cross}, None] * 3
        result = suggest(PAPER, "doi")
        self.assertIn("外文题名", result.note)
        self.assertEqual(set(result.values), {"volume", "issue", "pages", "year"})
        self.assertFalse(result.defaults)
        self.assertFalse(suggest(dict(PAPER, year=None), "doi").values)
        self.assertFalse(suggest_online(None, PAPER, include_matches=True).values)

    def test_translation_does_not_hide_a_record_matching_the_original_title(self):
        del self.cross["original-title"]
        self.fetch.side_effect = [{"message": self.cross}, self.alex] * 2
        self.assertIn("OpenAlex", suggest(PAPER, "doi").note)
        merged = suggest_online(None, PAPER)
        self.assertEqual(merged.values["authors"], "李明; 王芳")
        self.assertIn("authors", merged.defaults)
        self.assertNotIn("title", merged.values)

    def test_doi_alone_cannot_override_conflicting_or_reordered_authors(self):
        self.fetch.return_value = {"message": self.cross}
        self.assertFalse(suggest(dict(PAPER, title=OTHER), "doi").values)
        for authors in ("王芳; 李明", "李明; 王芳; 张三"):
            proposal = suggest(dict(PAPER, authors=authors), "doi")
            self.assertNotIn("authors", proposal.defaults)
            self.assertNotIn("year", proposal.defaults)
        self.assertNotIn("year", suggest(dict(PAPER, year=2019), "doi").defaults)

    def test_romanized_fields_and_equivalent_names_do_not_replace_local_words(self):
        self.cross.update({"container-title": ["Example Journal"], "author": [{"family": "Li", "given": "Ming"}]})
        self.fetch.return_value = {"message": self.cross}
        self.assertFalse({"authors", "venue"} & resolver.resolve_doi(PAPER)[3].keys())
        for authors in ("李明", "Ming Li", "Li, Ming"):
            paper = dict(PAPER, authors=authors)
            for result in (suggest(paper, "doi"), suggest_online(None, paper)):
                self.assertFalse({"venue", "authors", "title"} & result.values.keys())

    def test_smart_accepts_single_exact_doi_with_title_and_preserves_live_row(self):
        db = self.database()
        pid = db.upsert_paper(title=TITLE, authors="李明", doi=DOI)
        batch = prepare_batch(db, [pid])
        self.fetch.side_effect = [{"message": self.cross}, None]
        result = suggest_smart(db, batch, batch.papers[0], SmartOptions(online=True))
        self.assertTrue({"authors", "year", "venue"} <= result.defaults)
        self.assertEqual(db.get_paper_by_id(pid)["authors"], "李明")

    def test_preview_offers_clear_replacements_and_publisher_link_without_writing(self):
        self.fetch.return_value = {"message": self.cross}
        dialog = MetadataDialog("doi", form=PAPER)
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(dialog.worker.wait(3000))
        self.app.processEvents()
        self.assertIn("authors", dialog.updates[1])
        dialog.reset.click()
        self.assertNotIn("authors", dialog.updates[1])
        self.assertIn("pages", dialog.updates[1])
        with patch("ui.publication_update.open_publisher") as open_page:
            dialog.publisher.click()
            open_page.assert_called_once_with(dialog, PAPER)
        dialog.reject()

    def test_manual_add_uses_verified_publication_type_unless_venue_changed(self):
        db = self.database()
        dialog = AddPaperDialog(db=db)
        self.addCleanup(dialog.deleteLater)
        dialog._save_paper = Mock()
        paper = dict(PAPER, venue="Unclassified Series", type="proceedings-article")
        dialog._on_search_finished([paper])
        dialog.download_check.setChecked(False)
        dialog._on_add_paper()
        self.assertEqual(dialog._save_paper.call_args.args[0]["publication_type"], "conference")
        dialog.venue_edit.setText("示例学报")
        dialog._on_add_paper()
        self.assertEqual(dialog._save_paper.call_args.args[0]["publication_type"], "journal")

    def test_metadata_requests_do_not_follow_redirects(self):
        with patch("requests.get", return_value=Mock(status_code=302)) as request:
            self.assertIsNone(self.request("https://example.invalid/metadata"))
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
