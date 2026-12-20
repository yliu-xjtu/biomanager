"""用临时库验证论文详情的延时保存、提交边界和冲突保护。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from db.database import Database
from ui.main_window import PaperDetailViewDialog


class PaperNotesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "unit.db"))
        self.a = self.db.upsert_paper(title="甲")
        self.b = self.db.upsert_paper(title="乙")
        self.db.update_paper(self.a, notes="原笔记", abstract="原摘要")

    def show(self):
        papers = [self.db.get_paper_by_id(pid) for pid in (self.a, self.b)]
        view = PaperDetailViewDialog(self.db, papers, str(self.root))
        self.addCleanup(view.deleteLater)
        self.addCleanup(view.hide)
        view.show()
        view.activateWindow()
        self.app.processEvents()
        return view

    def test_switch_saves_both_fields_and_close_can_clear_one(self):
        view = self.show()
        view.abstract_edit.setPlainText("摘要甲")
        view.notes_edit.setPlainText("  第一段\n\n第二段")
        view.paper_list.setCurrentRow(1)
        self.assertFalse(view._timer.isActive())
        self.assertEqual(view.notes_edit.toPlainText(), "")
        view.notes_edit.setPlainText("乙笔记")
        view.paper_list.setCurrentRow(0)
        self.assertEqual(view.notes_edit.toPlainText(), "  第一段\n\n第二段")
        self.assertEqual(self.db.get_paper_by_id(self.a)["abstract"], "摘要甲")
        self.assertEqual(self.db.get_paper_by_id(self.b)["notes"], "乙笔记")
        view.abstract_edit.clear()
        view.close_btn.click()
        self.assertIsNone(self.db.get_paper_by_id(self.a)["abstract"])
        self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "  第一段\n\n第二段")

    def test_debounce_shortcut_and_no_updates_on_browsing(self):
        with patch.object(self.db, "update_paper", wraps=self.db.update_paper) as update:
            view = self.show()
            view.paper_list.setCurrentRow(1)
            view.paper_list.setCurrentRow(0)
            view._timer.setInterval(10)
            saved = QSignalSpy(view._timer.timeout)
            view.notes_edit.setPlainText("草")
            view.notes_edit.setPlainText("草稿")
            update.assert_not_called()
            self.assertTrue(saved.wait(2000))
            self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "草稿")
            update.assert_called_once()
            view.notes_edit.setPlainText("保存")
            QTest.keyClick(view.notes_edit, Qt.Key_S, Qt.ControlModifier)
            QTest.keyRelease(view.notes_edit, Qt.Key_Control)
            self.assertFalse(view._timer.isActive())
            self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "保存")
            view.close()
            self.assertEqual(update.call_count, 2)

    def test_escape_and_window_close_flush(self):
        for notes, close in (("用 Esc", lambda w: QTest.keyClick(w, Qt.Key_Escape)),
                             ("用窗口按钮", lambda w: w.close())):
            view = self.show()
            view.notes_edit.setPlainText(notes)
            close(view)
            self.assertFalse(view.isVisible())
            self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], notes)

    def test_write_failure_stays_on_same_row_and_retry_saves(self):
        view = self.show()
        view.notes_edit.setPlainText("恢复后重试")
        with patch.object(self.db, "update_paper", side_effect=sqlite3.OperationalError("只读")):
            view.paper_list.setCurrentRow(1)
            self.assertEqual(view.paper_list.currentRow(), 0)
            self.assertEqual(view.paper_list.selectedItems(), [view.paper_list.item(0)])
            view.close_btn.click()
            QTest.keyClick(view, Qt.Key_Escape)
            view.close()
            self.assertTrue(view.isVisible())
            self.assertIn("未保存", view.status_label.text())
            self.assertEqual(view.notes_edit.toPlainText(), "恢复后重试")
            self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "原笔记")
        view.save_btn.click()
        self.assertTrue(view.save_btn.isHidden())
        self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "恢复后重试")
        self.assertIsNone(self.db.get_paper_by_id(self.b)["notes"])

    def test_independent_writes_merge_but_overlap_requires_explicit_discard(self):
        view = self.show()
        self.db.update_paper(self.a, abstract="其他窗口的摘要")
        view.notes_edit.setPlainText("自己的笔记")
        self.assertTrue(view._save_current())
        self.assertEqual(self.db.get_paper_by_id(self.a)["abstract"], "其他窗口的摘要")
        view.notes_edit.setPlainText("新内容")
        view.abstract_edit.setPlainText("待合并")
        view.close()
        self.assertTrue(view.isVisible())
        self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "自己的笔记")
        with patch.object(QMessageBox, "question", side_effect=(QMessageBox.No, QMessageBox.Yes)):
            view.discard_btn.click()
            self.assertTrue(view.isVisible())
            view.discard_btn.click()
        self.assertFalse(view.isVisible())
        self.assertEqual(self.db.get_paper_by_id(self.a)["abstract"], "其他窗口的摘要")

    def test_replaced_library_cannot_receive_draft_even_with_identical_ids(self):
        view = self.show()
        view.notes_edit.setPlainText("待保存")
        copy = self.root / "copy.db"
        copy.write_bytes(Path(self.db.db_path).read_bytes())
        copy.replace(self.db.db_path)
        self.assertFalse(view._save_current())
        self.assertEqual(self.db.get_paper_by_id(self.a)["notes"], "原笔记")

    def test_deleted_row_keeps_draft(self):
        view = self.show()
        self.db.delete_paper(self.a)
        view.notes_edit.setPlainText("草稿")
        self.assertFalse(view._save_current())
        self.assertEqual(view.notes_edit.toPlainText(), "草稿")
        self.assertIn("删除", view.status_label.text())

    def test_ambiguous_extract_or_cancel_keeps_manual_abstract(self):
        path = self.root / "input.pdf"
        fid = self.db.upsert_pdf_file(path.name, "sample", 0, 0)
        self.db.link_paper_pdf(self.a, fid)
        view = self.show()
        view.current_paper["file_path"] = path.name
        for content in ("Only title", "Abstract\n" + "Sample " * 10 + "\nKeywords"):
            with fitz.open() as doc:
                doc.new_page().insert_text((50, 50), content)
                path.write_bytes(doc.tobytes())
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as confirm:
                view.extract_abstract_btn.click()
                self.assertEqual(confirm.call_count, int(content.startswith("Abstract")))
            self.assertEqual(view.abstract_edit.toPlainText(), "原摘要")
            self.assertFalse(view._timer.isActive())
