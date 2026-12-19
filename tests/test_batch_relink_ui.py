"""批量定位的可见范围、确认和后台线程生命周期。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from core.attachments import find_missing
from core.scanner import compute_sha256
from db.database import Database
from ui.batch_relink_dialog import BatchRelinkDialog
from ui.library_maintenance import LibraryMaintenanceDialog
from ui.main_window import MainWindow


class BatchRelinkUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(str(self.root / "测试.db"))
        self.folder = self.root / "新位置"
        self.folder.mkdir()
        self.a = self.link("论文 A")
        self.b = self.link("论文 B")
        for method in ("warning", "question", "information"):
            mock = patch.object(QMessageBox, method, return_value=QMessageBox.No)
            setattr(self, method, mock.start())
            self.addCleanup(mock.stop)

    def link(self, name):
        paper = self.db.upsert_paper(title=name)
        path = self.folder / f"{name}.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((30, 40), str(paper))
            doc.save(str(path))
        fid = self.db.upsert_pdf_file(f"{name}旧.pdf", compute_sha256(path), 50, 1, "success")
        self.db.link_paper_pdf(paper, fid)
        return paper

    def finish(self, dialog):
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(dialog.worker)

    def close(self, dialog):
        dialog.close()
        if dialog.worker:
            self.finish(dialog)
        dialog.deleteLater()

    def preview(self, items=None, *, wait=True, **kwargs):
        dialog = BatchRelinkDialog(self.db, items or find_missing(self.db), self.folder, **kwargs)
        self.addCleanup(self.close, dialog)
        dialog.show()
        if wait:
            self.finish(dialog)
        return dialog

    def test_preview_selects_only_exact_matches_and_confirms_checked_subset(self):
        self.db.upsert_patent(title="证书", file_path="证书.pdf")
        dialog = self.preview()
        self.assertEqual(dialog.model.rowCount(), 3)
        self.assertEqual(dialog.model.checked, {0, 1})
        self.assertIn("论文 A旧.pdf", dialog.detail.toPlainText())
        self.assertIn("新位置", dialog.detail.toPlainText())
        dialog.table.selectRow(2)
        self.assertIn("证书", dialog.detail.toPlainText())
        self.assertFalse(dialog.model.setData(dialog.model.index(2, 0), Qt.Checked, Qt.CheckStateRole))
        dialog.toggle.click()
        self.assertFalse(dialog.apply_button.isEnabled())
        dialog.toggle.click()
        dialog.table.setCurrentIndex(dialog.model.index(0, 0))
        QTest.keyClick(dialog.table, Qt.Key_Space)
        self.assertEqual(dialog.model.checked, {1})
        dialog.apply_button.click()
        self.assertEqual(self.question.call_args.args[-1], QMessageBox.No)
        self.assertFalse(list(self.root.glob("*_before_*.db")))
        self.assertEqual(len(find_missing(self.db)), 3)
        self.question.return_value = QMessageBox.Yes
        dialog.apply_button.click()
        self.finish(dialog)
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertTrue(dialog.backup_path.exists())
        self.assertEqual(dialog.affected_ids, {self.b})
        self.assertEqual({i.title for i in find_missing(self.db)}, {"论文 A", "证书"})

    def test_shared_pdf_protects_hidden_and_unsaved_papers(self):
        fid = self.db.get_pdf_by_path("论文 A旧.pdf")["id"]
        self.db.link_paper_pdf(self.b, fid)
        filtered = self.preview([i for i in find_missing(self.db) if i.record_id == self.a])
        self.assertFalse(filtered.apply_button.isEnabled())
        self.assertIn("筛选", filtered.detail.toPlainText())
        self.assertIn(f"#{self.b}", filtered.detail.toPlainText())
        dirty = self.preview(dirty_paper=self.a)
        self.assertIn("未保存", dirty.detail.toPlainText())
        self.assertEqual(dirty.model.checked, {1})
        self.assertFalse(list(self.root.glob("*_before_*.db")))

    def test_filter_scopes_search_and_success_refreshes_results(self):
        parent = LibraryMaintenanceDialog(self.db)
        self.addCleanup(self.close, parent)
        parent.show()
        self.finish(parent)
        self.assertFalse(parent.batch_action.isVisible())
        parent.tabs.setCurrentIndex(1)
        self.assertTrue(parent.batch_action.isVisible())
        parent.search.setText("论文 A")
        self.question.return_value = QMessageBox.Yes

        def run(dialog):
            self.finish(dialog)
            self.assertEqual(dialog.model.rowCount(), 1)
            dialog.apply_button.click()
            self.finish(dialog)
            return dialog.result()

        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.folder)), \
                patch.object(BatchRelinkDialog, "exec", run):
            parent.batch_action.click()
            self.finish(parent)
        self.assertEqual(parent.changed, {("paper", self.a)})
        self.assertFalse(parent.batch_action.isEnabled())
        self.assertEqual(parent.search.text(), "论文 A")
        self.assertEqual([item.record_id for item in find_missing(self.db)], [self.b])
        self.assertIn("_before_relink_", self.information.call_args.args[2])

    def test_failed_write_does_not_signal_success(self):
        dialog = self.preview()
        self.question.return_value = QMessageBox.Yes
        (self.folder / "论文 B.pdf").unlink()
        dialog.apply_button.click()
        self.finish(dialog)
        self.warning.assert_called_once()
        self.assertIsNone(dialog.backup_path)
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertEqual(len(find_missing(self.db)), 2)

    def test_main_window_keeps_unsaved_edits_when_other_paths_update(self):
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        window.detail_panel.load_paper(self.db.get_paper_by_id(self.a))
        window.detail_panel.title_edit.setText("未保存的论文标题")
        self.question.return_value = QMessageBox.Yes

        def check(parent):
            self.finish(parent)
            parent.tabs.setCurrentIndex(1)
            parent.batch_action.click()
            self.finish(parent)
            parent.reject()

        def review(dialog):
            self.finish(dialog)
            self.assertIn("未保存", dialog.model.reasons[0])
            self.assertEqual(dialog.model.checked, {1})
            dialog.apply_button.click()
            self.finish(dialog)
            return dialog.result()

        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.folder)), \
                patch.object(LibraryMaintenanceDialog, "exec", check), \
                patch.object(BatchRelinkDialog, "exec", review):
            window._show_library_maintenance()
        self.assertEqual([item.record_id for item in find_missing(self.db)], [self.a])
        self.assertEqual(window.detail_panel.title_edit.text(), "未保存的论文标题")
        self.assertEqual(self.db.get_paper_by_id(self.a)["title"], "论文 A")

    def test_cancel_after_commit_still_reports_success_before_refresh(self):
        dialog = self.preview()
        self.question.return_value = QMessageBox.Yes
        dialog.apply_button.click()
        self.assertTrue(dialog.worker.wait(5000))
        dialog.reject()
        self.app.processEvents()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertTrue(dialog.backup_path.exists())
        self.assertEqual(find_missing(self.db), [])

    def test_early_exit_from_modal_loop_cannot_abandon_running_worker(self):
        def wait_for_cancel(*args, cancelled, progress):
            for _ in range(200):
                if cancelled():
                    raise InterruptedError()
                Event().wait(0.01)

        with patch("ui.batch_relink_dialog.preview_batch_relink", wait_for_cancel):
            dialog = self.preview(wait=False)
            worker = dialog.worker
            QTimer.singleShot(0, lambda: dialog.done(QDialog.Rejected))
            dialog.exec()
            self.assertFalse(worker.isRunning())
            self.app.processEvents()

    def test_close_waits_for_scan_or_write_to_stop(self):
        for stage in ("preview", "apply"):
            with self.subTest(stage=stage):
                release = Event()
                started = Event()

                def wait_for_cancel(*args, cancelled, progress):
                    started.set()
                    release.wait(4)
                    if cancelled():
                        raise InterruptedError()

                with patch(f"ui.batch_relink_dialog.{stage}_batch_relink", wait_for_cancel):
                    dialog = self.preview(wait=stage == "apply")
                    if stage == "apply":
                        self.question.return_value = QMessageBox.Yes
                        dialog.apply_button.click()
                    self.assertTrue(started.wait(2))
                    dialog.close()
                    self.assertTrue(dialog.worker.isInterruptionRequested())
                    release.set()
                    self.finish(dialog)
                self.assertFalse(dialog.isVisible())
                self.assertEqual(dialog.result(), QDialog.Rejected)
                self.assertFalse(list(self.root.glob("*_before_*.db")))
