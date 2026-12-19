"""在真实 SQLite 和 Qt 模型上检查查询次数、排序和编辑对象。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from db.database import Database
from ui.main_window import MainWindow


class ListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = db = Database(str(Path(folder.name) / "active.db"))
        for title in ("One", "Two", "Three", "Four"):
            key = db.upsert_paper(title=title, year=2025, bibtex_key="ref" + title)
            db.upsert_patent(title=title, grant_date="2025-03-01")
            db.upsert_software(title=title, development_date="2025年")
            if key in (1, 3):
                for setter in (db.set_paper_tags, db.set_patent_tags, db.set_software_tags):
                    setter(key, ["demo"])
        db.link_paper_pdf(2, db.upsert_pdf_file("data/hello.pdf", "test", 1, 1))
        with db.connection() as conn:
            for table in ("papers", "patents", "softwares"):
                conn.execute(f"UPDATE {table} SET updated_at=1")
        with patch.object(MainWindow, "_load_theme_setting"):
            self.w = MainWindow(db, db.db_path)
        self.views = self.w.paper_table_view, self.w.patent_table_view, self.w.software_table_view
        self.addCleanup(self.w.deleteLater)
        self.addCleanup(self.w.close)
        self.addCleanup(self.w.hide)

    def test_filtering_does_not_reread_the_library(self):
        w = self.w
        for tab, view in enumerate(self.views):
            w.tab_widget.setCurrentIndex(tab)
            with patch.object(self.db, "get_connection", wraps=self.db.get_connection) as get:
                w.tag_filter.setCurrentText("demo")
                w.year_filter.setCurrentText("2025")
                for key in ("t", "th", "thr", "thre", "THREE"):
                    w.search_edit.setText(key)
                    self.assertEqual([i["id"] for i in view.model()._data], [3])
                w.search_edit.clear()
                self.assertEqual(view.model().rowCount(), 2)
                get.assert_not_called()

    def test_paper_search_by_file_or_bibtex_key(self):
        for text, expected in (("hello.PDF", [2]), ("REFFOUR", [4]), ("oneRef", [])):
            self.w.search_edit.setText(text)
            self.assertEqual([p["id"] for p in self.w.paper_model._data], expected)

    def test_changes_by_other_connection_invalidate_cached_results(self):
        w = self.w
        w.search_edit.setText("Edited")
        with self.db.connection() as other:
            other.execute("PRAGMA journal_mode=WAL")
            w.refresh_table()
            other.execute("UPDATE papers SET title='Edited elsewhere' WHERE id=1")
            other.commit()
            w.search_edit.setText("elsewhere")
            self.assertEqual([p["id"] for p in w.paper_model._data], [1])
        self.db.set_paper_tags(2, ["new"])
        w.search_edit.clear()
        w.tag_filter.setCurrentText("new")
        self.assertEqual([p["id"] for p in w.paper_model._data], [2])

    def test_sort_then_move_and_reload_preserves_hidden_positions(self):
        w = self.w
        for tab, view in enumerate(self.views):
            with self.subTest(tab=tab):
                w.tab_widget.setCurrentIndex(tab)
                w.tag_filter.setCurrentText("demo")
                view.sortByColumn(1, Qt.AscendingOrder)
                view.selectRow(1)
                w._move_item_up()
                self.assertIn("序号", w.statusBar().currentMessage())
                view.sortByColumn(0, Qt.AscendingOrder)
                w._move_item_up()
                self.assertEqual([i["id"] for i in view.model()._data], [3, 1])
                self.assertEqual(view.selectionModel().selectedRows()[0].row(), 0)
                w.tag_filter.setCurrentIndex(0)
                self.assertEqual([i["id"] for i in view.model()._data], [3, 2, 1, 4])
                view.selectRow(2)
                w._move_item_down()
                w._refresh_list(tab)
                self.assertEqual([i["id"] for i in view.model()._data], [3, 2, 4, 1])

    def test_unsaved_edits_survive_hidden_row_filters_and_movement(self):
        w = self.w
        for tab, view in enumerate(self.views):
            w.tab_widget.setCurrentIndex(tab)
            view.selectRow(1)
            panel = w.stacked_detail.widget(tab)
            panel.tag_edit.setText("draft")
            w.tag_filter.setCurrentText("demo")
            self.assertEqual(w.tag_filter.currentIndex(), 0)
            w.search_edit.setText("missing")
            self.assertEqual(w.search_edit.text(), "")
            self.assertEqual(view.model().rowCount(), 4)
            self.assertEqual(w._editor(tab)[1]["id"], 2)
            w._move_item_down()
            self.assertEqual(panel.tag_edit.text(), "draft")
            self.assertEqual(w._editor(tab)[1]["id"], 2)
            w._save_current_detail()
            w.tag_filter.setCurrentText("draft")
            self.assertEqual([r["id"] for r in view.model()._data], [2])

    def test_edit_survives_tag_change_or_file_rename_outside_the_filter(self):
        w = self.w
        w.tag_filter.setCurrentText("demo")
        w.paper_table_view.selectRow(0)
        panel = w.detail_panel
        panel.title_edit.setText("草稿")
        self.db.set_paper_tags(1, [])
        w._refresh_paper_tags()
        self.assertEqual(w.tag_filter.currentIndex(), 0)
        self.assertEqual(panel.title_edit.text(), "草稿")
        self.assertEqual(panel.tag_edit.text(), "")
        w._save_current_detail()
        self.assertEqual(self.db.get_paper_by_id(1)["title"], "草稿")

        w.search_edit.setText("hello.pdf")
        w.paper_table_view.selectRow(0)
        panel.title_edit.setText("另一个草稿")
        self.db.update_pdf_path("data/hello.pdf", "data/new.pdf", "new.pdf")
        w.refresh_table()
        self.assertEqual(w.search_edit.text(), "")
        self.assertEqual(panel.title_edit.text(), "另一个草稿")
        self.assertEqual(panel.filepath_label.text(), "data/new.pdf")
        self.assertEqual(panel.current_paper["file_name"], "new.pdf")

    def test_cancel_row_change_restores_action_target(self):
        w = self.w
        for tab, view in enumerate(self.views):
            w.tab_widget.setCurrentIndex(tab)
            view.selectRow(1)
            panel = w.stacked_detail.widget(tab)
            panel.tag_edit.setText("draft")
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
                view.selectRow(2)
                self.app.processEvents()
            self.assertEqual(view.currentIndex().row(), 1)
            self.assertEqual([i.row() for i in view.selectionModel().selectedRows()], [1])
            self.assertEqual(panel.tag_edit.text(), "draft")
            self.assertEqual(w._editor(tab)[1]["id"], 2)
            if tab == 0:
                self.assertEqual([p["id"] for p in panel.selected_papers], [2])
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Discard):
                view.selectRow(2)
            self.assertEqual(w._editor(tab)[1]["id"], 3)
            self.assertNotEqual(panel.tag_edit.text(), "draft")

    def test_text_shortcuts_and_cancelled_switch_or_close_keep_edits(self):
        w = self.w
        w.show()
        w.activateWindow()
        self.app.processEvents()
        w.paper_table_view.selectRow(1)
        field = w.detail_panel.title_edit
        field.setText("未保存")
        field.setFocus()
        field.selectAll()
        QTest.keyClick(field, Qt.Key_C, Qt.ControlModifier)
        self.assertEqual(self.app.clipboard().text(), "未保存")
        QTest.keyClick(field, Qt.Key_Up, Qt.ControlModifier)
        self.assertEqual(w.paper_model._data[1]["id"], 2)
        other = Database(str(Path(self.db.db_path).with_name("other.db")))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            w._switch_database(other.db_path)
            self.assertIs(w.db, self.db)
            self.assertFalse(w.close())
        self.assertEqual(field.text(), "未保存")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Discard):
            self.assertTrue(w.close())
