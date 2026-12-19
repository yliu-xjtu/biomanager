"""本地快速预览不应写入数据库、启动识别或打开外部链接。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.quick_preview import _MAX_EDGE, _MAX_PIXELS, QuickPreviewDialog


class QuickPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "library.db"))
        self.pdf = self.root / "论文 #1.pdf"
        self.image = self.root / "证书.png"
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((48, 128), "First page")
            page.get_pixmap().save(str(self.image))
            doc.new_page(width=800, height=600)
            doc.save(self.pdf)
        self.open_file = self.enterContext(patch("ui.quick_preview.open_local_path"))
        for name in ("requests.sessions.Session.request", "core.ocr.ocr_pdf_page"):
            probe = self.enterContext(patch(name, side_effect=AssertionError))
            self.addCleanup(probe.assert_not_called)

    def dialog(self, tab, records, start=0):
        d = QuickPreviewDialog(None, self.db, tab, records, start)
        self.addCleanup(d.deleteLater)
        self.addCleanup(d.close)
        d.show()
        d.activateWindow()
        self.app.processEvents()
        return d

    def test_follows_visible_order_page_and_space_close(self):
        rows = [{"id": 27, "file_path": self.pdf.name, "title": "Second"},
                {"id": 2, "file_path": self.pdf.name, "title": "First"}]
        d = self.dialog(0, rows, 1)
        self.assertEqual(d.title, "First")
        self.assertFalse(d.canvas.pixmap().isNull())
        self.assertEqual(d.page.maximum(), 2)
        QTest.keyClick(d, Qt.Key_Right)
        self.assertEqual(d.page.value(), 2)
        self.assertFalse(d.next_page.isEnabled())
        self.assertGreater(d.canvas.width(), d.canvas.height())
        QTest.keyClick(d, Qt.Key_Up)
        self.assertEqual(d.title, "Second")
        self.assertEqual(d.page.value(), 1)
        QTest.keyClick(d, Qt.Key_Down)
        QTest.keyClick(d, Qt.Key_PageDown)
        QTest.keyClick(d, Qt.Key_Left)
        self.assertEqual(d.page.value(), 1)
        self.assertEqual(d.index, 1)
        QTest.keyClick(d, Qt.Key_Space)
        self.assertFalse(d.isVisible())
        self.open_file.assert_not_called()

    def test_multiple_files_missing_first_keeps_primary_and_originals(self):
        paper_id = self.db.upsert_paper(title="Attachment test")
        for i, filename in enumerate(("lost.pdf", self.pdf.name)):
            fid = self.db.upsert_pdf_file(filename, str(i), 1000, 1)
            self.db.link_paper_pdf(paper_id, fid)
        records = self.db.get_all_papers()
        original = self.pdf.read_bytes()
        d = self.dialog(0, records)
        self.assertEqual(d.files.currentData(), self.pdf.name)
        self.assertEqual(d.files.count(), 2)
        d.open_button.click()
        self.open_file.assert_called_once_with(d, self.pdf.resolve())
        d.files.setCurrentIndex(0)
        self.assertIn("找不到", d.canvas.text())
        self.assertTrue(d.canvas.pixmap().isNull())
        self.assertFalse(d.open_button.isEnabled())
        d.files.setCurrentIndex(1)
        self.assertEqual(d.page.maximum(), 2)
        self.assertEqual(self.db.get_all_papers(), records)
        self.assertEqual(self.pdf.read_bytes(), original)

    def test_images_and_legacy_paths_on_both_certificate_tabs(self):
        nested = self.root / "证书"
        nested.mkdir()
        self.image.rename(nested / self.image.name)
        for tab in (1, 2):
            d = self.dialog(tab, [{"file_path": r"证书\证书.png", "title": "证书"}])
            self.assertFalse(d.canvas.pixmap().isNull())
            self.assertFalse(d.page.isEnabled())
            d.zoom.setCurrentIndex(1)
            self.assertLessEqual(d.canvas.width(), d.scroll.maximumViewportSize().width())
            QTest.keyClick(d, Qt.Key_Escape)
            self.assertFalse(d.isVisible())

    def test_empty_foreign_unsafe_and_corrupt_paths_clear_the_previous_page(self):
        (self.root / "broken.pdf").write_bytes(b"")
        (self.root / "other.command").write_bytes(self.pdf.read_bytes())
        d = self.dialog(1, [{"file_path": path} for path in (
            self.pdf.name, "", "https://example.invalid/image.pdf", "//server/file.pdf", "broken.pdf",
            "other.command", "absent.pdf")])
        for _ in range(6):
            d.next_record.click()
            self.assertTrue(d.canvas.text())
            self.assertTrue(d.canvas.pixmap().isNull())
            self.assertFalse(d.page.isEnabled())
            d.open_button.click()
        self.open_file.assert_not_called()

    def test_zoom_and_raster_size_limit_even_for_large_pages(self):
        with fitz.open() as doc:
            doc.new_page(width=40000, height=35000)
            doc.save(self.root / "large.pdf")
        d = self.dialog(0, [{"file_path": self.pdf.name}, {"file_path": "large.pdf"}])
        d.zoom.setCurrentText("100%")
        before = d.canvas.width()
        QTest.keyClick(d, Qt.Key_Plus)
        self.assertGreater(d.canvas.width(), before)
        QTest.keyClick(d, Qt.Key_Minus)
        self.assertEqual(d.canvas.width(), before)
        d.next_record.click()
        d.zoom.setCurrentText("300%")
        pixmap = d.canvas.pixmap()
        self.assertFalse(pixmap.isNull())
        self.assertLessEqual(max(pixmap.width(), pixmap.height()), _MAX_EDGE)
        self.assertLessEqual(pixmap.width() * pixmap.height(), _MAX_PIXELS)

    def test_changed_file_not_opened_and_no_stale_page(self):
        d = self.dialog(0, [{"file_path": self.pdf.name}])
        self.pdf.unlink()
        d.open_button.click()
        self.assertIn("变更", d.canvas.text())
        self.assertTrue(d.canvas.pixmap().isNull())
        self.open_file.assert_not_called()
