"""Exercise the actual table models, including Qt's persistent selection on sort."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelectionModel, QModelIndex, QPersistentModelIndex, Qt
from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.main_window import MainWindow
from ui.patent_table_model import PatentTableModel
from ui.software_table_model import SoftwareTableModel
from ui.table_model import PaperTableModel


def column(model, number):
    return [model.index(i, number).data() for i in range(model.rowCount())]


class TableModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_rows_match_headers_and_accessors_after_sort(self):
        for cls, fields, getter in (
            (PaperTableModel, ('title', 'authors', 'year', 'venue', 'file_name',
                               'parse_status', 'confidence', 'doi', 'bibtex_key', 'tag_text',
                               'author_rank', 'corresponding', 'publication_type', 'impact_factor'), 'get_selected_papers'),
            (PatentTableModel, ('title', 'patent_type', 'patent_number', 'inventors',
                                'application_date', 'grant_date', 'patentee', 'grant_number', 'tag_text'), 'get_selected_patents'),
            (SoftwareTableModel, ('software_name', 'registration_number', 'version', 'copyright_holder',
                                  'development_date', 'rights_scope', 'tag_text'), 'get_selected_softwares'),
        ):
            with self.subTest(cls=cls):
                model = cls()
                self.assertIn('恢复', model.headerData(0, Qt.Horizontal, Qt.ToolTipRole))
                self.assertEqual(model.columnCount(), len(fields) + 1)
                for col, field in enumerate(fields, 1):
                    self.assertTrue(model.headerData(col, Qt.Horizontal))
                    records = [{field: '2024'}, {field: '2023'}]
                    if field == "publication_type":
                        records = [{field: "journal"}, {field: "conference"}]
                    model.update_data(records)
                    model.sort(col)
                    self.assertEqual(column(model, 0), ['1', '2'])
                    self.assertEqual(getattr(model, getter)([0, -1, 3, 1]), records[::-1])
                    if field == 'publication_type':
                        self.assertEqual(column(model, col), ['会议论文', '期刊论文'])
                        self.assertEqual(records[0][field], 'journal')
                    else:
                        expected = ['2023.0', '2024.0'] if field in ('confidence', 'impact_factor') else ['2023', '2024']
                        self.assertEqual(column(model, col), expected)
                        self.assertEqual(records[0][field], '2024')
                model.sort(0, Qt.DescendingOrder)
                self.assertTrue(model.is_manual_order())
                self.assertEqual(getattr(model, getter)([0, 1]), records)

    def test_sort_persists_through_empty_and_filtered_results(self):
        model = PaperTableModel()
        model.sort(1)
        self.assertFalse(model.is_manual_order())
        records = [{'id': i, 'title': title} for i, title in enumerate(('Z', 'alpha', 'Alpha', '', None))]
        model.update_data(records)
        self.assertEqual([x['id'] for x in model._data], [1, 2, 0, 3, 4])
        model.sort(1, Qt.DescendingOrder)
        model.update_data([])
        model.update_data(records[1:])
        self.assertEqual([x['id'] for x in model._data], [1, 2, 3, 4])
        model.update_data(records)
        self.assertEqual(column(model, 1), ['Z', 'alpha', 'Alpha', '', ''])
        model.sort(-1)
        self.assertTrue(model.is_manual_order())
        self.assertEqual(model._data, records)

    def test_numeric_scores_are_not_sorted_as_text_and_null_is_not_zero(self):
        model = PaperTableModel([{'confidence': score} for score in (None, 10, '2.5', 100, 0, 'N/A', 'nan')])
        model.sort(7)
        self.assertEqual(column(model, 7), ['0.0', '2.5', '10.0', '100.0', '', '', ''])
        model.sort(7, Qt.DescendingOrder)
        self.assertEqual(column(model, 7), ['100.0', '10.0', '2.5', '0.0', '', '', ''])
        for cls in PaperTableModel, PatentTableModel, SoftwareTableModel:
            null = cls([{'confidence': None}])
            for col in range(null.columnCount()):
                self.assertIsNone(null.index(0, col).data(Qt.BackgroundRole))

    def test_mixed_dates_years_and_version_numbers(self):
        model = PatentTableModel([{'grant_date': d} for d in ('2024-10-01', '2024年8月3日', None)])
        model.sort(6)
        self.assertEqual(column(model, 6), ['2024年8月3日', '2024-10-01', ''])
        software = SoftwareTableModel([{'version': 'V1.10', 'title': 'A'},
                                       {'version': 'v1.9', 'software_name': 'X', 'title': 'Y'}])
        software.sort(3)
        self.assertEqual(column(software, 1), ['X', 'A'])
        paper = PaperTableModel([{'year': year} for year in ('待出版', 2024, '1999')])
        paper.sort(3, Qt.DescendingOrder)
        self.assertEqual(column(paper, 3), ['2024', '1999', '待出版'])

    def test_display_uses_labels_and_handles_stale_indexes(self):
        model = PaperTableModel([{'authors': 'A; ; B ; C', 'parse_status': 'needs_review'}])
        self.assertEqual(column(model, 2), ['A; B; C'])
        self.assertEqual(column(model, 6), ['需审核'])
        index = model.index(0, 2)
        self.assertEqual(model.rowCount(index), 0)
        self.assertEqual(model.columnCount(index), 0)
        self.assertFalse(model.flags(QModelIndex()))
        model.update_data([])
        self.assertIsNone(model.data(index))
        self.assertIsNone(model.headerData(-1, Qt.Horizontal))

    def test_sort_preserves_current_editor_and_noncontiguous_multi_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(str(Path(folder) / 'library.db'))
            for title in ('Dog', 'Apple', 'Cat', 'Bee'):
                db.upsert_paper(title=title)
                db.upsert_patent(title=title)
                db.upsert_software(title=title, software_name=title)
            with patch.object(MainWindow, '_load_theme_setting'):
                window = MainWindow(db, db.db_path)
            self.addCleanup(window.deleteLater)
            self.addCleanup(window.close)
            for tab, table, panel, field in (
                (0, window.paper_table_view, window.detail_panel, 'current_paper'),
                (1, window.patent_table_view, window.patent_detail_panel, 'current_patent'),
                (2, window.software_table_view, window.software_detail_panel, 'current_software'),
            ):
                with self.subTest(tab=tab):
                    window.tab_widget.setCurrentIndex(tab)
                    model = table.model()
                    original = column(model, 1)
                    table.selectRow(0)
                    selection = table.selectionModel()
                    selection.select(model.index(2, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
                    persistent = QPersistentModelIndex(model.index(0, 1))
                    editor = panel.title_edit
                    editor.setText('手动修改')
                    for col, order in ((1, Qt.AscendingOrder), (1, Qt.DescendingOrder), (0, Qt.AscendingOrder)):
                        table.sortByColumn(col, order)
                        self.assertEqual(persistent.data(), original[0])
                        self.assertEqual(selection.currentIndex().row(), persistent.row())
                        self.assertEqual(getattr(panel, field)['title'], original[0])
                        self.assertEqual(editor.toPlainText() if tab == 2 else editor.text(), '手动修改')
                        self.assertCountEqual([idx.data() for idx in selection.selectedRows(1)], original[::2])
                        if tab == 0:
                            self.assertCountEqual([row['title'] for row in panel.selected_papers], original[::2])
                    self.assertEqual(column(model, 1), original)
