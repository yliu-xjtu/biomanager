"""Exercise the search controls and editor signals with a temporary library."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from db.database import Database
from ui.main_window import MainWindow, _move_key


class FilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = db = Database(str(Path(directory.name) / "library.db"))
        for title, year, tag in [
            ("Alpha", 2025, "甲"),
            ("Beta", 2025, "甲"),
            ("Alpha", 2024, "甲"),
            ("Alpha", 2025, "乙"),
        ]:
            paper = db.upsert_paper(title=title, year=year)
            db.set_paper_tags(paper, [tag])
            patent = db.upsert_patent(title=title, grant_date=f"{year}年3月1日",
                                      abstract="专利摘要")
            db.set_patent_tags(patent, [tag])
            software = db.upsert_software(software_name=title, title=title,
                                          development_date=f"{year}-05-06", abstract="软著摘要")
            db.set_software_tags(software, [tag])

        with patch.object(MainWindow, "_load_theme_setting"):
            self.window = MainWindow(db, db.db_path)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)

    def test_search_tag_and_year_intersect_before_and_after_refresh(self):
        w = self.window
        for tab, model, refresh in [
            (0, w.paper_model, w.refresh_table),
            (1, w.patent_model, w.refresh_patents),
            (2, w.software_model, w.refresh_softwares),
        ]:
            with self.subTest(tab=tab):
                w.tab_widget.setCurrentIndex(tab)
                w.year_filter.setCurrentText("2025")
                w.tag_filter.setCurrentText("甲")
                w.search_edit.setText("aLpHa")
                self.assertEqual([item["id"] for item in model._data], [1])
                refresh()
                self.assertEqual([item["id"] for item in model._data], [1])
                w.tag_filter.setCurrentText("乙")
                self.assertEqual([item["id"] for item in model._data], [4])
                w.year_filter.setCurrentText("2024")
                self.assertEqual(model.rowCount(), 0)
                w.year_filter.setCurrentText("2025")
                w.tag_filter.setCurrentText("甲")
                w._clear_search()
                self.assertEqual({item["id"] for item in model._data}, {1, 2})
                w.search_edit.setText("none")
                self.assertEqual(model.rowCount(), 0)

    def test_hidden_rows_are_not_targets_for_batch_edits(self):
        w = self.window
        w.paper_table_view.selectRow(0)
        w.paper_table_view.selectAll()
        self.assertEqual(len(w.detail_panel.selected_papers), 4)
        w.search_edit.setText("no matches")
        self.assertEqual(w.detail_panel.selected_papers, [])
        self.assertIsNone(w.detail_panel.current_paper)

    def test_paper_tag_menu_and_filters_use_the_current_category(self):
        w = self.window
        self.db.set_patent_tags(1, ["专利专用"])
        w.refresh_table()
        self.assertEqual(w.tag_filter.findText("专利专用"), -1)
        w.search_edit.setText("Beta")
        w.paper_table_view.selectRow(0)
        with patch.object(QInputDialog, "getText", return_value=("论文专用", True)):
            w._context_add_tag(w.paper_table_view, w.paper_model)
        self.assertGreater(w.tag_filter.findText("论文专用"), 0)
        self.assertIn("论文专用", w.detail_panel.tag_edit.text())
        self.assertEqual(w.paper_model.rowCount(), 1)
        w.tag_filter.setCurrentText("论文专用")
        w.tab_widget.setCurrentIndex(1)
        self.assertEqual(w.tag_filter.findText("论文专用"), -1)
        self.assertEqual(w.patent_model.rowCount(), 4)

    def test_move_preserves_filtered_rows_and_selected_id(self):
        w = self.window
        w.tag_filter.setCurrentText("甲")
        w.search_edit.setText("Alpha")
        w.paper_table_view.selectRow(1)
        paper_id = w.detail_panel.current_paper["id"]
        w._move_item_up()
        self.assertEqual(w.paper_model.rowCount(), 2)
        self.assertEqual(w.detail_panel.current_paper["id"], paper_id)
        row = w.paper_table_view.selectionModel().selectedRows()[0].row()
        self.assertEqual(w.paper_model.get_paper_at(row)["id"], paper_id)

    def test_move_shortcut_does_not_toggle_selection(self):
        w = self.window
        view = w.paper_table_view
        w.show()
        w.activateWindow()
        view.setFocus()
        self.app.processEvents()
        view.selectRow(1)
        paper_id = w.detail_panel.current_paper["id"]
        try:
            QTest.keySequence(view, QKeySequence(_move_key("Up")))
            self.assertEqual([index.row() for index in view.selectionModel().selectedRows()], [0])
            self.assertEqual(w.paper_model.get_paper_at(0)["id"], paper_id)
        finally:
            # Clear any shortcut modifiers retained by the offscreen platform.
            QTest.keyClick(view, Qt.Key_Escape)

    def test_refresh_revalidates_removed_filters_and_ignores_bad_years(self):
        w = self.window
        w.year_filter.setCurrentText("2024")
        self.db.update_paper(3, year="待出版")
        w.refresh_table()
        self.assertEqual(w.year_filter.currentIndex(), 0)
        self.assertEqual(w.paper_model.rowCount(), 4)

        w.tab_widget.setCurrentIndex(1)
        w.tag_filter.setCurrentText("乙")
        self.db.set_patent_tags(4, ["丙"])
        w.refresh_patents()
        self.assertEqual(w.tag_filter.currentIndex(), 0)
        self.assertGreater(w.tag_filter.findText("丙"), 0)
        self.assertEqual(w.patent_model.rowCount(), 4)

    def test_edit_certificate_updates_filter_options_and_preserves_abstract(self):
        w = self.window
        for tab, view, panel, get_item in [
            (1, w.patent_table_view, w.patent_detail_panel, self.db.get_patent_by_id),
            (2, w.software_table_view, w.software_detail_panel, self.db.get_software_by_id),
        ]:
            with self.subTest(tab=tab):
                w.tab_widget.setCurrentIndex(tab)
                w.search_edit.setText("Beta")
                view.selectRow(0)
                panel.tag_edit.setText("新标签")
                if tab == 1:
                    panel.title_edit.setText("改名")
                    panel.grant_date_edit.setText("2026-03-02")
                else:
                    panel.title_edit.setPlainText("改名")
                    panel.development_date_edit.setText("2026-03-02")
                panel._save()
                item = get_item(2)
                self.assertEqual(item["title"], "改名")
                self.assertTrue(item["abstract"])
                if tab == 2:
                    self.assertEqual(item["software_name"], "改名")
                self.assertGreater(w.tag_filter.findText("新标签"), 0)
                self.assertGreater(w.year_filter.findText("2026"), 0)
                self.assertEqual(view.model().rowCount(), 0)

    def test_partial_software_ocr_updates_visible_name(self):
        panel = self.window.software_detail_panel
        panel.load_software(self.db.get_software_by_id(1))
        panel.title_edit.clear()
        panel.parsed_data = {"software_name": "测试系统", "version": None}
        with patch.object(QMessageBox, "information"):
            panel._apply_ocr_result()
        self.assertEqual(panel.title_edit.toPlainText(), "测试系统")
        panel._save()
        panel.load_software(self.db.get_software_by_id(1))
        self.assertEqual(panel.title_edit.toPlainText(), "测试系统")
