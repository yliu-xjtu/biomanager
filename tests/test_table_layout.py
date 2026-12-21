"""列表布局按类别保存，隐藏列和排序均使用逻辑列号。"""
import os
import unittest
from copy import deepcopy
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTableView

from core.settings import read_preferences, write_preferences
from ui.patent_table_model import PatentTableModel
from ui.software_table_model import SoftwareTableModel
from ui.table_layout import TableLayout
from ui.table_model import PaperTableModel


class TableLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=self.enterContext(TemporaryDirectory())))

    def create(self, tab=0):
        table = QTableView()
        self.addCleanup(table.deleteLater)
        self.addCleanup(table.close)
        model = (PaperTableModel, PatentTableModel, SoftwareTableModel)[tab]()
        table.setModel(model)
        table.setSortingEnabled(True)
        table.sortByColumn(0, Qt.AscendingOrder)
        table.setColumnWidth(1, 190)
        table.setColumnWidth(4, 145)
        table.setColumnHidden(4, True)
        layout = TableLayout(table, tab)
        table.resize(650, 240)
        table.show()
        self.app.processEvents()
        return table, layout

    def test_drag_toggle_move_and_reset_survive_reopening(self):
        table, layout = self.create()
        header = table.horizontalHeader()
        x = header.sectionViewportPosition(1) + header.sectionSize(1) - 2
        QTest.mousePress(header.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(x, 10))
        QTest.mouseMove(header.viewport(), QPoint(x + 40, 10))
        QTest.mouseRelease(header.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(x + 40, 10))
        changed_width = table.columnWidth(1)
        self.assertGreater(changed_width, 190)
        actions = layout._menu().actions()
        self.assertFalse(actions[0].isEnabled())
        self.assertFalse(actions[1].isEnabled())
        self.assertFalse(actions[4].isChecked())
        actions[2].trigger()
        actions[4].trigger()
        header.moveSection(4, 2)
        self.assertEqual(read_preferences(), {})
        layout.flush()
        reopened, layout = self.create()
        self.assertEqual(reopened.columnWidth(1), changed_width)
        self.assertTrue(reopened.isColumnHidden(2))
        self.assertEqual(reopened.columnWidth(4), 145)
        self.assertEqual(reopened.horizontalHeader().logicalIndex(2), 4)
        layout._menu().actions()[-1].trigger()
        layout.flush()
        restored, _ = self.create()
        self.assertTrue(restored.isColumnHidden(4))
        self.assertFalse(restored.isColumnHidden(2))
        self.assertEqual(restored.columnWidth(1), 190)
        self.assertEqual(restored.horizontalHeader().logicalIndex(2), 2)

    def test_three_layouts_merge_with_current_preferences(self):
        windows = [self.create(i) for i in range(3)]
        for i, (_, layout) in enumerate(windows):
            layout._menu().actions()[i + 2].trigger()
        write_preferences({"dark_mode": True, "api_key": "demo"})
        for _, layout in reversed(windows):
            layout.flush()
        prefs = read_preferences()
        self.assertTrue(prefs["dark_mode"])
        self.assertEqual(prefs["api_key"], "demo")
        for i in range(3):
            table, _ = self.create(i)
            for col in range(2, 5):
                self.assertEqual(table.isColumnHidden(col), (i + 2 == col) != (col == 4))

    def test_reset_sort_and_programmatic_resize_do_not_write(self):
        table, layout = self.create()
        table.setColumnWidth(1, 360)
        table.model().update_data([{"title": "B"}, {"title": "A"}])
        table.sortByColumn(1, Qt.AscendingOrder)
        h = table.horizontalHeader()
        h.moveSection(0, 2)
        h.moveSection(3, 1)
        self.assertEqual([h.logicalIndex(i) for i in range(2)], [0, 1])
        layout.flush()
        self.assertEqual(read_preferences(), {})
        self.assertEqual(table.model().index(0, 1).data(), "A")
        self.assertTrue(table.isColumnHidden(4))

    def test_malformed_layout_uses_defaults_without_overwriting(self):
        _, layout = self.create()
        for field, value in [("widths", {"title": 10**10}), ("order", ["", None]), ("hidden", ["title"])]:
            saved = deepcopy(layout._default)
            if field == "widths":
                saved[field].update(value)
            else:
                saved[field] = value
            write_preferences({"table_layout_paper": saved})
            table, current = self.create()
            self.assertFalse(table.isColumnHidden(1))
            self.assertEqual(table.columnWidth(1), 190)
            self.assertTrue(table.isColumnHidden(4))
            current.flush()
            self.assertEqual(read_preferences()["table_layout_paper"], saved)

    def test_debounce_and_failed_save_are_nonblocking(self):
        table, layout = self.create()
        with patch("ui.table_layout.write_preferences", side_effect=OSError) as save, \
                self.assertLogs("ui.table_layout", level="WARNING"):
            layout._menu().actions()[2].trigger()
            layout._menu().actions()[3].trigger()
            QTest.qWait(550)
            save.assert_called_once()
        self.assertTrue(table.isColumnHidden(2))
        layout.flush()
        self.assertIn("table_layout_paper", read_preferences())
