"""从主窗口验证整批导入，所有网络入口使用离线替身。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QMessageBox

from core.import_services import ImportOptions
from core.patent_fields import parse
from db.database import Database
from ui.main_window import MainWindow


TITLE = "Daily rainfall predictions across regions"
NAMES = ["Alice North", "Bob West", "Carmen Blue"]
TEXT = "发明名称：一种测试装置\n发明人：张东;李明;孙山\n专利号：ZL202410000001.X\n授权公告号：CN100000001B"


class ImportFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.src = Path(self.enterContext(TemporaryDirectory()))
        self.lib = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.lib / "test.db"))
        self.window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.info = self.enterContext(patch.object(QMessageBox, "information"))
        self.dialog = self.enterContext(patch("ui.import_review.ImportReviewDialog.exec", return_value=0))
        self.enterContext(patch("core.scanner.get_excluded_folders", return_value=[]))
        self.options = self.enterContext(patch.object(ImportOptions, "load", return_value=ImportOptions(
            ocr=("https://ocr.invalid", "test"), model={"use_llm": True, "api_key": "test",
                                                        "api_url": "https://model.invalid"})))
        self.ocr = self.enterContext(patch("core.ocr.ocr_pdf_page", return_value=TEXT))
        self.model = self.enterContext(patch("core.model_review.request_json", return_value={
            "title": TITLE, "authors": NAMES}))
        self.pdf = self.enterContext(patch("core.extractor.extract_metadata_from_pdf", return_value={
            "layout": "publisher", "title": TITLE, "authors": NAMES[0], "year": 2024, "venue": "Engineering",
            "doi": "10.1234/rainfall", "text": f"{TITLE}\n{NAMES[0]}\nAbstract\n" + "Measurements " * 30}))
        self.read = self.enterContext(patch("core.extractor.extract_certificate_info", return_value={
            "type": "patent", "data": {**parse(TEXT), "inventors": None}, "raw_text": TEXT}))
        network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)

    def finish(self):
        worker = self.window.scan_thread
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(self.window.scan_thread)
        self.assertFalse(worker.errors)
        self.warning.assert_not_called()
        self.info.assert_not_called()
        return worker.session

    def test_dragged_patent_stays_in_original_tab_and_repeated_drop_is_free(self):
        src = self.src / "scan.pdf"
        src.write_bytes(b"certificate")
        self.window.tab_widget.setCurrentIndex(1)
        self.window._process_dropped_files([str(src), str(src)])
        self.window.tab_widget.setCurrentIndex(0)
        session = self.finish()
        self.ocr.assert_called_once_with(str(self.lib / src.name), cloud_config=session.options.ocr)
        self.model.assert_not_called()
        self.read.assert_called_once()
        self.dialog.assert_not_called()
        row, = self.db.get_all_patents()
        self.assertEqual(row["inventors"], "张东;李明;孙山")
        self.assertEqual(session.corrected, 1)
        self.assertEqual(self.db.get_all_papers(), [])

    def test_external_scan_and_drop_share_the_same_automatic_correction(self):
        self.ocr.return_value = f"{TITLE}\nAlice North¹, Bob West² and Carmen Blue³\nAbstract"
        path = self.src / "article.pdf"
        path.write_bytes(b"paper")
        self.window._scan_directory(str(self.src))
        session = self.finish()
        self.assertEqual(session.corrected, 1)
        self.assertEqual(self.db.get_all_papers()[0]["authors"], "; ".join(NAMES))
        self.window._process_dropped_files([str(path)])
        self.finish()
        self.assertEqual(len(self.db.get_all_papers()), 1)
        self.ocr.assert_called_once()
        self.model.assert_called_once()
        self.dialog.assert_not_called()

    def test_misnamed_certificate_never_sends_the_address_to_paper_services(self):
        (self.src / "document.pdf").write_bytes(b"certificate")
        self.pdf.return_value = {"text": "发明专利证书\n" + TEXT + "\n地址：测试地址" * 20}
        with patch("core.resolver.resolve_doi") as query:
            self.window._scan_directory(str(self.src))
            self.finish()
            query.assert_not_called()
        self.assertEqual(self.db.get_all_patents()[0]["inventors"], "张东;李明;孙山")
        self.assertFalse(self.db.get_all_papers())
        self.model.assert_not_called()
        self.ocr.assert_called_once()

    def test_certificate_only_detected_by_cloud_does_not_forward_or_repeat_ocr(self):
        (self.src / "scan.pdf").write_bytes(b"certificate")
        self.pdf.return_value = {"text": ""}
        self.ocr.return_value = "发明专利证书\n" + TEXT + "\n地址：测试地址"
        self.window._process_dropped_files([str(self.src / "scan.pdf")])
        self.finish()
        self.assertFalse(self.db.get_all_papers())
        self.assertEqual(self.db.get_all_patents()[0]["inventors"], "张东;李明;孙山")
        self.model.assert_not_called()
        self.ocr.assert_called_once()

    def test_preferences_cannot_silently_change_mid_batch(self):
        with patch("ui.main_window.PreferencesDialog") as preferences:
            self.window._refresh_database()
            self.window._show_preferences()
            preferences.assert_not_called()
            self.finish()
            self.window._show_preferences()
            preferences.assert_called_once()

    def test_mixed_scan_only_prompts_once_for_unresolved_items_and_can_reopen(self):
        (self.lib / "专利.pdf").write_bytes(b"certificate")
        (self.lib / "article.pdf").write_bytes(b"paper")
        self.ocr.side_effect = TimeoutError("private error")
        self.model.return_value = {}
        self.window._refresh_database()
        session = self.finish()
        self.assertEqual(len(session.pending), 2)
        self.assertNotIn("private error", str(session.pending))
        self.dialog.assert_called_once()
        self.assertEqual(self.window.btn_import_review.text(), "导入待核对 (2)")
        self.window.btn_import_review.click()
        self.assertEqual(self.dialog.call_count, 2)
        self.assertEqual(self.ocr.call_count, 2)
        self.assertEqual(self.db.get_all_papers()[0]["authors"], NAMES[0])
        self.assertFalse(self.db.get_all_patents()[0]["inventors"])
        self.window._open_import_item(next(p for p in session.pending if p.kind == "patent"))
        self.assertEqual(self.window.patent_detail_panel.current_patent["title"], "一种测试装置")
        self.window._reload_library()
        self.assertFalse(self.window._import_pending)

    def test_no_consent_no_cloud_or_modal_and_manual_changes_expire_suggestions(self):
        self.options.return_value = ImportOptions()
        (self.lib / "专利.pdf").write_bytes(b"certificate")
        self.window._refresh_database()
        item, = self.finish().pending
        self.db.update_patent(item.record["id"], inventors="张东;李明")
        self.window.btn_import_review.click()
        self.assertFalse(self.window._import_pending)
        self.dialog.assert_not_called()
        self.ocr.assert_not_called()
        self.model.assert_not_called()
