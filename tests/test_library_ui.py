from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from db.backup import save_backup
from db.database import Database
from startup_dialog import StartupDialog
from ui.main_window import MainWindow


class LibraryWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.make_library("literature.db", "A")
        self.window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        for call in ["information", "critical", "warning", "question"]:
            patcher = patch.object(QMessageBox, call)
            setattr(self, call, patcher.start())
            self.addCleanup(patcher.stop)
        config = patch("startup_dialog.save_last_db_path")
        self.save_config = config.start()
        self.addCleanup(config.stop)

    def make_library(self, name, text):
        db = Database(str(self.root / name))
        db.upsert_paper(title=text)
        db.upsert_patent(title=text)
        db.upsert_software(software_name=text)
        return db

    def test_create_dialog_never_removes_existing_library(self):
        original = Path(self.db.db_path).read_bytes()
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)):
            for reply in (QMessageBox.Cancel, QMessageBox.Retry, QMessageBox.Open):
                self.question.return_value = reply
                dialog = StartupDialog()
                dialog._create_new_db()
                self.assertEqual(dialog.result_path, self.db.db_path if reply == QMessageBox.Open else None)
                self.assertFalse(dialog.is_new_db)
                self.window._new_database()
                self.assertIsNone(self.window.scan_thread)
                self.assertEqual(Path(self.db.db_path).read_bytes(), original)

    def test_switch_and_restore_clear_old_editor_targets_in_all_tabs(self):
        w = self.window
        db2 = self.make_library("other.db", "B")
        backup = self.root / "saved.db"
        save_backup(self.db, backup)
        for idx, view in enumerate([w.paper_table_view, w.patent_table_view, w.software_table_view]):
            w.tab_widget.setCurrentIndex(idx)
            view.selectRow(0)
        w.search_edit.setText("A")
        w._switch_database(db2.db_path)
        self.save_config.assert_called_once_with(db2.db_path)
        self.assertFalse(w.search_edit.text())
        self.assertIsNone(w.detail_panel.current_paper)
        self.assertIsNone(w.patent_detail_panel.current_patent)
        self.assertIsNone(w.software_detail_panel.current_software)
        self.assertFalse(w.detail_panel.selected_papers)
        models = [w.paper_model, w.patent_model, w.software_model]
        self.assertEqual([m._data[0]["title"] for m in models], ["B"] * 3)
        w.software_table_view.selectRow(0)
        self.question.return_value = QMessageBox.Yes
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(backup), "")):
            w._restore_database()
        self.critical.assert_not_called()
        self.assertIsNone(w.software_detail_panel.current_software)
        self.assertEqual([m._data[0]["title"] for m in models], ["A"] * 3)
        old, = self.root.glob("other_before_restore_*.db")
        self.assertEqual(Database(str(old)).get_all_papers()[0]["title"], "B")

    def test_unrelated_sqlite_is_not_modified_or_selected(self):
        path = self.root / "other.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE other(data)")
        expected = path.read_bytes()
        self.window._switch_database(str(path))
        self.critical.assert_called_once()
        self.assertIs(self.window.db, self.db)
        self.assertEqual(path.read_bytes(), expected)
        self.save_config.assert_not_called()

    def test_second_scan_switch_reset_restore_and_close_blocked_during_scan(self):
        entered, release = Event(), Event()

        def scan(directory):
            entered.set()
            release.wait(5)
            return []

        w = self.window
        self.assertTrue(w.btn_scan.isEnabled())
        with patch("core.scanner.scan_directory", side_effect=scan) as run:
            w._refresh_database()
            worker = w.scan_thread
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(w.btn_scan.isEnabled())
                w._refresh_database()
                w._switch_database("other")
                w._rebuild_database()
                w._restore_database()
                self.assertFalse(w.close())
                self.question.assert_not_called()
                self.assertIs(w.scan_thread, worker)
                self.assertIs(w.db, self.db)
            finally:
                release.set()
                self.assertTrue(worker.wait(3000))
            self.app.processEvents()
            run.assert_called_once()
            self.assertIsNone(w.scan_thread)
            self.assertTrue(w.btn_scan.isEnabled())

    def test_stop_finishes_current_file_and_skips_next_one(self):
        entered, release = Event(), Event()
        w = self.window

        def process(db, path, rel_path, *, session=None):
            entered.set()
            release.wait(5)
            return db.upsert_paper(title=rel_path)

        paths = [str(self.root / name) for name in ("one.pdf", "two.pdf")]
        with patch("core.scanner.scan_directory", return_value=paths), \
                patch("core.scanner.import_paper", side_effect=process) as save:
            w._refresh_database()
            worker = w.scan_thread
            try:
                self.assertTrue(entered.wait(3))
                w.btn_stop_scan.click()
                self.assertFalse(w.btn_stop_scan.isEnabled())
            finally:
                release.set()
                self.assertTrue(worker.wait(3000))
            self.app.processEvents()
            save.assert_called_once()
            self.assertIsNone(w.scan_thread)
            self.assertIn("已停止", w.statusBar().currentMessage())
            self.assertEqual({row["title"] for row in self.db.get_all_papers()}, {"A", "one.pdf"})

    def test_binding_and_renaming_paper_cannot_take_a_certificate_path(self):
        w = self.window
        folder = self.root / "sub"
        folder.mkdir()
        old = folder / "old.pdf"
        cert = folder / "other.pdf"
        old.write_bytes(b"paper")
        cert.write_bytes(b"certificate")
        self.db.upsert_patent(title="已有专利", file_path=r"sub\other.pdf")
        self.db.link_paper_pdf(1, self.db.upsert_pdf_file(r"sub\old.pdf", "old", 1, 1))
        w.refresh_table()
        w.paper_table_view.selectRow(0)
        self.question.return_value = QMessageBox.Yes
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(cert), "")):
            w._context_bind_pdf(w.paper_table_view, w.paper_model)
        self.assertIn("证书", self.warning.call_args.args[2])
        cert.unlink()
        with patch.object(QInputDialog, "getText", return_value=("other", True)):
            w._context_rename_pdf(w.paper_table_view, w.paper_model)
        self.assertIn("已登记", self.warning.call_args.args[2])
        self.assertEqual(old.read_bytes(), b"paper")
        self.assertFalse(cert.exists())
        self.assertEqual(self.db.get_all_papers()[0]["file_path"], r"sub\old.pdf")

    def test_file_rename_rolled_back_when_path_update_fails(self):
        path = self.root / "old.pdf"
        path.write_bytes(b"keep")
        fid = self.db.upsert_pdf_file("old.pdf", "sha", 4, 1)
        self.db.link_paper_pdf(1, fid)
        w = self.window
        w.refresh_table()
        w.paper_table_view.selectRow(0)
        with patch.object(QInputDialog, "getText", return_value=("new", True)), \
                patch.object(self.db, "update_pdf_path", side_effect=sqlite3.OperationalError("busy")):
            w._context_rename_pdf(w.paper_table_view, w.paper_model)
        self.assertEqual(path.read_bytes(), b"keep")
        self.assertFalse((self.root / "new.pdf").exists())
        self.critical.assert_called_once()

    def test_fulltext_indexes_readable_unverified_papers_and_literal_keywords(self):
        file = self.root / "index.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((32, 32), "Read this file")
            doc.save(file)
        fid = self.db.upsert_pdf_file(file.name, "sha", file.stat().st_size, 1, "needs_review")
        self.db.link_paper_pdf(1, fid)
        self.question.return_value = QMessageBox.Yes
        self.window._build_fulltext_index()
        self.assertEqual(len(self.db.search_fulltext("read this")), 1)
        self.assertEqual(self.db.search_fulltext("%"), [])
        self.assertEqual(self.db.get_fulltext_stats(), {"total": 1, "indexed": 1})
