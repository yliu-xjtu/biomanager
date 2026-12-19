"""通过主窗口验证筛选、选区、快捷键和批量操作使用同一批成果。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from core.bibtex import export_gbt7714
from core.export import export_patents_gbt7714, export_softwares_gbt7714
from db.database import Database
from ui.batch_tags import BatchTagsDialog
from ui.main_window import MainWindow


class LibraryWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root)))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel))
        self.db = db = Database(str(self.root / "test.db"))
        for i, name in enumerate(("Alpha", "Beta", "Gamma"), start=1):
            year = 2022 + i
            db.upsert_paper(title=name, year=year, venue="Journal", authors="Lin Li" if i != 1 else "")
            db.upsert_patent(title=name, grant_date=f"{year}年", inventors="李甲" if i != 2 else "")
            db.upsert_software(software_name=name, development_date=f"{year}-01-01",
                               registration_number=f"SR{i}" if i != 3 else "")
            for setter in (db.set_paper_tags, db.set_patent_tags, db.set_software_tags):
                setter(i, ["课题"] if i != 2 else [])
        self.w = MainWindow(db, db.db_path)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.w.deleteLater)
        self.addCleanup(self.w.close)
        self.addCleanup(self.w.hide)
        self.w.show()
        self.w.activateWindow()
        self.app.processEvents()

    def table(self, tab):
        self.w.tab_widget.setCurrentIndex(tab)
        table = self.w.tables[tab]
        table.sortByColumn(1, Qt.AscendingOrder)
        table.setFocus()
        self.app.processEvents()
        return table

    @staticmethod
    def selected(table):
        return {table.model()._data[index.row()]["id"] for index in table.selectionModel().selectedRows()}

    @staticmethod
    def select(table, first, *others):
        selection = table.selectionModel()
        selection.setCurrentIndex(table.model().index(first, 0),
                                  QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        for row in others:
            selection.select(table.model().index(row, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)

    def test_each_tab_has_its_own_combined_filters_and_reset(self):
        w = self.w
        configs = [
            ("Journal Alpha", "课题", "2023", "缺作者"),
            ("Beta", None, "2024", "缺发明人"),
            ("Gamma", "课题", "2025", "缺登记号"),
        ]
        for tab, (text, tag, year, status) in enumerate(configs):
            table = self.table(tab)
            self.assertFalse(w.btn_reset.isEnabled())
            w.search_edit.setText(text)
            if tag:
                w.tag_filter.setCurrentText(tag)
            w.year_filter.setCurrentText(year)
            w.state_filter.setCurrentText(status)
            self.assertEqual([r["id"] for r in table.model()._data], [tab + 1])
        for tab in (1, 0, 2):
            table = self.table(tab)
            self.assertEqual(w._filter_values(), configs[tab])
            self.assertEqual([r["id"] for r in table.model()._data], [tab + 1])
            self.assertTrue(w.btn_reset.isEnabled())
            if tab == 1:
                QTest.keyClick(table, Qt.Key_R, Qt.ControlModifier | Qt.ShiftModifier)
            else:
                w.btn_reset.click()
            self.assertEqual(table.model().rowCount(), 3)
            self.assertFalse(w.btn_reset.isEnabled())
        self.assertEqual(self.table(1).model().rowCount(), 3)

    def test_filter_retains_only_visible_selection_and_reload_clears_all(self):
        w = self.w
        for tab in range(3):
            table = self.table(tab)
            table.selectAll()
            self.assertTrue(w.btn_tags.isEnabled())
            w.state_filter.setCurrentText("未标标签")
            self.assertEqual([r["id"] for r in table.model()._data], [2])
            self.assertEqual(self.selected(table), {2})
            self.assertTrue(w.btn_tags.isEnabled())
            w.search_edit.setText("No record matches this")
            self.assertFalse(self.selected(table))
            self.assertFalse(w.btn_tags.isEnabled())
            self.assertFalse(w.btn_preview.isEnabled())
            w.search_edit.clear()
            self.assertFalse(self.selected(table))
            self.select(table, 0)
        w._reload_library()
        for tab in range(3):
            self.assertIsNone(w._editor(tab)[1])
        for tab in range(3):
            table = self.table(tab)
            self.assertFalse(self.selected(table))
            self.assertEqual(table.model().rowCount(), 3)

    def test_refresh_and_switch_tabs_keep_selected_ids_and_unsaved_draft(self):
        w = self.w
        table = self.table(0)
        self.select(table, 1, 2)
        panel = w.detail_panel
        panel.title_edit.setText("未保存标题")
        panel.ocr_result.setPlainText("识别原文")
        self.db.upsert_paper(title="Aardvark")
        w.refresh_table()
        self.assertEqual(self.selected(table), {2, 3})
        self.assertEqual(table.currentIndex().row(), 2)
        w.state_filter.setCurrentText("缺作者")
        self.assertEqual(w.state_filter.currentIndex(), 0)
        self.table(1)
        w.refresh_table()
        self.table(0)
        self.assertEqual(self.selected(table), {2, 3})
        self.assertEqual({r["id"] for r in panel.selected_papers}, {2, 3})
        self.assertEqual(panel.current_paper["id"], 2)
        self.assertEqual(panel.title_edit.text(), "未保存标题")
        self.assertEqual(panel.ocr_result.toPlainText(), "识别原文")
        self.assertEqual(self.db.get_paper_by_id(2)["title"], "Beta")
        with patch("ui.batch_tags.BatchTagsDialog") as tags:
            w.btn_tags.click()
            tags.assert_not_called()

    def test_attachment_and_missing_year_filters_work_with_secondary_filename(self):
        w = self.w
        for paper_id, name in ((1, "main.pdf"), (1, "appendix.pdf"), (3, "single.pdf")):
            self.db.link_paper_pdf(paper_id, self.db.upsert_pdf_file(name, name, 1, 1))
        undated = self.db.upsert_paper(title="Undated")
        w.refresh_table()
        w.state_filter.setCurrentText("多份附件")
        self.assertEqual([r["id"] for r in w.paper_model._data], [1])
        w.search_edit.setText("appendix 课题")
        self.assertEqual([r["id"] for r in w.paper_model._data], [1])
        w.state_filter.setCurrentText("未关联附件")
        self.assertEqual(w.paper_model.rowCount(), 0)
        w.search_edit.clear()
        self.assertEqual({r["id"] for r in w.paper_model._data}, {2, undated})
        w.state_filter.setCurrentText("年份未填")
        self.assertEqual([r["id"] for r in w.paper_model._data], [undated])

    def test_filter_respects_manual_ocr_drafts_and_automatic_text_can_be_left(self):
        w = self.w
        self.table(0).selectRow(0)
        field = w.detail_panel.ocr_result
        field.setPlainText("自动提取的原文")
        field.insertPlainText("人工修正")
        w.search_edit.setText("Beta")
        self.assertEqual(w.search_edit.text(), "")
        self.assertIn("人工修正", field.toPlainText())
        self.assertIn("OCR", w.statusBar().currentMessage())
        field.setPlainText("自动提取的原文")
        w.search_edit.setText("Beta")
        self.assertEqual([r["title"] for r in w.paper_model._data], ["Beta"])

    def test_copy_titles_and_citations_in_view_order_not_click_order(self):
        clipboard = self.app.clipboard()
        self.addCleanup(clipboard.clear)
        for tab, render in enumerate((export_gbt7714, export_patents_gbt7714, export_softwares_gbt7714)):
            table = self.table(tab)
            self.select(table, 2, 0)
            QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier | Qt.ShiftModifier)
            self.assertEqual(clipboard.text(), "Alpha\nGamma")
            QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier)
            expected = render([table.model()._data[i] for i in (0, 2)])
            self.assertEqual(clipboard.text(), expected)
            table.clearSelection()
            QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier)
            self.assertEqual(clipboard.text(), expected)

    def test_batch_tag_save_updates_detail_filters_and_only_visible_records(self):
        def add(dialog):
            dialog.new_tags.setText("汇报")
            dialog.save.click()

        w = self.w
        for tab, kind in enumerate(("paper", "patent", "software")):
            with self.subTest(kind=kind):
                table = self.table(tab)
                w.tag_filter.setCurrentText("课题")
                table.selectRow(0)
                table.selectAll()
                with patch.object(BatchTagsDialog, "exec", add):
                    w.btn_tags.click()
                self.assertEqual(self.db.tag_members(kind)["汇报"], {1, 3})
                panel = w._editor(tab)[0]
                self.assertIn("汇报", panel.tag_edit.text())
                self.assertEqual(panel._form(), panel._baseline)
                self.assertEqual(self.selected(table), {1, 3})
                self.assertGreater(w.tag_filter.findText("汇报"), 0)

    def test_space_only_previews_the_focused_table_and_preserves_selection(self):
        table = self.table(1)
        self.select(table, 2)
        with patch("ui.quick_preview.QuickPreviewDialog") as preview:
            QTest.keyClick(table, Qt.Key_Space)
            preview.assert_called_once_with(self.w, self.db, 1, table.model()._data, 2)
            preview.return_value.exec.assert_called_once()
            self.assertEqual(self.selected(table), {3})
            self.w.search_edit.setFocus()
            QTest.keyClick(self.w.search_edit, Qt.Key_Space)
            self.assertEqual(self.w.search_edit.text(), " ")
            preview.assert_called_once()
