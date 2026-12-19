"""核对专利原件时，字段选择与确认保存分开处理。"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog

from db.database import Database
from ui.patent_detail_panel import PatentDetailPanel
from ui.patent_review import PatentReviewDialog


class PatentReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "example.pdf"
        self.path.write_bytes(b"synthetic example")
        self.db = Database(str(self.root / "library.db"))
        self.pid = self.db.upsert_patent(title="原文件名.pdf", file_path=self.path.name,
                                         grant_number="cn 123456789 b", inventors="旧署名")
        self.db.set_patent_tags(self.pid, ["保留"])
        self.original = self.db.get_patent_by_id(self.pid)
        self.panel = PatentDetailPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_database(self.db, lambda path: str(self.root / path))
        self.panel.load_patent(self.original.copy())
        self.fields = {"title": "示例发明名称", "inventors": "甲某; 乙某", "patentee": "示例大学",
                       "application_date": "2024-06-10", "grant_number": "CN123456789B"}
        self.result = {"type": "patent", "data": self.fields, "extraction_method": "pdf_text"}
        self.shown = False

    def run_review(self, action=None, during=None):
        def show(dialog):
            self.shown = True
            self.offered = dialog.changes
            self.preview = dialog.preview.toPlainText()
            self.before = dialog.selected()
            if action:
                return action(dialog)
            return QDialog.Rejected

        with patch("core.extractor.extract_certificate_info", return_value=self.result) as lookup, \
                patch("requests.post") as post, patch.object(PatentReviewDialog, "exec", show):
            self.panel.review_btn.click()
            worker = self.panel.ocr_thread
            self.assertTrue(worker.wait(5000))
            self.assertFalse(self.panel.ocr_btn.isEnabled())
            if during:
                during()
            self.app.processEvents()
            self.assertFalse(self.panel.ocr_in_progress)
            self.assertTrue(self.panel.ocr_btn.isEnabled())
            post.assert_not_called()
            if self.path.is_file():
                lookup.assert_called_once_with(str(self.path))

    def test_preview_clear_and_save_preserve_manual_values_and_tags(self):
        def select(dialog):
            row = list(dialog.changes).index("title")
            dialog.table.item(row, 0).setCheckState(Qt.Checked)
            return QDialog.Accepted

        self.panel.inventors_edit.clear()
        self.run_review(select)
        self.assertIn("原文件名.pdf", self.preview)
        self.assertIn("示例发明名称", self.preview)
        self.assertEqual(set(self.before), {"patentee", "application_date"})
        self.assertEqual(self.panel.title_edit.text(), "示例发明名称")
        self.assertEqual(self.panel.grant_number_edit.text(), self.original["grant_number"])
        self.assertFalse(self.panel.inventors_edit.text())
        self.assertEqual(self.db.get_patent_by_id(self.pid), self.original)
        self.panel.save_btn.click()
        saved = self.db.get_patent_by_id(self.pid)
        self.assertEqual(saved["title"], "示例发明名称")
        self.assertEqual(saved["patentee"], "示例大学")
        self.assertEqual(self.db.get_patent_tags(self.pid)[0]["name"], "保留")

    def test_ocr_only_proposes_and_cancel_keeps_form(self):
        self.result["extraction_method"] = "pdf+ocr"
        self.run_review()
        self.assertFalse(self.before)
        self.assertEqual(self.panel._form(), self.panel._baseline)
        self.assertEqual(self.db.get_patent_by_id(self.pid), self.original)

    def test_inconsistent_ocr_readings_cannot_be_applied(self):
        self.result["review_fields"] = ("inventors",)
        self.run_review(lambda dialog: QDialog.Accepted)
        self.assertNotIn("inventors", self.offered)
        self.assertIn("发明人识别结果不一致", self.panel.status_label.text())
        self.assertEqual(self.panel.inventors_edit.text(), "旧署名")

    def test_mismatch_and_duplicate_number_do_not_fill_other_fields(self):
        self.fields["grant_number"] = "CN123456788B"
        self.run_review()
        self.assertFalse(self.shown)
        self.assertIn("不符", self.panel.status_label.text())
        self.fields["grant_number"] = "CN123456789B"
        self.fields["patent_number"] = "ZL202410000001.1"
        self.db.upsert_patent(title="另一记录", patent_number="zl 2024100000011")
        self.run_review()
        self.assertFalse(self.shown)
        self.assertIn("其他专利", self.panel.status_label.text())
        self.assertEqual(self.panel._form(), self.panel._baseline)

    def test_reloaded_target_and_dirty_form_discard_stale_results(self):
        self.run_review(during=lambda: self.panel.load_patent(self.original.copy()))
        self.assertFalse(self.shown)
        self.run_review(during=lambda: self.panel.title_edit.setText("手改"))
        self.assertFalse(self.shown)
        self.assertEqual(self.panel.title_edit.text(), "手改")

    def test_after_preview_file_and_rebinding_checked_before_application(self):
        def replace(dialog):
            self.path.write_bytes(b"replacement")
            return QDialog.Accepted

        self.run_review(replace)
        self.assertTrue(self.shown)
        self.assertEqual(self.panel._form(), self.panel._baseline)
        self.assertIn("变更", self.panel.status_label.text())
        self.shown = False
        self.run_review(during=lambda: self.db.update_patent(self.pid, file_path="different.pdf"))
        self.assertFalse(self.shown)
        self.assertIn("变更", self.panel.status_label.text())

    def test_missing_attachment_and_wrong_certificate_type(self):
        self.result["type"] = "software"
        self.run_review()
        self.assertFalse(self.shown)
        self.assertIn("未识别", self.panel.status_label.text())
        self.path.unlink()
        self.run_review()
        self.assertFalse(self.shown)
        self.assertIn("重新定位", self.panel.status_label.text())
