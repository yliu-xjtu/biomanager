import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from core.scanner import get_file_info
from db.database import Database
from ui.index_worker import IndexDialog
from ui.main_window import MainWindow


class IndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Database(str(self.root / "library.db"))
        for method in ("question", "information", "warning"):
            mock = patch.object(QMessageBox, method)
            setattr(self, method, mock.start())
            self.addCleanup(mock.stop)
        self.question.return_value = QMessageBox.Yes

    def pdf(self, name, *pages):
        path = self.root / name
        with fitz.open() as doc:
            for text in pages:
                doc.new_page().insert_text((32, 32), text)
            doc.save(path)
        info = get_file_info(path)
        info["path"] = name
        return self.db.upsert_pdf_file(**info, parse_status="success")

    def dialog(self):
        dialog = IndexDialog(self.db, self.root)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_decline_does_not_read_pdf_or_report_success(self):
        self.pdf("one.pdf", "one")
        self.question.return_value = QMessageBox.No
        with patch("fitz.open") as read:
            self.dialog().run()
        read.assert_not_called()
        self.information.assert_not_called()
        self.warning.assert_not_called()
        self.assertEqual(self.db.get_fulltext_stats()["indexed"], 0)

    def test_cancel_during_preparation_prevents_later_confirmation(self):
        entered, resume = Event(), Event()
        dialog = self.dialog()

        def stats():
            entered.set()
            resume.wait(5)
            return {"indexed": 0, "total": 1}

        def cancel_when_ready():
            if entered.is_set():
                timer.stop()
                dialog.cancel.click()
                resume.set()

        timer = QTimer(dialog)
        timer.timeout.connect(cancel_when_ready)
        timer.start(5)
        with patch.object(self.db, "get_fulltext_stats", side_effect=stats), \
                patch.object(self.db, "get_unindexed_pdfs") as pending:
            dialog.run()
        self.assertFalse(dialog.worker.isRunning())
        pending.assert_not_called()
        self.question.assert_not_called()
        self.assertIn("停止", self.information.call_args.args[1])

    def test_unreadable_and_empty_attachments_are_retryable(self):
        self.pdf("blank.pdf", "")
        self.pdf("gone.pdf", "gone")
        (self.root / "gone.pdf").unlink()
        good = self.pdf("good.pdf", "Hello", "World")
        self.dialog().run()
        self.assertEqual(self.db.get_fulltext(good).split(), ["Hello", "World"])
        self.assertEqual(len(self.db.get_unindexed_pdfs()), 2)
        message = self.warning.call_args.args[2]
        self.assertIn("失败 2", message)
        self.assertIn("blank.pdf", message)
        self.assertIn("gone.pdf", message)

    def test_same_size_and_mtime_cannot_hide_a_replaced_attachment(self):
        fid = self.pdf("old.pdf", "Original")
        path = self.root / "old.pdf"
        before = path.stat()
        content = path.read_bytes()
        path.write_bytes(content.replace(b"%PDF-", b"%pdf-", 1))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with patch("ui.index_worker.fitz.open") as opened:
            self.dialog().run()
            opened.assert_not_called()
        self.assertIn("文件内容已变更", self.warning.call_args.args[2])
        self.assertIsNone(self.db.get_fulltext(fid))

    def test_worker_reports_pages_and_skips_existing_index(self):
        self.pdf("long.pdf", "abc", "xyz")
        dialog = self.dialog()
        progress = []
        dialog.worker.progress.connect(lambda n, text: progress.append((n, text)))
        with patch("ui.index_worker.monotonic", side_effect=range(10)):
            dialog.run()
        self.assertTrue(any("第 2 / 2 页" in text for _, text in progress))
        self.assertEqual(progress[-1][0], 1)
        self.dialog().run()
        self.assertIn("1 / 1", self.information.call_args.args[2])
        self.question.assert_called_once()

    def test_window_responsive_during_read_and_close_waits_for_worker(self):
        first = self.pdf("one.pdf", "First")
        second = self.pdf("two.pdf", "Second", "More")
        third = self.pdf("three.pdf", "Third")
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        reading, resume = Event(), Event()
        original = fitz.Page.get_text
        calls = []
        observed = []

        def read(page):
            calls.append(get_ident())
            if len(calls) == 2:
                reading.set()
                resume.wait(5)
            return original(page)

        def cancel_when_reading():
            if not reading.is_set():
                return
            timer.stop()
            try:
                dialog = window.index_dialog
                window._switch_database("ignored.db")
                window._rebuild_database()
                window._refresh_database()
                window._build_fulltext_index()
                observed.extend([window.close(), dialog.close(), dialog.cancel.isEnabled(),
                                 dialog.worker.isRunning(), window.scan_thread])
            finally:
                resume.set()

        timer = QTimer(window)
        timer.timeout.connect(cancel_when_reading)
        timer.start(5)
        with patch.object(fitz.Page, "get_text", new=read):
            window._build_fulltext_index()
        timer.stop()
        self.assertEqual(observed, [False, False, False, True, None])
        self.assertEqual(len(calls), 2)
        self.assertNotIn(get_ident(), calls)
        self.assertIsNone(window.index_dialog)
        self.assertFalse(window._library_busy())
        self.assertIn("停止", self.information.call_args.args[1])
        self.assertEqual(self.db.get_fulltext(first).strip(), "First")
        self.assertIsNone(self.db.get_fulltext(second))
        self.assertIsNone(self.db.get_fulltext(third))
        self.question.assert_called_once()
        window._build_fulltext_index()
        self.assertEqual(self.db.get_fulltext_stats()["indexed"], 3)

    def test_does_not_overwrite_concurrent_index_or_changed_attachment(self):
        changed = self.pdf("changed.pdf", "Old")
        replaced = self.pdf("replaced.pdf", "Original")
        indexed = self.pdf("indexed.pdf", "Text")

        def concurrent_edit(*args):
            self.db.upsert_pdf_file("changed.pdf", "new", 1, 1, "success")
            (self.root / "replaced.pdf").write_bytes((self.root / "indexed.pdf").read_bytes())
            self.db.save_fulltext(indexed, "Other process")
            return QMessageBox.Yes

        self.question.side_effect = concurrent_edit
        self.dialog().run()
        self.assertIsNone(self.db.get_fulltext(changed))
        self.assertIsNone(self.db.get_fulltext(replaced))
        self.assertEqual(self.db.get_fulltext(indexed), "Other process")
        self.assertIn("失败 3", self.warning.call_args.args[2])

    def test_database_changed_between_preview_and_confirmation(self):
        self.pdf("same.pdf", "Text")
        old_path = self.db.db_path
        other = Database(str(self.root / "other.db"))

        def switch(*args):
            self.db.db_path = other.db_path
            return QMessageBox.Yes

        self.question.side_effect = switch
        self.dialog().run()
        self.assertIn("文献库已切换", self.warning.call_args.args[2])
        self.assertEqual(other.get_fulltext_stats()["indexed"], 0)
        self.assertEqual(Database(old_path).get_fulltext_stats()["indexed"], 0)

    def test_write_failure_only_rolls_back_incomplete_record(self):
        first = self.pdf("first.pdf", "First")
        second = self.pdf("second.pdf", "Second")
        with self.db.connection() as conn:
            conn.execute(f"""CREATE TRIGGER fail_write AFTER INSERT ON pdf_fulltext
                             WHEN NEW.pdf_file_id = {second}
                             BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        self.dialog().run()
        self.assertEqual(self.db.get_fulltext(first).strip(), "First")
        self.assertIsNone(self.db.get_fulltext(second))
        self.assertIn("write failed", self.warning.call_args.args[2])
        self.information.assert_not_called()

    def test_preparation_failure_does_not_prompt_or_claim_completion(self):
        with patch.object(self.db, "get_unindexed_pdfs", side_effect=OSError("not readable")):
            self.dialog().run()
        self.assertIn("not readable", self.warning.call_args.args[2])
        self.question.assert_not_called()
        self.information.assert_not_called()
