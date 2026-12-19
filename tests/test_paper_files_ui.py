"""从真实窗口打开、搜索、添加和替换同一论文下的不同 PDF。"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from core.scanner import get_file_info
from db.database import Database
from ui.library_maintenance import LibraryMaintenanceDialog
from ui.main_window import FulltextSearchDialog, MainWindow
from ui.paper_files_dialog import PaperFilesDialog


class PaperFilesUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = Database(str(self.root / "测试文献库.db"))
        self.pid = self.db.upsert_paper(title="正文和补充材料")
        self.main = self.pdf("正文.pdf")
        self.extra = self.pdf("Café-补充材料.pdf")
        self.alt = self.pdf("新版附录.pdf", link=False)
        self.window = w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        self.addCleanup(w.hide)
        for name in ("warning", "information", "question", "critical"):
            popup = patch.object(QMessageBox, name)
            setattr(self, name, popup.start())
            self.addCleanup(popup.stop)
        self.choose = patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.alt), ""))
        self.pick = self.choose.start()
        self.addCleanup(self.choose.stop)
        w.paper_table_view.selectRow(0)

    def pdf(self, name, *, link=True):
        path = self.root / name
        with fitz.open() as doc:
            doc.new_page().insert_text((50, 50), "Supplement")
            doc.set_metadata({"title": name})
            doc.save(str(path))
        if link:
            pdf = get_file_info(path)
            pdf["path"] = path.name
            fid = self.db.upsert_pdf_file(**pdf, parse_status="success")
            self.db.link_paper_pdf(self.pid, fid)
            self.db.save_fulltext(fid, "Supplement " + name)
        return path

    def dialog(self, **kwargs):
        dlg = PaperFilesDialog(self.db, self.pid, **kwargs)
        self.addCleanup(dlg.deleteLater)
        return dlg

    def test_manager_receives_full_legacy_sqlite_id(self):
        big_id = 2**40 + self.pid
        with self.db.connection() as conn:
            conn.execute("INSERT INTO papers(id, title) VALUES (?, ?)", (big_id, "旧库条目"))
        w = self.window
        w.refresh_table()
        w.paper_table_view.selectRow(next(i for i, row in enumerate(w.paper_model._data) if row["id"] == big_id))
        received = []

        def inspect(dialog):
            received.append(dialog.snapshot.paper_id)
            return dialog.result()

        with patch.object(PaperFilesDialog, "exec", inspect):
            w.detail_panel.files_button.click()
        self.assertEqual(received, [big_id])

    def test_search_secondary_attachment_and_open_file_or_directory(self):
        w = self.window
        w.search_edit.setText("Cafe\u0301-补充")
        self.assertEqual(w.paper_model.rowCount(), 1)
        cell = w.paper_model.index(0, 5)
        self.assertIn("2 份", cell.data())
        self.assertIn(self.extra.name, cell.data(Qt.ToolTipRole))
        dlg = self.dialog(keyword=w.search_edit.text())
        self.assertEqual(dlg._selected().path, self.extra.name)
        self.assertEqual(dlg.table.item(1, 3).text(), "已建立")
        with patch("ui.paper_files_dialog.open_local_path") as opened:
            dlg.table.doubleClicked.emit(dlg.table.model().index(1, 0))
            self.assertEqual(opened.call_args.args[1], self.extra)
            dlg.folder_button.click()
            self.assertTrue(opened.call_args.kwargs["containing_folder"])

    def test_file_manager_reuses_search_terms_and_prioritizes_explicit_path(self):
        w = self.window
        self.db.set_paper_tags(self.pid, ["汇报"])
        w.refresh_table()
        w.search_edit.setText('汇报 ＰＤＦ “Cafe\u0301–补充”')
        self.assertEqual(w.paper_model.rowCount(), 1)
        chosen = []

        def inspect(dialog):
            chosen.append(dialog._selected().path)
            dialog._load(keyword=w.search_edit.text(), selected_path=self.main.name)
            chosen.append(dialog._selected().path)
            return dialog.result()

        with patch.object(PaperFilesDialog, "exec", inspect):
            w._manage_paper_files(self.pid)
        self.assertEqual(chosen, [self.extra.name, self.main.name])

    def test_tied_keyword_prefers_available_file_but_specific_missing_match_can_be_relocated(self):
        self.main.unlink()
        self.assertEqual(self.dialog(keyword="pdf")._selected().path, self.extra.name)
        self.assertEqual(self.dialog(keyword="正文 pdf")._selected().path, self.main.name)

    def test_add_while_editing_preserves_form_and_disallows_duplicate(self):
        panel = self.window.detail_panel
        panel.title_edit.setText("尚未保存的论文名")
        panel.ocr_result.setPlainText("正文的 OCR 草稿")

        def add(dialog):
            dialog.add_button.click()
            self.assertTrue(dialog.changed)
            self.assertEqual(dialog._selected().path, self.alt.name)
            dialog.add_button.click()
            return dialog.result()

        with patch.object(PaperFilesDialog, "exec", add):
            panel.files_button.click()
        self.assertEqual(self.warning.call_count, 1)
        self.assertIn("重复", self.warning.call_args.args[2])
        self.assertEqual(panel.title_edit.text(), "尚未保存的论文名")
        self.assertEqual(panel.ocr_result.toPlainText(), "正文的 OCR 草稿")
        self.assertEqual(self.db.get_paper_by_id(self.pid)["title"], "正文和补充材料")
        self.assertEqual(panel.current_paper["file_count"], 3)
        self.assertIn("3", panel.files_button.text())
        self.assertEqual(self.db.get_all_papers()[0]["file_count"], 3)
        panel.load_paper(None)
        self.assertFalse(panel.files_button.isEnabled())

    def test_replace_only_selected_keeps_original_and_labels_old_fulltext(self):
        dialog = self.dialog()
        dialog.table.selectRow(1)
        self.question.return_value = QMessageBox.No
        dialog.replace_button.click()
        self.assertFalse(dialog.changed)
        self.assertFalse(list(self.root.glob("*before_binding*")))
        self.question.return_value = QMessageBox.Yes
        dialog.replace_button.click()
        self.assertTrue(dialog.changed)
        self.assertIn(self.extra.name, self.question.call_args.args[2])
        self.assertEqual([item.path for item in dialog.snapshot.files], [self.main.name, self.alt.name])
        self.assertTrue(self.extra.exists())
        self.assertEqual(len(list(self.root.glob("*before_binding*"))), 1)
        search = FulltextSearchDialog(self.db, str(self.root))
        self.addCleanup(search.deleteLater)
        search.search_input.setText("Supplement")
        search.search_btn.click()
        results = search.result_table
        titles = {results.item(i, 3).text(): results.item(i, 0).text() for i in range(results.rowCount())}
        self.assertEqual(titles[self.extra.name], "未关联论文")
        self.assertEqual(titles[self.main.name], "正文和补充材料")

    def test_missing_opens_filtered_maintenance_and_preserves_unsaved_data(self):
        self.extra.unlink()
        w = self.window
        w.detail_panel.authors_edit.setText("待保存")
        seen = []

        def choose_missing(dialog):
            dialog.table.selectRow(1)
            self.assertFalse(dialog.open_button.isEnabled())
            dialog.replace_button.click()
            return dialog.result()

        def inspect(dialog):
            seen.append((dialog.tabs.currentIndex(), dialog.search.text(), dialog.dirty_paper))
            self.assertTrue(dialog.worker.wait(3000))
            self.app.processEvents()
            dialog.close()

        with patch.object(PaperFilesDialog, "exec", choose_missing), patch.object(LibraryMaintenanceDialog, "exec", inspect):
            w._manage_paper_files(self.pid)
        self.assertEqual(seen, [(1, self.extra.name, self.pid)])
        self.assertEqual(w.detail_panel.authors_edit.text(), "待保存")
        self.pick.assert_not_called()

    def test_context_menu_adds_to_clicked_record_not_previous_selection(self):
        w = self.window
        other = self.db.upsert_paper(title="未绑定的另一篇")
        w.refresh_table()
        table = w.paper_table_view
        index = next(i for i, row in enumerate(w.paper_model._data) if row["id"] == other)
        table.selectRow(1 - index)

        class Menu(QMenu):
            def exec(self, pos):
                next(a for a in self.actions() if a.text() == "添加 PDF 附件…").trigger()

        with patch("ui.main_window.QMenu", Menu):
            w._show_context_menu(table.visualRect(w.paper_model.index(index, 1)).center(), "paper")
        self.assertEqual(self.db.get_paper_by_pdf_path(self.alt.name)["id"], other)
        self.assertEqual(self.db.get_paper_by_pdf_path(self.main.name)["id"], self.pid)
