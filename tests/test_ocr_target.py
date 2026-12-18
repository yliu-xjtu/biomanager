import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.detail_panel import DetailPanel
from ui.main_window import MainWindow
from ui.patent_detail_panel import PatentDetailPanel
from ui.software_detail_panel import SoftwareDetailPanel


class OCRTargetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        configured = patch('core.ocr.is_ocr_configured', return_value=True)
        configured.start()
        self.addCleanup(configured.stop)
        request = patch('core.ocr.ocr_pdf_page', return_value='A 论文的 OCR 内容 DOI: 10.1000/abc')
        self.request = request.start()
        self.addCleanup(request.stop)
        self.first = {'id': 1, 'title': 'A', 'file_path': 'a.pdf'}
        self.second = {'id': 2, 'title': 'B', 'file_path': 'b.pdf'}

    def test_pending_callback_cannot_overwrite_another_record_or_start_twice(self):
        for panel_class, load_method in ((DetailPanel, 'load_paper'),
                                         (PatentDetailPanel, 'load_patent'),
                                         (SoftwareDetailPanel, 'load_software')):
            with self.subTest(panel=panel_class.__name__):
                self.request.reset_mock()
                panel = panel_class()
                load = getattr(panel, load_method)
                load(self.first)
                with patch.object(panel, '_extract_from_ocr') as parse:
                    panel._trigger_ocr()
                    worker = panel.ocr_thread
                    self.assertTrue(worker.wait(3000))
                    # 识别已完成，但 Qt 尚未调度结果处理函数。
                    load(self.second)
                    panel._trigger_ocr()
                    self.assertIs(panel.ocr_thread, worker)
                    self.assertTrue(panel.ocr_in_progress)
                    self.app.processEvents()
                    self.request.assert_called_once_with('a.pdf', page_num=0)
                    parse.assert_not_called()
                    self.assertEqual(panel.ocr_result.toPlainText(), '')
                    self.assertTrue(panel.ocr_btn.isEnabled())
                    self.assertFalse(panel.ocr_in_progress)

    def test_reloaded_record_with_same_id_and_path_ignores_old_error(self):
        panel = DetailPanel()
        panel.load_paper(self.first)
        self.request.side_effect = RuntimeError('old error')
        panel._trigger_ocr()
        self.assertTrue(panel.ocr_thread.wait(3000))
        panel.load_paper(None)
        panel.load_paper(dict(self.first))
        self.app.processEvents()
        self.assertEqual(panel.ocr_result.toPlainText(), '')
        self.assertFalse(panel.ocr_in_progress)

    def test_switch_blocked_until_the_gui_receives_the_worker_result(self):
        with TemporaryDirectory() as tmp, patch("startup_dialog.save_last_db_path"):
            db = Database(str(Path(tmp) / 'first.db'))
            other = Database(str(Path(tmp) / 'second.db'))
            db.upsert_paper(title='A')
            other.upsert_paper(title='B')
            window = MainWindow(db, db.db_path)
            self.addCleanup(window.close)
            panel = window.detail_panel
            panel.load_paper(self.first)
            self.request.return_value = '[OCR Error] timeout'
            panel._trigger_ocr()
            self.assertTrue(panel.ocr_thread.wait(3000))
            window._switch_database(other.db_path)
            self.assertIs(window.db, db)
            self.app.processEvents()
            self.assertIn("timeout", panel.ocr_result.toPlainText())
            window._switch_database(other.db_path)
            self.assertEqual(window.db_path, other.db_path)
            self.assertEqual(panel.ocr_result.toPlainText(), '')

    def test_result_is_applied_to_the_original_record(self):
        panel = DetailPanel()
        panel.load_paper(self.first)
        with patch.object(panel, '_extract_from_ocr', return_value={'doi': '10.1000/abc'}):
            panel._trigger_ocr()
            self.assertTrue(panel.ocr_thread.wait(3000))
            self.app.processEvents()
        self.assertEqual(panel.doi_edit.text(), '10.1000/abc')
        self.assertFalse(panel.ocr_in_progress)
