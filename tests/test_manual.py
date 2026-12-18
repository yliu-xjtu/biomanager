import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication

from core import resolver
from db.database import Database
from ui.add_paper_dialog import AddPaperDialog, DownloadThread, SearchThread


class ManualPaperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / 'library.db'))
        self.dialog = AddPaperDialog(db=self.db, root_dir=str(self.root))
        self.addCleanup(self.dialog.close)
        messages = patch('ui.add_paper_dialog.QMessageBox')
        self.addCleanup(messages.stop)
        self.messages = messages.start()

    @patch('core.resolver.make_request')
    def test_online_only_year_and_citation_fields_saved(self, request):
        item = {
            'title': ['Study'], 'DOI': '10.1234/ABC', 'author': None,
            'published-online': {'date-parts': [[2025, 3]]}, 'published-print': {'date-parts': [[]]},
            'volume': '7', 'issue': '2', 'page': '1-8',
        }
        request.return_value = {'message': item}
        result = resolver.query_crossref_by_doi('https://doi.org/10.1234/ABC')
        self.assertTrue(request.call_args.args[0].endswith('/works/10.1234/ABC'))
        self.assertEqual(result['year'], 2025)
        request.return_value = {'message': {'items': [item]}}
        paper, = resolver.query_crossref(title='Study')
        self.dialog._on_search_finished([paper])
        self.dialog.download_check.setChecked(False)
        self.dialog._on_add_paper()
        saved, = self.db.get_all_papers()
        self.assertEqual((saved['year'], saved['volume'], saved['issue'], saved['pages']),
                         (2025, '7', '2', '1-8'))

    @patch('core.resolver.make_request')
    def test_openalex_nested_metadata_and_missing_fields(self, request):
        authors = ['A Smith', 'B Chen', '王明', 'D Lee']
        request.return_value = {'results': [
            {'title': 'Study', 'doi': 'https://doi.org/10.1234/ABC',
             'authorships': [{'author': {'display_name': a}} for a in authors],
             'primary_location': {'source': {'display_name': 'Journal'}}},
            {'title': None, 'authorships': None, 'primary_location': {'source': None}},
        ]}
        results = resolver.query_openalex('Study', year=2025)
        self.assertEqual(results[0]['authors'], 'Smith, A; Chen, B; 王明; Lee, D')
        self.assertEqual(results[0]['venue'], 'Journal')
        self.assertEqual(results[0]['doi'], '10.1234/ABC')
        self.dialog._on_search_finished(results)
        self.assertEqual(self.dialog.year_edit.text(), '')

    @patch('core.resolver.query_openalex', return_value=[{'doi': 'https://doi.org/10.1234/abc'}])
    @patch('core.resolver.query_crossref', return_value=[{'doi': '10.1234/ABC'}])
    @patch('core.resolver.query_crossref_by_doi', return_value=None)
    def test_doi_url_lookup_and_search_deduplication(self, lookup, crossref, openalex):
        worker = SearchThread('https://doi.org/10.1234/ABC')
        result = Mock()
        worker.finished.connect(result)
        worker.run()
        lookup.assert_called_once_with('10.1234/ABC')
        result.assert_called_once_with([{'doi': '10.1234/ABC'}])

    def test_existing_doi_does_not_start_download_or_overwrite_edits(self):
        pid = self.db.upsert_paper(title='Edited', doi='10.1234/abc')
        self.dialog.title_edit.setText('Incoming')
        self.dialog.doi_edit.setText('doi: 10.1234/ABC')
        with patch.object(self.dialog, '_start_download') as download:
            self.dialog._on_add_paper()
            download.assert_not_called()
        self.dialog._save_paper({'title': 'Incoming', 'doi': '10.1234/abc'})
        self.assertEqual(self.db.get_paper_by_id(pid)['title'], 'Edited')

    def test_download_keeps_existing_file(self):
        target = self.root / 'paper.pdf'
        target.write_bytes(b'original')
        worker = DownloadThread('10.1234/abc', '', str(self.root), 'paper.pdf')
        saved = Mock()
        worker.finished.connect(saved)
        with patch.object(worker, '_try_download', return_value=b'%PDF-new'):
            worker.run()
        self.assertEqual(target.read_bytes(), b'original')
        self.assertEqual(Path(saved.call_args.args[0]).read_bytes(), b'%PDF-new')

    @patch('ui.add_paper_dialog.requests.get')
    def test_mislabeled_html_is_not_saved_as_pdf(self, get):
        response = get.return_value.__enter__.return_value
        response.headers = {'Content-Type': 'application/pdf'}
        response.iter_content.return_value = [b'<html>error</html>']
        worker = DownloadThread('10.1234/abc', '', str(self.root))
        self.assertIsNone(worker._try_download('https://example.org', {}, 'test'))

    def test_cancel_during_download_does_not_save_or_add(self):
        ready, release = Event(), Event()

        def delayed_download(*args):
            ready.set()
            release.wait(3)
            return b'%PDF-new'

        with patch.object(DownloadThread, '_try_download', delayed_download):
            self.dialog._start_download({'doi': '10.1234/abc', 'title': 'Sample'})
            try:
                self.assertTrue(ready.wait(2))
                self.assertFalse(self.dialog.results_table.isEnabled())
                self.dialog.reject()
            finally:
                release.set()
                self.assertTrue(self.dialog.download_thread.wait(2000))
            self.app.processEvents()
        self.assertEqual(self.db.get_all_papers(), [])
        self.assertFalse(list(self.root.glob('*.pdf')))

    def test_completed_download_binds_new_path_and_preserves_old_pdf(self):
        original = self.root / '10.1234_abc.pdf'
        original.write_bytes(b'original')
        self.dialog._on_search_finished([{'title': 'Study', 'doi': 'https://doi.org/10.1234/abc'}])
        with patch.object(DownloadThread, '_try_download', return_value=b'%PDF-new'):
            self.dialog._on_add_paper()
            self.assertTrue(self.dialog.download_thread.wait(2000))
            self.app.processEvents()
        self.messages.critical.assert_not_called()
        paper, = self.db.get_all_papers()
        self.assertEqual(paper['doi'], '10.1234/abc')
        self.assertEqual(original.read_bytes(), b'original')
        self.assertEqual((self.root / paper['file_path']).read_bytes(), b'%PDF-new')
