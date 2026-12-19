"""合成证书和临时文献库下的发明人人工核对。"""
from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from db.database import Database
from ui.patent_detail_panel import PatentDetailPanel
from ui.patent_review import InventorReviewDialog


class InventorReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "example.pdf"
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((112, 240), "发明专利证书\n发明名称：样例设备\n发明人：陈甲；林清；郭乙\n"
                            "专利号：ZL202410000001.X\n专利申请日：2024年01月01日\n专利权人：测试单位\n"
                            "授权公告日：2025年02月01日\n授权公告号：CN123456789B", fontname="china-s")
            doc.save(self.path)
        self.db = Database(str(self.root / "test.db"))
        self.pid = self.db.upsert_patent(title="样本", file_path=self.path.name, patent_number="ZL202410000001.X")
        self.original = self.db.get_patent_by_id(self.pid)
        self.panel = PatentDetailPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_database(self.db, lambda path: str(self.root / path))
        self.panel.load_patent(self.original.copy())
        self.result = dict(type="patent", data={"title": "不应覆盖", "patent_number": self.original["patent_number"]},
                           review_fields=("inventors",), inventor_candidates=("陈甲;林晴;郭乙", "陈甲;林青;郭乙"))
        net = patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected network"))
        self.addCleanup(net.stop)
        self.addCleanup(net.start().assert_not_called)

    def review(self, action=None, accept=True):
        self.shown = False

        def show(dialog):
            self.shown = True
            dialog.show()
            self.app.processEvents()
            self.preview = dialog.page.pixmap().size()
            before = dialog.page.width()
            dialog.zoom.setCurrentIndex(2)
            self.enlarged = dialog.page.width() > before and dialog.scroll.horizontalScrollBar().maximum() > 0
            self.diff = dialog.diff.toPlainText()
            self.candidates = [dialog.sources.itemData(i) for i in range(dialog.sources.count())]
            if action:
                action(dialog)
            return QDialog.Accepted if accept else QDialog.Rejected

        lookup = (patch("core.extractor.extract_certificate_info", return_value=self.result)
                  if self.result else nullcontext())
        with lookup, patch.object(InventorReviewDialog, "exec", show):
            self.panel.inventors_btn.click()
            self.assertFalse(self.panel.inventors_btn.isEnabled())
            self.assertTrue(self.panel.ocr_thread.wait(5000))
            self.app.processEvents()
            self.assertTrue(self.panel.inventors_btn.isEnabled())

    def test_real_text_layer_with_html_ocr_compares_names_before_applying(self):
        self.result = None
        html = "<table><tr><td>发明人</td><td>陈甲</td><td>林晴</td><td>郭乙</td></tr></table>"
        self.assertEqual(self.panel._extract_from_ocr(html)["inventors"], "陈甲;林晴;郭乙")
        self.panel.ocr_result.setPlainText(html)
        self.review(lambda d: d.sources.setCurrentIndex(1))
        self.assertTrue(self.shown, self.panel.status_label.text())
        self.assertEqual(self.candidates, ["陈甲;林晴;郭乙", "陈甲;林清;郭乙"])
        self.assertEqual(self.panel._form(), {**self.panel._baseline, "inventors": "陈甲;林清;郭乙"})

    def test_multi_certificate_text_and_unseparated_names_never_autofill(self):
        self.panel.ocr_result.setPlainText("发明人：陈甲林清郭乙")
        with patch.object(QMessageBox, "warning"), patch.object(QMessageBox, "information"):
            self.panel._parse_ocr_text()
            self.assertFalse(self.panel.inventors_edit.text())
            self.panel.ocr_result.setPlainText("发明人：陈甲；林清\n专利号：ZL202410000001.X\n专利号：ZL202010000001.1")
            self.panel._parse_ocr_text()
            self.assertFalse(self.panel.inventors_edit.text())
        self.review()
        self.assertFalse(self.shown)

    def test_conflict_preview_highlights_characters_and_manual_edit_only_changes_form(self):
        self.assertEqual(self.panel.inventors_btn.text(), "补识发明人")
        self.review(accept=False)
        self.assertTrue(self.shown, self.panel.status_label.text())
        self.assertEqual(self.candidates, list(self.result["inventor_candidates"]))
        self.assertIn("第2位", self.diff)
        self.assertIn("第2字 青→晴", self.diff)
        self.assertFalse(self.preview.isEmpty())
        self.assertTrue(self.enlarged)
        self.assertEqual(self.panel._form(), self.panel._baseline)
        self.review(lambda d: d.edit.setPlainText("陈甲；林清\n郭乙"))
        self.assertEqual(self.panel._form(), {**self.panel._baseline, "inventors": "陈甲;林清;郭乙"})
        self.assertEqual(self.db.get_patent_by_id(self.pid), self.original)
        self.assertEqual(self.panel.inventors_btn.text(), "核对发明人")
        self.panel.save_btn.click()
        self.assertEqual(self.db.get_patent_by_id(self.pid)["inventors"], "陈甲;林清;郭乙")

    def test_ocr_suggests_complete_list_even_when_existing_name_is_nonempty(self):
        self.panel.inventors_edit.setText("陈甲;郭乙")
        text = "发明人：陈甲；林清；郭乙\n专利号：ZL202410000001.X"
        with patch("ui.patent_detail_panel.finish_ocr", return_value=text), patch.object(QMessageBox, "warning"):
            self.panel._on_ocr_finished()
        self.assertEqual(self.panel.inventors_edit.text(), "陈甲;郭乙")
        self.assertIn("核对发明人", self.panel.status_label.text())
        self.result = dict(type=None, data={})  # 本机 OCR 无结果
        self.review()
        self.assertTrue(self.shown, self.panel.status_label.text())
        self.assertIn("第2位新增 林清", self.diff)
        self.assertNotIn("第3位", self.diff)
        self.assertEqual(self.panel.inventors_edit.text(), "陈甲;林清;郭乙")
        self.assertEqual(self.db.get_patent_by_id(self.pid), self.original)

    def test_unreadable_text_allows_manual_entry_next_to_preview(self):
        self.result = dict(type=None, data={})
        self.review(lambda d: d.edit.setPlainText("陈甲;林清;郭乙"))
        self.assertEqual(self.panel.inventors_edit.text(), "陈甲;林清;郭乙")

    def test_identifier_conflicts_and_other_records_block_combining_names(self):
        self.result["review_fields"] = ("patent_number", "inventors")
        self.review()
        self.assertFalse(self.shown)
        self.result["review_fields"] = ("inventors",)
        self.panel.ocr_result.setPlainText("专利号：ZL202010000001.1\n发明人：钱某")
        self.review()
        self.assertFalse(self.shown)
        self.panel.ocr_result.clear()
        self.db.upsert_patent(title="其他记录", grant_number="CN123456789B")
        self.result["data"]["grant_number"] = "CN123456789B"
        self.review()
        self.assertFalse(self.shown)
        self.assertEqual(self.panel._form(), self.panel._baseline)

    def test_recheck_after_dialog_rejects_changed_attachment_database_form_and_ocr(self):
        for action in (lambda d: self.panel.ocr_result.setPlainText("重新输入"),
                       lambda d: self.panel.load_patent(self.original.copy()),
                       lambda d: self.panel.title_edit.setText("手改"),
                       lambda d: self.db.update_patent(self.pid, title="其他窗口编辑"),
                       lambda d: self.path.write_bytes(b"replacement")):
            self.panel.load_patent(self.original.copy())
            self.review(action)
            self.assertTrue(self.shown)
            self.assertFalse(self.panel.inventors_edit.text())
            self.db.update_patent(self.pid, title=self.original["title"])
