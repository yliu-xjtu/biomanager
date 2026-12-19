"""导入后只核对残留疑点，不重跑 OCR 或联网。"""
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog

from core.import_services import Pending
from core.scanner import compute_sha256
from ui.import_review import ImportReviewDialog, _PageDialog


class ImportReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "sample.pdf"
        with fitz.open() as document:
            document.new_page().insert_text((20, 110), "Review test")
            document.save(self.path)
        self.db = SimpleNamespace(db_path=str(self.path.with_suffix(".db")))
        self.paper = self.item("paper", 5, {"authors": "Lin Li; Ben West", "year": 2025})
        self.patent = self.item("patent", 5, {"inventors": "陈甲;王乙"})
        no_offer = self.item("paper", 9, {})
        self.items = [self.paper, self.patent, no_offer]
        for name in ("requests.sessions.Session.request", "PySide6.QtWidgets.QMessageBox.question"):
            probe = self.enterContext(patch(name, side_effect=AssertionError("不允许联网或二次确认")))
            self.addCleanup(probe.assert_not_called)
        self.apply = self.enterContext(patch("core.import_services.apply_pending"))
        self.dialog = ImportReviewDialog(None, self.db, self.items, "已导入 10 条，仅 3 条待核对。")
        self.addCleanup(self.dialog.deleteLater)
        self.dialog.show()
        self.app.processEvents()

    def item(self, kind, index, offers):
        names = {"authors": "Lin Li"} if kind == "paper" else {"inventors": "陈甲;王丙"}
        return Pending(kind=kind, record={"id": index, "title": "示例条目", **names},
                       path=self.path.name, digest=compute_sha256(self.path), offers=offers,
                       reasons=("姓名需要核对",))

    def test_unchecked_by_default_and_close_without_writing(self):
        dialog = self.dialog
        self.assertEqual(dialog.table.rowCount(), 4)
        self.assertFalse(dialog.apply_button.isEnabled())
        self.assertIn("姓名需要核对", dialog.details.toPlainText())
        self.assertIn("Lin Li; Ben West", dialog.details.toPlainText())
        self.assertFalse(hasattr(self.paper, "cloud_text"))
        dialog.table.item(0, 0).setCheckState(Qt.Checked)
        self.assertFalse(dialog.review.isEnabled())
        dialog.close()
        self.assertIsNone(dialog.review_item)
        self.assertFalse(dialog.updated)
        self.apply.assert_not_called()

    def test_one_write_across_records_and_open_unresolved_detail(self):
        thread = []

        def commit(db, changes):
            thread.append(threading.current_thread())
            return Path("before_test.db")

        self.apply.side_effect = commit
        dialog = self.dialog
        for row in range(3):
            dialog.table.item(row, 0).setCheckState(Qt.Checked)
        dialog.apply_button.click()
        dialog.apply_button.click()
        self.apply.assert_called_once_with(self.db, [(self.paper, self.paper.offers), (self.patent, self.patent.offers)])
        self.assertIsNot(thread[0], threading.current_thread())
        self.assertEqual(dialog.updated, {("paper", 5), ("patent", 5)})
        self.assertIn("before_test.db", dialog.status.text())
        self.assertFalse(dialog.apply_button.isEnabled())
        dialog.table.setCurrentCell(3, 0)
        self.assertIn("无可靠候选", dialog.table.item(3, 3).text())
        dialog.review.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertIs(dialog.review_item, self.items[2])

    def test_failure_retains_selection_and_does_not_claim_success(self):
        self.apply.side_effect = ValueError("记录已变更")
        dialog = self.dialog
        dialog.table.item(1, 0).setCheckState(Qt.Checked)
        dialog.apply_button.click()
        self.apply.assert_called_once_with(self.db, [(self.paper, {"year": 2025})])
        self.assertIn("已变更", dialog.status.text())
        self.assertTrue(dialog.apply_button.isEnabled())
        self.assertFalse(dialog.updated)
        self.assertIsNone(dialog.backup)

    def test_zoomed_certificate_preview_only_selects_original_suggestion(self):
        observed = []

        def show(page):
            page.show()
            self.app.processEvents()
            before = page.page.width()
            page.zoom.setCurrentIndex(2)
            observed.append((page.windowTitle(), page.page.width() > before))
            return QDialog.Accepted

        dialog = self.dialog
        dialog.table.setCurrentCell(2, 0)
        self.assertIn("王丙→王乙", dialog.details.toPlainText())
        with patch.object(_PageDialog, "exec", show):
            dialog.preview.click()
            self.assertEqual(observed, [("对照证书", True)])
            self.assertEqual(dialog._selected(), [(self.patent, self.patent.offers)])
            self.apply.assert_not_called()
            self.path.write_bytes(b"changed")
            dialog.preview.click()
            self.assertEqual(len(observed), 1)
            self.assertIn("无法预览", dialog.status.text())
