"""删除时按确认的记录复核、备份及回滚，保留共享附件和磁盘文件。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from db.backup import restore_backup
from db.database import Database
from ui.main_window import MainWindow


class DeleteTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.db = Database(str(self.root / "test.db"))
        self.ids = [self.db.upsert_paper(title=t) for t in ("Alpha", "Beta", "Gamma")]

    def attach(self, name, owners):
        (self.root / name).write_bytes(b"pdf")
        fid = self.db.upsert_pdf_file(name, name, 3, 1)
        for owner in owners:
            self.db.link_paper_pdf(owner, fid)
        self.db.save_fulltext(fid, name)
        return fid

    def test_only_private_files_removed_and_snapshot_restores_everything(self):
        db = self.db
        a, b, c = self.ids
        db.set_paper_tags(b, ["测试"])
        private = self.attach("private.pdf", [a, b])
        shared = self.attach("shared.pdf", [a, c])
        other = self.attach("unlinked.pdf", [])
        records = db.get_all_papers()
        count, backup = db.delete_items("papers", [r for r in records if r["id"] in (a, b)])
        self.assertEqual(count, 2)
        self.assertEqual([r["id"] for r in db.get_all_papers()], [c])
        self.assertEqual(list(self.root.glob("*_before_delete_*.db")), [backup])
        self.assertIsNone(db.get_fulltext(private))
        self.assertEqual(db.get_fulltext(shared), "shared.pdf")
        self.assertEqual(db.get_fulltext(other), "unlinked.pdf")
        self.assertEqual((self.root / "private.pdf").read_bytes(), b"pdf")
        self.assertEqual(db.get_paper_tags(b), [])
        with db.connection() as conn:
            self.assertEqual(list(conn.execute("PRAGMA foreign_key_check")), [])
        restore_backup(db, backup)
        self.assertEqual(db.get_all_papers(), records)
        self.assertEqual(db.get_fulltext(private), "private.pdf")
        self.assertEqual(db.get_paper_tags(b)[0]["name"], "测试")

    def test_backup_failure_and_write_failure_leave_original_rows_and_attachments(self):
        db = self.db
        fid = self.attach("one.pdf", [self.ids[0]])
        before = db.get_all_papers()
        with patch("db.maintenance.save_backup", side_effect=OSError("disk full")), self.assertRaises(OSError):
            db.delete_items("papers", before)
        self.assertFalse(list(self.root.glob("*_before_delete_*.db")))

        original = db.get_connection

        def reject_final_delete():
            conn = original()
            conn.set_authorizer(lambda action, obj, *_: sqlite3.SQLITE_DENY
                                if action == sqlite3.SQLITE_DELETE and obj == "papers" else sqlite3.SQLITE_OK)
            return conn

        with patch.object(db, "get_connection", reject_final_delete), self.assertRaises(sqlite3.DatabaseError):
            db.delete_items("papers", before)
        self.assertEqual(db.get_all_papers(), before)
        self.assertEqual(db.get_fulltext(fid), "one.pdf")

    def test_selection_changed_or_no_longer_exists(self):
        db = self.db
        stale = db.get_all_papers()
        db.update_paper(self.ids[0], notes="recent edit")
        with self.assertRaises(ValueError):
            db.delete_items("papers", stale)
        fresh = db.get_all_papers()
        db.delete_paper(self.ids[0])
        db.delete_paper(self.ids[0])
        with self.assertRaises(ValueError):
            db.delete_items("papers", fresh)
        self.assertEqual(len(db.get_all_papers()), 2)
        self.assertFalse(list(self.root.glob("*_before_delete_*.db")))

    def test_updates_to_links_during_confirmation_cancel_deletion(self):
        def change():
            self.db.set_paper_tags(self.ids[1], ["新标签"])
            return True

        with self.assertRaises(ValueError):
            self.db.delete_items("papers", self.db.get_all_papers(), confirm=change)
        self.assertEqual(len(self.db.get_all_papers()), 3)
        self.assertFalse(list(self.root.glob("*_before_delete_*.db")))

    def test_certificate_files_shared_by_surviving_records(self):
        for kind in ("patent", "software"):
            create = getattr(self.db, f"upsert_{kind}")
            a, b = create(title="A"), create(title="B")
            with self.db.connection() as conn:
                conn.executemany(f"INSERT INTO {kind}_files(path, sha256, size, mtime) VALUES (?, 'a', 1, 1)",
                                 [("shared",), ("private",)])
                conn.executemany(f"INSERT INTO {kind}_files_link VALUES (?, ?)", [(a, 1), (b, 1), (a, 2)])
            getattr(self.db, f"delete_{kind}")(a)
            with self.db.connection() as conn:
                self.assertEqual(list(conn.execute(f"SELECT path FROM {kind}_files")), [("shared",)])
                self.assertEqual(list(conn.execute(f"SELECT * FROM {kind}_files_link")), [(b, 1)])

    def test_custom_cascade_cannot_delete_unrelated_certificate_data(self):
        pid = self.db.upsert_patent(title="A")
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE user_notes(fid REFERENCES patent_files(id) ON DELETE CASCADE)")
            conn.execute("INSERT INTO patent_files(path, sha256, size, mtime) VALUES ('file', 'a', 1, 1)")
            conn.execute("INSERT INTO patent_files_link VALUES (?, 1)", (pid,))
            conn.execute("INSERT INTO user_notes VALUES (1)")
        with self.assertRaises(ValueError):
            self.db.delete_patent(pid)
        self.assertIsNotNone(self.db.get_patent_by_id(pid))
        with self.db.connection() as conn:
            self.assertEqual(list(conn.execute("SELECT * FROM user_notes")), [(1,)])

    def test_large_selection_does_not_open_one_connection_per_record(self):
        db = self.db
        with db.connection() as conn:
            conn.executemany("INSERT INTO papers(title) VALUES (?)", ((f"Item {i}",) for i in range(1500)))
        rows = db.get_all_papers()
        with patch.object(db, "get_connection", wraps=db.get_connection) as connections:
            count, _ = db.delete_items("papers", rows)
        self.assertEqual(connections.call_count, 2)  # 写事务和备份各一次
        self.assertEqual(count, 1503)
        self.assertEqual(db.get_all_papers(), [])


class DeleteWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.db = Database(str(self.root / "library.db"))
        for name in ("A", "B"):
            self.db.upsert_paper(title=name)
            self.db.upsert_patent(title=name)
            self.db.upsert_software(software_name=name)
        with patch.object(MainWindow, "_load_theme_setting"):
            self.w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.w.deleteLater)
        self.addCleanup(self.w.close)
        for method in ("critical", "question", "information"):
            mock = patch.object(QMessageBox, method, return_value=QMessageBox.Yes)
            setattr(self, method, mock.start())
            self.addCleanup(mock.stop)

    def test_all_tabs_delete_only_confirmed_selection(self):
        w = self.w
        for i, view in enumerate((w.paper_table_view, w.patent_table_view, w.software_table_view)):
            w.tab_widget.setCurrentIndex(i)
            view.selectRow(0)
            view.selectAll()
            self.question.return_value = QMessageBox.NoButton
            w._delete_selected_items()
            self.assertEqual(view.model().rowCount(), 2)
            self.assertIn("未保存", self.question.call_args.args[2])
            self.assertIn("整库备份", self.question.call_args.args[2])
            self.question.return_value = QMessageBox.Yes
            w._delete_selected_items()
            self.assertEqual(view.model().rowCount(), 0)
            self.assertIn("_before_delete_", w.statusBar().currentMessage())
        self.critical.assert_not_called()
        self.assertEqual(len(list(self.root.glob("*_before_delete_*.db"))), 3)

    def test_changing_selection_at_confirmation_cannot_redirect_delete(self):
        w = self.w
        w.paper_table_view.selectRow(0)
        self.question.side_effect = lambda *_: w.paper_table_view.selectRow(1) or QMessageBox.Yes
        w._delete_selected_items()
        self.assertEqual(len(self.db.get_all_papers()), 2)
        w.tab_widget.setCurrentIndex(1)
        w.patent_table_view.selectRow(0)
        self.question.side_effect = lambda *_: w.patent_table_view.selectRow(1) or QMessageBox.Yes
        w.patent_detail_panel._delete()
        self.assertEqual(len(self.db.get_all_patents()), 2)
        self.assertEqual(self.critical.call_count, 2)

    def test_certificate_panel_targets_only_current_record_after_save(self):
        w = self.w
        w.tab_widget.setCurrentIndex(2)
        w.software_table_view.selectRow(0)
        panel = w.software_detail_panel
        panel.title_edit.setPlainText("软件名称更新")
        panel._save()
        panel._delete()
        self.assertIn("软件名称更新", self.question.call_args.args[2])
        self.assertEqual(len(self.db.get_all_softwares()), 1)
        self.assertIsNone(panel.current_software)
        self.critical.assert_not_called()

    def test_delete_shortcut_only_targets_focused_table(self):
        w = self.w
        w.show()
        self.app.processEvents()
        w.paper_table_view.selectRow(0)
        w.btn_scan.setFocus()
        QTest.keyClick(w.btn_scan, Qt.Key_Delete)
        self.question.assert_not_called()
        w.paper_table_view.setFocus()
        QTest.keyClick(w.paper_table_view, Qt.Key_Delete)
        self.question.assert_called_once()
        self.assertEqual(len(self.db.get_all_papers()), 1)
