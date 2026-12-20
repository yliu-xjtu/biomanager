"""主窗口的跨平台快捷键、小屏布局和中文图表。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from db.database import Database
from ui.main_window import MainWindow, TypeDistributionDialog
from ui.theme import get_theme
from ui.type_chart import TypeChart


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        db = self.db = Database(str(self.root / "测试.db"))
        db.upsert_paper(title="示例")
        db.upsert_paper(title="第二篇")
        db.upsert_patent(title="专利")
        db.upsert_software(software_name="软件")
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())

    def window(self, mac=True):
        policy = patch("ui.main_window.IS_MACOS", mac)
        policy.start()
        self.addCleanup(policy.stop)
        with patch("ui.main_window.read_preferences", return_value={"dark_mode": True}):
            window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        self.addCleanup(window.hide)
        window.show()
        window.activateWindow()
        self.app.processEvents()
        return window

    def test_mac_native_menu_shortcuts_and_help(self):
        w = self.window()
        actions = {a.text(): a for a in w.findChildren(QAction)}
        self.assertEqual(actions["退出"].menuRole(), QAction.QuitRole)
        self.assertEqual(actions["打开数据库..."].shortcut(), QKeySequence("Ctrl+O"))
        self.assertEqual(actions["扫描设置..."].shortcut(), QKeySequence("Ctrl+,"))
        self.assertEqual(actions["刷新数据库"].shortcuts(), [QKeySequence("Ctrl+R"), QKeySequence("F5")])
        with patch.object(QMessageBox, "information") as show:
            w._show_shortcuts()
        help_text = show.call_args.args[2]
        for key in ("Ctrl+R", "Ctrl+S", "Ctrl+Backspace", "Ctrl+Alt+Up", "Ctrl+Shift+F"):
            self.assertIn(QKeySequence(key).toString(QKeySequence.NativeText), help_text)

    def test_mac_delete_only_on_focused_list(self):
        w = self.window()
        table = w.paper_table_view
        # 快捷键被 QShortcut 消费时，离屏 Qt 可能给下一项测试留下按住的 Ctrl。
        self.addCleanup(QTest.keyRelease, table, Qt.Key_Control)
        table.selectRow(0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as confirm:
            w.search_edit.setFocus()
            QTest.keyClick(w.search_edit, Qt.Key_Backspace, Qt.ControlModifier)
            confirm.assert_not_called()
            table.setFocus()
            QTest.keyClick(table, Qt.Key_Backspace)
            confirm.assert_not_called()
            QTest.keyClick(table, Qt.Key_Backspace, Qt.ControlModifier)
            confirm.assert_called_once()
        self.assertEqual(len(self.db.get_all_papers()), 2)

    def test_windows_and_linux_keep_previous_bindings(self):
        w = self.window(mac=False)
        actions = {a.text(): a for a in w.findChildren(QAction)}
        self.assertEqual(actions["刷新数据库"].shortcuts(), [QKeySequence("F5")])
        for table in (w.paper_table_view, w.patent_table_view, w.software_table_view):
            keys = [s.key() for s in table.findChildren(QShortcut)]
            self.assertIn(QKeySequence("Delete"), keys)
            self.assertIn(QKeySequence("Ctrl+Up"), keys)
            self.assertNotIn(QKeySequence("Ctrl+Backspace"), keys)

    def test_small_screen_long_attachment_and_scroll(self):
        w = self.window()
        screen = w.screen().availableGeometry()
        self.assertLessEqual(w.width(), screen.width())
        self.assertLessEqual(w.height(), screen.height())
        w.resize(940, 480)
        w.btn_stop_scan.show()
        w.progress_bar.show()
        label = w.detail_panel.filepath_label
        path = "资料/" + "中文标题" * 30 + "/论文.pdf"
        label.setText(path)
        self.app.processEvents()
        self.assertEqual(label.text(), path)
        self.assertEqual(label.toolTip(), path)
        self.assertLessEqual(w.height(), 480)
        area = w.detail_scroll
        self.assertGreater(area.verticalScrollBar().maximum(), 0)
        button = w.detail_panel.save_btn
        area.ensureWidgetVisible(button)
        self.app.processEvents()
        self.assertTrue(area.viewport().rect().contains(button.mapTo(area.viewport(), button.rect().center())))
        w.tab_widget.setCurrentIndex(1)
        self.assertEqual(area.verticalScrollBar().value(), 0)
        self.assertIs(w.stacked_detail.currentWidget(), w.patent_detail_panel)
        w.detail_panel.load_paper(None)
        self.assertFalse(label.toolTip())

    def test_charts_render_in_both_themes_and_export_counts(self):
        w = self.window()
        w.refresh_patents()
        w.refresh_softwares()
        dialog = TypeDistributionDialog(w)
        self.addCleanup(dialog.deleteLater)
        chart = dialog.findChild(TypeChart)
        self.assertEqual(chart.counts, (2, 1, 1))
        self.assertIn("50.0%", chart.legend()[0])
        self.assertIn("软著", chart.accessibleDescription())
        for dark in (False, True):
            self.app.setStyleSheet(get_theme(dark))
            dialog.show()
            self.app.processEvents()
            image = chart.grab().toImage()
            pixels = {image.pixelColor(x, y).name() for y in range(0, image.height(), 10)
                      for x in range(0, image.width(), 10)}
            self.assertTrue(all(c.lower() in pixels for c in chart.colors))
        path = self.root / "统计.md"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")), \
                patch.object(QMessageBox, "information"):
            dialog._export_markdown()
        self.assertIn("论文: 2 篇 (50.0%)", path.read_text(encoding="utf-8"))
        self.assertEqual(TypeChart([0, 0, 0]).legend(), ["论文   0", "专利   0", "软著   0"])
