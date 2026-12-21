"""用临时文献库核对批量解除、手工恢复，以及下次扫描的边界。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtWidgets import QApplication, QMessageBox

from core.paper_files import (
    apply_binding,
    detach_files,
    list_paper_files,
    prepare_binding,
)
from core.scanner import get_file_info, import_paper
from db.backup import restore_backup, save_backup
from db.database import Database
from ui.paper_files_dialog import PaperFilesDialog


class DetachPDFTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "library.db"))
        self.pid = self.db.upsert_paper(title="正文及其附录")
        self.db.update_paper(self.pid, notes="人工笔记")
        self.db.set_paper_tags(self.pid, ["重要"])
        self.original = self.db.get_paper_by_id(self.pid)
        self.first = self.link("正文.pdf")
        self.last = self.link("附录.pdf")

    def link(self, name, *, copy=None):
        path = self.root / name
        if copy:
            path.write_bytes((self.root / copy).read_bytes())
        else:
            with fitz.open() as doc:
                doc.new_page().insert_text((32, 50), "Example")
                doc.save(str(path))
        info = get_file_info(path)
        info["path"] = name
        fid = self.db.upsert_pdf_file(**info, parse_status="success")
        self.db.link_paper_pdf(self.pid, fid)
        self.db.save_fulltext(fid, name)
        return fid

    def snapshot(self):
        return list_paper_files(self.db, self.pid)

    def test_batch_changes_only_selected_associations_and_keeps_shared_owners(self):
        other = self.db.upsert_paper(title="另一篇")
        self.db.link_paper_pdf(other, self.last)
        remaining = self.link("中间稿.pdf")
        before = self.snapshot()
        backup = detach_files(self.db, before, [self.first, self.last])
        self.assertEqual(list(self.root.glob("*before_detach_*.db")), [backup])
        self.assertEqual(list_paper_files(Database(str(backup)), self.pid).files, before.files)
        self.assertEqual([f.id for f in self.snapshot().files], [remaining])
        self.assertEqual(list_paper_files(self.db, other).files[0].owners, (other,))
        self.assertEqual(self.db.get_paper_by_id(self.pid), self.original)
        paper, = self.db.get_papers_by_tag_name("重要")
        self.assertEqual((paper["file_path"], paper["file_count"]), ("中间稿.pdf", 1))
        self.assertIsNone(self.db.search_fulltext("正文.pdf")[0]["id"])
        self.assertEqual(self.db.search_fulltext("附录.pdf")[0]["id"], other)
        self.assertEqual(len(list(self.root.glob("*.pdf"))), 3)

    def test_unlink_missing_and_last_then_restore_manually_without_reindexing(self):
        (self.root / "附录.pdf").unlink()
        detach_files(self.db, self.snapshot(), [self.first, self.last])
        paper, = self.db.get_all_papers()
        self.assertEqual(paper["file_count"], 0)
        self.assertIsNone(paper["file_path"])
        self.assertEqual(self.db.get_paper_by_id(self.pid), self.original)
        plan = prepare_binding(self.db, self.snapshot(), self.root / "正文.pdf")
        apply_binding(self.db, plan)
        file, = self.snapshot().files
        self.assertEqual(file.id, self.first)
        self.assertEqual(self.db.search_fulltext("正文.pdf")[0]["id"], self.pid)
        self.assertFalse(self.db.is_detached_pdf(file.id, file.path, file.sha256))

    def test_no_reimport_after_detach_or_replacement_until_content_changes(self):
        replacement = self.root / "正式版.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((10, 50), "Published")
            doc.save(str(replacement))
        apply_binding(self.db, prepare_binding(self.db, self.snapshot(), replacement, replace_id=self.first))
        detach_files(self.db, self.snapshot(), [self.last])
        with patch("core.extractor.extract_metadata_from_pdf") as extract:
            for name in ("正文.pdf", "附录.pdf"):
                self.assertIsNone(import_paper(self.db, str(self.root / name), name))
            extract.assert_not_called()
        path = self.root / "正文.pdf"
        path.write_bytes(replacement.read_bytes())
        self.assertEqual(import_paper(self.db, str(path), path.name), self.pid)
        self.assertIsNone(self.db.get_fulltext(self.first))
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT pdf_file_id FROM detached_pdfs").fetchall(), [(self.last,)])

    def test_identical_copy_stays_detached_on_scan_but_can_be_readded(self):
        extra = self.link("副本.pdf", copy="正文.pdf")
        detach_files(self.db, self.snapshot(), [extra])
        path = self.root / "副本.pdf"
        self.assertIsNone(import_paper(self.db, str(path), path.name))
        self.assertEqual(len(self.snapshot().files), 2)
        apply_binding(self.db, prepare_binding(self.db, self.snapshot(), path))
        self.assertEqual([f.id for f in self.snapshot().files], [self.first, self.last, extra])

    def test_legacy_library_upgrade_and_sql_backup_preserve_skip_rule(self):
        with self.db.connection() as conn:
            conn.execute("DROP TABLE detached_pdfs")
        self.db = Database(self.db.db_path)
        detach_files(self.db, self.snapshot(), [self.first])
        target = self.root / "export.sql"
        save_backup(self.db, target)
        apply_binding(self.db, prepare_binding(self.db, self.snapshot(), self.root / "正文.pdf"))
        restore_backup(self.db, target)
        self.assertIsNone(import_paper(self.db, str(self.root / "正文.pdf"), "正文.pdf"))
        self.assertEqual([f.id for f in self.snapshot().files], [self.last])

    def test_bad_selection_stale_state_and_failed_backup_have_no_effect(self):
        before = self.snapshot()
        for selection in ([], [self.first, self.first], [self.last, -1]):
            with self.assertRaises(ValueError):
                detach_files(self.db, before, selection)
        with patch("core.paper_files.safety_backup", side_effect=OSError), self.assertRaises(OSError):
            detach_files(self.db, before, [self.first])
        self.assertEqual(self.snapshot(), before)
        self.db.update_paper(self.pid, title="更新后的题名")
        with self.assertRaisesRegex(ValueError, "变更"):
            detach_files(self.db, before, [self.first, self.last])
        self.assertEqual(self.snapshot().files, before.files)
        self.assertFalse(list(self.root.glob("*before_detach_*.db")))

    def test_failure_on_second_pdf_rolls_back_both(self):
        with self.db.connection() as conn:
            conn.execute("CREATE UNIQUE INDEX single_detach ON detached_pdfs ((1))")
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            detach_files(self.db, before, [self.first, self.last])
        self.assertEqual(self.snapshot(), before)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM detached_pdfs").fetchone()[0], 0)

    def test_dialog_multiselect_cancel_and_confirm(self):
        dialog = PaperFilesDialog(self.db, self.pid)
        self.addCleanup(dialog.deleteLater)
        dialog.table.selectAll()
        self.assertTrue(dialog.detach_button.isEnabled())
        self.assertFalse(dialog.open_button.isEnabled())
        self.assertFalse(dialog.replace_button.isEnabled())
        with patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]) as ask:
            dialog.detach_button.click()
            self.assertFalse(dialog.changed)
            self.assertEqual(dialog.table.rowCount(), 2)
            self.assertIn("正文.pdf", ask.call_args.args[2])
            self.assertIn("附录.pdf", ask.call_args.args[2])
            dialog.detach_button.click()
        self.assertTrue(dialog.changed)
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertFalse(dialog.detach_button.isEnabled())
        self.assertTrue(dialog.add_button.isEnabled())
        self.assertIn("已解除", dialog.note.text())

    def test_remove_first_pdf_refreshes_detail_preserving_edits_but_clears_old_ocr(self):
        from ui.main_window import MainWindow

        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.hide)
        window.paper_table_view.selectRow(0)
        panel = window.detail_panel
        panel.title_edit.setText("待保存")
        panel.ocr_result.setPlainText("首份附件中的信息")

        def remove_first(dialog):
            dialog.table.selectRow(0)
            dialog.detach_button.click()
            return dialog.result()

        with patch.object(PaperFilesDialog, "exec", remove_first), patch.object(
            QMessageBox, "question", return_value=QMessageBox.Yes
        ):
            panel.files_button.click()
        self.assertEqual(panel.current_paper["file_count"], 1)
        self.assertEqual(panel.current_paper["file_path"], "附录.pdf")
        self.assertEqual(panel.title_edit.text(), "待保存")
        self.assertEqual(panel.ocr_result.toPlainText(), "")
