import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.i18n import language, set_language
from core.merge import compare_papers
from core.scanner import compute_sha256
from db.database import Database
from ui.library_maintenance import LibraryMaintenanceDialog
from ui.main_window import MainWindow
from ui.merge_dialog import MergeDialog


class MaintenanceUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / "测试库 #1.db"))
        self.a = self.db.upsert_paper(title="电网状态估计", year=2025, authors="陈甲", doi="10.1234/AA")
        self.b = self.db.upsert_paper(title="电网 状态估计", year=2025, authors="陈乙")
        for method in ("warning", "question", "information"):
            mock = patch.object(QMessageBox, method, return_value=QMessageBox.No)
            setattr(self, method, mock.start())
            self.addCleanup(mock.stop)

    def check(self, *, wait=True):
        dialog = LibraryMaintenanceDialog(self.db)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(self.close, dialog)
        dialog.show()
        if wait:
            self.finish(dialog)
        return dialog

    def finish(self, dialog):
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(dialog.worker)

    def close(self, dialog):
        dialog.close()
        if dialog.worker:
            self.finish(dialog)

    def test_english_check_and_merge_keep_original_record_values(self):
        self.addCleanup(set_language, language())
        set_language("en")
        dialog = self.check()
        self.assertIn("Check Library", dialog.windowTitle())
        self.assertEqual(dialog.tabs.tabText(0), "Possible duplicates (1)")
        pair, cells, _, _ = dialog.tabs.currentWidget().model().visible[0]
        self.assertIn("电网状态估计", cells[0])
        self.assertIn("Same title and year", cells[2])
        preview = MergeDialog(self.db, compare_papers(self.db, pair))
        self.addCleanup(preview.deleteLater)
        self.assertEqual(preview.table.item(0, 0).text(), "Title")
        self.assertIn("电网状态估计", preview.preview.toPlainText())
        self.assertEqual(preview.keeper.currentData(), self.a)

    def test_filter_resets_selection_and_opens_only_visible_pair(self):
        c = self.db.upsert_paper(title="配电网负荷预测", year=2026, authors="李丙")
        d = self.db.upsert_paper(title="配电网负荷预测", year=2026, doi="10.1234/BB")
        dialog = self.check()
        table = dialog.tabs.currentWidget()
        self.assertEqual(table.model().rowCount(), 2)
        table.selectRow(0)
        dialog.search.setText("10.1234/bb")
        self.assertEqual(table.model().rowCount(), 1)
        self.assertFalse(dialog.action.isEnabled())
        table.selectRow(0)
        self.assertIn("李丙", dialog.detail.text())

        def submit(merge):
            self.assertEqual(merge.keeper.currentData(), c)
            merge.keeper.setCurrentIndex(1)
            self.question.return_value = QMessageBox.Yes
            merge.merge_button.click()
            return merge.result()

        with patch.object(MergeDialog, "exec", submit):
            dialog.action.click()
        self.finish(dialog)
        self.assertEqual(dialog.changed, {("paper", c), ("paper", d)})
        self.assertTrue(self.db.get_paper_by_id(self.a))
        self.assertTrue(self.db.get_paper_by_id(self.b))
        self.assertIsNone(self.db.get_paper_by_id(c))
        self.assertEqual(self.db.get_paper_by_id(d)["authors"], "李丙")
        self.assertIn("筛选", dialog.detail.text())
        dialog.search.clear()
        self.assertEqual(table.model().rowCount(), 1)
        backup, = self.root.glob("*_before_merge_*.db")
        self.assertIn(str(backup), self.information.call_args.args[2])

    def test_cancel_merge_then_reject_stale_choice(self):
        dialog = self.check()
        dialog.tabs.currentWidget().selectRow(0)
        pair = dialog._selected()[0]
        merge = MergeDialog(self.db, compare_papers(self.db, pair), dialog)
        merge.keeper.setCurrentIndex(1)
        merge.selectors["authors"].setCurrentIndex(1)
        self.assertIn("合并后    陈甲", merge.preview.toPlainText())
        merge.merge_button.click()
        self.assertEqual(self.question.call_args.args[-1], QMessageBox.No)
        self.assertFalse(merge.backup_path)
        self.db.update_paper(self.b, notes="并发修改")
        self.question.return_value = QMessageBox.Yes
        merge.merge_button.click()
        self.assertIn("变更", self.warning.call_args.args[2])
        self.assertEqual(len(self.db.get_all_papers()), 2)
        self.assertFalse(list(self.root.glob("*_before_*.db")))

    def test_conflicting_dois_can_only_be_compared(self):
        self.db.update_paper(self.b, doi="10.1234/different")
        dialog = self.check()
        dialog.tabs.currentWidget().selectRow(0)
        merge = MergeDialog(self.db, compare_papers(self.db, dialog._selected()[0]), dialog)
        self.assertFalse(merge.merge_button.isEnabled())
        self.assertFalse(merge.keeper.isEnabled())
        self.assertFalse(merge.selectors)
        self.assertIn("DOI 冲突", dialog._selected()[1])

    def target(self, same):
        pdf = self.root / "新位置.pdf"
        with fitz.open() as doc:
            doc.new_page()
            doc.save(str(pdf))
        fid = self.db.upsert_pdf_file("旧路径.pdf", compute_sha256(pdf) if same else "a" * 64,
                                      10, 1, "success")
        self.db.link_paper_pdf(self.a, fid)
        self.db.save_fulltext(fid, "原全文")
        return pdf, fid

    def test_relink_shared_pdf_only_after_confirmation(self):
        pdf, fid = self.target(True)
        self.db.link_paper_pdf(self.b, fid)
        before = pdf.read_bytes()
        dialog = self.check()
        dialog.tabs.setCurrentIndex(1)
        table = dialog.tabs.currentWidget()
        self.assertEqual(table.model().rowCount(), 2)
        table.selectRow(0)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(pdf), "")):
            dialog.action.click()
            self.assertIn("2 条记录", self.question.call_args.args[2])
            self.assertFalse(list(self.root.glob("*_before_*.db")))
            self.question.return_value = QMessageBox.Yes
            dialog.action.click()
        self.finish(dialog)
        self.assertEqual(table.model().rowCount(), 0)
        self.assertEqual(dialog.changed, {("paper", self.a), ("paper", self.b)})
        self.assertEqual(self.db.get_fulltext(fid), "原全文")
        self.assertEqual(pdf.read_bytes(), before)

    def test_different_pdf_needs_second_confirmation(self):
        pdf, fid = self.target(False)
        dialog = self.check()
        dialog.tabs.setCurrentIndex(1)
        dialog.tabs.currentWidget().selectRow(0)
        self.question.return_value = QMessageBox.Yes
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(pdf), "")):
            dialog.action.click()
            self.assertIn("指纹不同", self.question.call_args.args[2])
            self.assertEqual(self.warning.call_args.args[-1], QMessageBox.No)
            self.assertEqual(self.db.get_fulltext(fid), "原全文")
            self.assertFalse(dialog.changed)
            self.warning.return_value = QMessageBox.Yes
            dialog.action.click()
        self.finish(dialog)
        self.assertIsNone(self.db.get_fulltext(fid))
        self.assertEqual(self.db.get_pdf_by_path(pdf.name)["parse_status"], "needs_review")
        self.assertEqual(len(list(self.root.glob("*_before_relink_*.db"))), 1)

    def test_check_failure_clears_old_selection_then_allows_retry(self):
        dialog = self.check()
        table = dialog.tabs.currentWidget()
        table.selectRow(0)
        with patch("ui.library_maintenance.find_missing", side_effect=OSError("读取出错")):
            dialog.rescan.click()
            self.finish(dialog)
        self.assertIn("读取出错", dialog.detail.text())
        self.assertEqual(table.model().rowCount(), 0)
        self.assertFalse(dialog.action.isEnabled())
        dialog.rescan.click()
        self.finish(dialog)
        self.assertEqual(table.model().rowCount(), 1)

    def test_close_while_checking_waits_for_worker(self):
        release = Event()
        with patch("ui.library_maintenance.find_duplicates", side_effect=lambda db: release.wait(3) and []):
            dialog = self.check(wait=False)
            dialog.close()
            self.assertTrue(dialog.worker.isInterruptionRequested())
            release.set()
            self.finish(dialog)
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.changed)

    def test_menu_respects_busy_state_filters_and_other_editors(self):
        patent = self.db.upsert_patent(title="专利", file_path="原路径.pdf")
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        action, = [a for a in window.findChildren(QAction) if a.text() == "文献库检查…"]
        window.search_edit.setText("电网")
        window.detail_panel.load_paper(self.db.get_paper_by_id(self.b))
        window.patent_detail_panel.load_patent(self.db.get_patent_by_id(patent))
        window.patent_detail_panel.title_edit.setText("尚未保存的专利")
        window.detail_panel.ocr_in_progress = True
        with patch("ui.library_maintenance.LibraryMaintenanceDialog") as dialog:
            action.trigger()
            dialog.assert_not_called()
        window.detail_panel.ocr_in_progress = False

        def check(dialog):
            self.finish(dialog)
            dialog.tabs.currentWidget().selectRow(0)
            dialog.action.click()
            self.finish(dialog)
            dialog.close()

        def submit(merge):
            self.question.return_value = QMessageBox.Yes
            merge.merge_button.click()
            return merge.result()

        with patch.object(LibraryMaintenanceDialog, "exec", check), patch.object(MergeDialog, "exec", submit):
            action.trigger()
        self.assertIn("未保存编辑", self.question.call_args.args[2])
        self.assertEqual(window.paper_model.rowCount(), 1)
        self.assertIsNone(window.detail_panel.current_paper)
        self.assertEqual(window.patent_detail_panel.title_edit.text(), "尚未保存的专利")
        self.assertEqual(window.search_edit.text(), "电网")
