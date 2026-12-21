"""用临时文献库核对提醒设置、范围及核对方式，任何测试都不访问网络。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.local_review import read_front
from core.metadata import prepare_batch
from core.smart_review import SmartOptions, suggest_smart
from db.backup import restore_backup, save_backup
from db.database import Database
from db.paper_review import reviewed_ids, set_reviewed
from db.stars import set_starred
from ui.library_view import matching
from ui.list_filter import ListFilter
from ui.main_window import MainWindow
from ui.smart_review import SmartReviewDialog


class ReviewConfirmationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "library.db"))
        self.pid = self.db.upsert_paper(title="A study of changing weather",
                                        authors="Ray, Alex; Ming Li", publication_type="conference")
        self.enterContext(patch("ui.smart_review.load_settings", return_value={}))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.enterContext(patch.object(QMessageBox, "information"))
        network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)

    def _window(self):
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        return window

    def _dialog(self, window, selected=None, dirty=None):
        dialog = SmartReviewDialog(window, window.paper_model._data, window._list_filter.review_reasons(),
                                   selected or set(), dirty)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def _reviewed(self):
        return reviewed_ids(self.db, self.db.get_all_papers())

    def test_confirm_restore_and_manual_recheck_even_when_no_pending_items(self):
        window = self._window()
        self.assertIn("(1)", window.btn_smart.text())
        paper = self.db.get_paper_by_id(self.pid)

        def mark(dialog):
            self.assertEqual(dialog.scope.currentData(), "pending")
            dialog.table.cellWidget(0, 3).click()
            self.assertTrue(dialog.review_changed)
            self.assertFalse(dialog.papers)
            self.assertFalse(dialog.start.isEnabled())
            self.assertEqual(dialog.scope.currentData(), "reviewed")
            return QDialog.Rejected

        with patch.object(SmartReviewDialog, "exec", mark):
            window._smart_review()
        self.assertIn("(0)", window.btn_smart.text())
        self.assertEqual(self.db.get_paper_by_id(self.pid), paper)
        source = ListFilter(Database(self.db.db_path), 0)
        self.assertFalse(matching(source, ("", None, None, "待核对")))
        self.assertEqual([p["id"] for p in matching(source, ("", None, None, "已核实"))], [self.pid])

        def recheck(dialog):
            self.assertFalse(dialog.papers)
            dialog.table.item(0, 0).setCheckState(Qt.Checked)
            self.assertTrue(dialog.options.manual)
            return QDialog.Accepted

        with (patch.object(SmartReviewDialog, "exec", recheck),
              patch.object(window.detail_panel, "_review_selected") as run):
            window._smart_review()
            run.assert_called_once()
        self.assertEqual(self._reviewed(), {self.pid})
        dialog = self._dialog(window, {self.pid})
        self.assertFalse(dialog.papers)
        dialog.table.cellWidget(0, 3).click()
        self.assertFalse(self._reviewed())
        self.assertIn(self.pid, ListFilter(self.db, 0).review_reasons())
        self.warning.assert_not_called()

    def test_batch_preserves_pending_and_does_not_select_confirmed_or_dirty(self):
        second = self.db.upsert_paper(title="Other study")
        window = self._window()
        dialog = self._dialog(window, dirty=second)
        by_id = {row["id"]: i for i, row in enumerate(dialog.rows)}
        self.assertFalse(dialog.table.cellWidget(by_id[second], 3).isEnabled())
        dialog.table.cellWidget(by_id[self.pid], 3).click()
        self.assertFalse(dialog.papers)
        window._refresh_list(0)
        dialog = self._dialog(window)
        self.assertEqual([p["id"] for p in dialog.papers], [second])
        dialog.scope.setCurrentIndex(dialog.scope.findData("reviewed"))
        self.assertEqual([p["id"] for p in dialog.rows], [self.pid])
        self.assertFalse(dialog.papers)
        dialog.scope.setCurrentIndex(dialog.scope.findData("all"))
        self.assertFalse(dialog.papers)
        dialog._select(None)
        self.assertEqual({p["id"] for p in dialog.papers}, {self.pid, second})

    def test_key_fields_and_attachment_hashes_invalidate_but_notes_and_display_do_not(self):
        for path, digest in (("one.pdf", "one"), ("two.pdf", "two")):
            (self.root / path).write_bytes(b"pdf")
            self.db.link_paper_pdf(self.pid, self.db.upsert_pdf_file(path, digest, 3, 1))
        paper, = self.db.get_all_papers()
        set_reviewed(self.db, paper, True)
        set_starred(self.db, 0, [paper], True)
        self.db.update_paper(self.pid, authors="Alex Ray; Li, Ming", notes="new", impact_factor=2)
        self.db.set_paper_tags(self.pid, ["project"])
        self.assertEqual(self._reviewed(), {self.pid})
        self.db.upsert_pdf_file("two.pdf", "new", 3, 2)
        self.assertFalse(self._reviewed())
        for key, value in (("publication_type", "journal"), ("year", 2024), ("doi", "10.5523/demo"),
                           ("title", "A different title"), ("authors", "Alex Ray")):
            with self.subTest(key=key):
                set_reviewed(self.db, self.db.get_all_papers()[0], True)
                self.db.update_paper(self.pid, **{key: value})
                self.assertFalse(self._reviewed())

    def test_stale_rows_cannot_dismiss_and_error_keeps_current_selection(self):
        window = self._window()
        dialog = self._dialog(window)
        self.db.update_paper(self.pid, title="Changed elsewhere")
        dialog.table.cellWidget(0, 3).click()
        self.warning.assert_called_once()
        self.assertFalse(dialog.review_changed)
        self.assertEqual([p["id"] for p in dialog.papers], [self.pid])
        with self.assertRaises(ValueError):
            set_reviewed(self.db, dialog.papers[0], True)
        self.assertFalse(self._reviewed())

    def test_backup_and_deletion(self):
        set_reviewed(self.db, self.db.get_all_papers()[0], True)
        for suffix in (".db", ".sql"):
            path = self.root / ("backup" + suffix)
            save_backup(self.db, path)
            with self.db.connection() as conn:
                conn.execute("DELETE FROM papers")
                self.assertIsNone(conn.execute("SELECT 1 FROM paper_review_confirmations").fetchone())
            restore_backup(self.db, path)
            self.assertEqual(self._reviewed(), {self.pid})

    def test_complete_selected_row_can_run_manually_and_methods_share_one_scope(self):
        complete = self.db.upsert_paper(title="Predicting the weather", authors="Liz Green; Rob Sky",
                                        year=2024, venue="Weather")
        window = self._window()
        dialog = self._dialog(window, {complete})
        self.assertEqual(dialog.scope.currentData(), "all")
        self.assertEqual([p["id"] for p in dialog.papers], [complete])
        self.assertEqual(dialog.mode, "smart")
        self.assertTrue(dialog.options.manual)
        for mode in ("online", "model", "pdf", "smart"):
            dialog.method.setCurrentIndex(dialog.method.findData(mode))
            self.assertEqual(dialog.mode, mode)
            self.assertEqual(dialog.online.isHidden(), mode != "smart")
            self.assertEqual([p["id"] for p in dialog.papers], [complete])
        batch = prepare_batch(self.db, [complete], pdf_rows=dialog.papers)
        with patch("core.smart_review.read_front", wraps=read_front) as read:
            suggest_smart(self.db, batch, batch.papers[0], SmartOptions())
            read.assert_not_called()
            suggest_smart(self.db, batch, batch.papers[0], dialog.options)
            read.assert_called_once()
