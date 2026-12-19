"""Offline checks for DOI identity and metadata copied from a search result."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.add_paper_dialog import AddPaperDialog, SearchThread


class ManualMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        request = patch('core.resolver.make_request', return_value=None)
        request.start()
        self.addCleanup(request.stop)
        worker = patch('ui.add_paper_dialog.DownloadThread.start')
        self.addCleanup(worker.stop)
        self.addCleanup(worker.start().assert_not_called)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(str(Path(directory.name) / 'library.db'))
        self.dialog = AddPaperDialog(db=self.db, root_dir=directory.name)
        self.addCleanup(self.dialog.close)
        messages = patch('ui.add_paper_dialog.QMessageBox')
        self.addCleanup(messages.stop)
        self.messages = messages.start()
        self.paper = dict(title='A Study', doi='10.1234/ABC', url='https://example.org/old',
                          volume='7', issue='2', pages='33-39')

    def test_year_typo_does_not_silently_create_an_undated_paper(self):
        self.dialog.title_edit.setText("Manual title")
        self.dialog.year_edit.setText("20O5")
        self.dialog.add_btn.click()
        self.assertEqual(self.db.get_all_papers(), [])
        self.assertIn("年份", self.messages.warning.call_args.args[2])

    def _search(self, query):
        worker = SearchThread(query)
        results = Mock()
        worker.finished.connect(results)
        worker.run()
        results.assert_called_once()
        return results.call_args.args[0]

    @patch('core.resolver.query_openalex', return_value=[{'title': 'No DOI'}])
    @patch('core.resolver.query_crossref', return_value=[{'title': 'Other', 'doi': '10.1234/other'}])
    @patch('core.resolver.query_crossref_by_doi', return_value=None)
    def test_doi_search_rejects_unrelated_fallbacks_but_title_search_keeps_them(self, lookup, crossref, openalex):
        self.assertEqual(self._search('https://doi.org/10.1234/ABC'), [])
        crossref.assert_called_once_with(title='10.1234/ABC')
        openalex.assert_called_once_with(title='10.1234/ABC')
        hits = self._search('A study of DOI links')
        self.assertEqual([hit['title'] for hit in hits], ['Other', 'No DOI'])
        lookup.assert_called_once_with('10.1234/ABC')

    @patch('core.resolver.query_openalex')
    @patch('core.resolver.query_crossref', return_value=[])
    @patch('core.resolver.query_crossref_by_doi', return_value={'doi': '10.1234/other'})
    def test_wrong_direct_hit_cannot_hide_exact_fallback_match(self, lookup, crossref, openalex):
        openalex.return_value = [dict(self.paper, doi='https://doi.org/10.1234/ABC')]
        self.assertEqual(self._search('doi: 10.1234/abc'), [self.paper])

    def test_invalid_doi_never_starts_a_search_download_or_insert(self):
        d = self.dialog
        d.title_edit.setText('Study')
        with patch('ui.add_paper_dialog.SearchThread') as search, \
                patch.object(d, '_start_download') as download, patch.object(d, '_save_paper') as save:
            for invalid in ('doi: bad', 'https://doi.org/bad', '10.1234/', '10.1234/a b', '10.12/xyz'):
                with self.subTest(doi=invalid):
                    d.search_input.setText(invalid)
                    d._on_search()
                    d.doi_edit.setText(invalid)
                    d._on_add_paper()
                    self.assertEqual(self.messages.warning.call_count, 2)
                    self.messages.warning.reset_mock()
            search.assert_not_called()
            download.assert_not_called()
            save.assert_not_called()
        self.assertFalse(self.db.get_all_papers())

    def test_changed_doi_drops_old_pdf_url_before_download(self):
        d = self.dialog
        d._on_search_finished([self.paper])
        d.doi_edit.setText('https://doi.org/10.1234/NEW')
        self.assertFalse(d.download_check.isChecked())
        d.download_check.click()
        with patch.object(d, '_start_download') as download:
            d._on_add_paper()
        data = download.call_args.args[0]
        self.assertEqual(data['doi'], '10.1234/NEW')
        self.assertFalse(data['url'])
        self.assertFalse(any(data.get(k) for k in ('volume', 'issue', 'pages')))

    def test_changed_title_drops_hidden_fields_and_source_link_even_without_doi(self):
        d = self.dialog
        d._on_search_finished([dict(self.paper, doi=None)])
        d.title_edit.setText('A different study')
        d._on_add_paper()
        paper, = self.db.get_all_papers()
        self.assertFalse(any(paper[k] for k in ('volume', 'issue', 'pages', 'url')))

    def test_title_change_with_same_doi_respects_manually_supplied_link(self):
        d = self.dialog
        d._on_search_finished([self.paper])
        d.title_edit.setText('Another title')
        d.url_edit.setText('https://example.org/new')
        with patch.object(d, '_start_download') as download:
            d._on_add_paper()
            download.assert_not_called()
        paper, = self.db.get_all_papers()
        self.assertEqual(paper['url'], 'https://example.org/new')
        self.assertFalse(any(paper[k] for k in ('volume', 'issue', 'pages')))

    def test_equivalent_identifier_preserves_citation_and_user_edits(self):
        d = self.dialog
        d._on_search_finished([dict(self.paper, authors='Liu,Yang； 李明', venue='IEEE Trans. Power Syst.')])
        d.download_check.setChecked(False)
        self.assertEqual(d.authors_edit.text(), 'Liu, Yang; 李明')
        self.assertEqual(d.venue_edit.text(), 'IEEE Transactions on Power Systems')
        d.doi_edit.setText('doi: 10.1234/abc')
        d.title_edit.setText(' A  STUDY ')
        d.authors_edit.setText('Yang Liu；张三')
        d.venue_edit.setText('IEEE TPWRS')
        d._on_add_paper()
        paper, = self.db.get_all_papers()
        self.assertEqual(paper['authors'], 'Yang Liu；张三')
        self.assertEqual(paper['venue'], 'IEEE TPWRS')
        for key in ('url', 'volume', 'issue', 'pages'):
            self.assertEqual(paper[key], self.paper[key])

    def test_manual_entry_without_search_does_not_download_by_default(self):
        d = self.dialog
        d.title_edit.setText('  ')
        self.assertFalse(d.add_btn.isEnabled())
        d.title_edit.setText('Offline paper')
        d.doi_edit.setText('10.1234/OffLine')
        self.assertTrue(d.add_btn.isEnabled())
        with patch.object(d, '_start_download') as download:
            d.add_btn.click()
            download.assert_not_called()
        paper, = self.db.get_all_papers()
        self.assertEqual(paper['doi'], '10.1234/OffLine')

    def test_explicit_manual_mode_clears_the_entire_result(self):
        d = self.dialog
        d._on_search_finished([dict(self.paper, authors='Author', year=2025, venue='Journal')])
        d.manual_btn.click()
        self.assertFalse(d.add_btn.isEnabled())
        self.assertFalse(d.download_check.isChecked())
        self.assertIsNone(d.selected_paper)
        self.assertEqual(d.results_table.rowCount(), 0)
        for edit in (d.title_edit, d.authors_edit, d.year_edit, d.venue_edit, d.doi_edit, d.url_edit):
            self.assertEqual(edit.text(), '')

    def test_empty_search_drops_previous_hit_and_allows_offline_entry(self):
        d = self.dialog
        d._on_search_finished([self.paper])
        d.search_input.setText('10.1234/other')
        d._on_search()
        self.assertFalse(d.add_btn.isEnabled())
        self.assertFalse(d.manual_btn.isEnabled())
        self.assertTrue(d.search_thread.wait(2000))
        self.app.processEvents()
        self.assertFalse(d.add_btn.isEnabled())
        self.assertTrue(d.manual_btn.isEnabled())
        d.title_edit.setText('Offline study')
        d.add_btn.click()
        paper, = self.db.get_all_papers()
        self.assertEqual(paper['title'], 'Offline study')
        self.assertFalse(any(paper[k] for k in ('doi', 'volume', 'issue', 'pages', 'url')))

    def test_enter_searches_only_once_and_only_in_search_box(self):
        d = self.dialog
        d.show()
        self.app.processEvents()
        d.search_input.setText('10.1234/')
        QTest.keyClick(d.search_input, Qt.Key_Return)
        self.messages.warning.assert_called_once()
        d.title_edit.setText('Draft')
        QTest.keyClick(d.title_edit, Qt.Key_Return)
        self.messages.warning.assert_called_once()
        self.assertFalse(self.db.get_all_papers())
