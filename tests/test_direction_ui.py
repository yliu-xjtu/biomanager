"""在隔离的配置目录和文献库验证研究方向的真实交互。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QInputDialog,
    QLineEdit,
    QMessageBox,
)

from core.directions import DirectionStore
from core.i18n import language, set_language
from core.settings import read_preferences
from db.database import Database
from ui.directions import DirectionsPage
from ui.main_window import MainWindow


class DirectionUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.get_text = self.enterContext(patch.object(QInputDialog, "getText"))

    def show(self, widget):
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.close)
        widget.show()
        widget.activateWindow()
        self.app.processEvents()
        return widget

    def window(self):
        db = Database(str(self.root / "study.db"))
        return self.show(MainWindow(db, db.db_path))

    def add(self, page, name, student=False):
        self.get_text.return_value = name, True
        (page.add_person if student else page.add_group).click()

    def edit(self, page, column, text):
        tree = page.tree
        tree.setFocus()
        self.app.processEvents()
        row = tree.currentItem()
        position = tree.visualRect(tree.indexFromItem(row, column)).center()
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=position)
        QTest.mouseDClick(tree.viewport(), Qt.LeftButton, pos=position)
        self.app.processEvents()
        editor = self.app.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        editor.setText(text)
        return editor

    def test_optional_shortcuts_order_and_library_isolation(self):
        w = self.window()
        tabs = w.tab_widget
        self.assertIsNone(w.directions_page)
        w.search_edit.setText("论文")
        w.directions_action.trigger()
        p = w.directions_page
        self.assertTrue(read_preferences()["show_directions"])
        self.assertIs(tabs.currentWidget(), p)
        self.assertFalse(p.add_person.isEnabled())
        self.add(p, "方向一")
        self.add(p, "学生甲", student=True)
        w.projects_action.trigger()
        for key in ("files", "folders"):
            w.favorite_actions[key].trigger()
        self.assertEqual([tabs.tabText(i) for i in range(3, 7)], ["常用文件夹", "常用文件", "项目台账", "研究方向"])
        QTest.keyClick(w, Qt.Key_7, Qt.ControlModifier)
        self.assertIs(tabs.currentWidget(), p)
        self.assertTrue(w.library_toolbar.isHidden())
        self.assertEqual(w.refresh_action.text(), "刷新研究方向")
        with patch.object(w, "_scan_directory") as scan:
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(self.root / "paper.pdf"))])
            event = QDropEvent(QPointF(), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
            w.dropEvent(event)
            self.assertFalse(event.isAccepted())
            w.refresh_action.trigger()
            scan.assert_not_called()
        w._focus_search()
        w._clear_search()
        w._reset_filters()
        self.assertEqual(w.search_edit.text(), "论文")
        first_path = w.db_path
        self.assertIn("自动保存到当前文献库", p.hint.text())
        self.edit(p, 2, "第一阶段")
        other = Database(str(self.root / "other.db"))
        w._switch_database(other.db_path)
        self.assertEqual(w.db_path, other.db_path)
        self.assertIs(tabs.currentWidget(), w.directions_page)
        self.assertEqual(w.directions_page.tree.topLevelItemCount(), 0)
        self.add(w.directions_page, "仅在第二个库")
        w._switch_database(first_path)
        p = w.directions_page
        self.assertIs(tabs.currentWidget(), p)
        self.assertEqual(p.tree.topLevelItemCount(), 1)
        p.tree.setCurrentItem(p.tree.topLevelItem(0).child(0))
        self.assertEqual(p.tree.currentItem().text(0), "学生甲")
        self.assertEqual(p.tree.currentItem().text(2), "第一阶段")
        self.assertEqual(DirectionStore(other).directions[0].name, "仅在第二个库")
        self.assertFalse((self.root / "config" / "research_directions.json").exists())
        self.edit(p, 1, "验证原型")
        w.directions_action.trigger()
        self.assertIsNone(w.directions_page)
        self.assertFalse(read_preferences()["show_directions"])
        w.directions_action.trigger()
        self.assertEqual(w.directions_page.tree.topLevelItem(0).child(0).text(1), "验证原型")
        restored = self.window()
        self.assertEqual(restored.tab_widget.currentIndex(), 0)
        self.assertTrue(restored.directions_action.isChecked())
        self.assertEqual(restored.directions_page.summary.text(), "1 个方向 · 1 名学生")

    def test_double_click_enter_escape_tab_switch_and_close(self):
        w = self.window()
        w.directions_action.trigger()
        p = w.directions_page
        self.add(p, "安全日志")
        self.add(p, "小林", student=True)
        goal = "验证模型，完成多组对比实验。" * 5
        QTest.keyClick(self.edit(p, 1, goal), Qt.Key_Return)
        self.app.processEvents()
        self.assertEqual(DirectionStore(w.db).directions[0].students[0].goal, goal)
        self.assertGreater(p.tree.visualItemRect(p.tree.currentItem()).height(), p.fontMetrics().height() * 2)
        QTest.keyClick(self.edit(p, 1, "撤销"), Qt.Key_Escape)
        self.app.processEvents()
        self.assertEqual(p.tree.currentItem().text(1), goal)
        self.edit(p, 2, "正在核对数据")
        w.tab_widget.setCurrentIndex(0)
        self.app.processEvents()
        self.assertEqual(DirectionStore(w.db).directions[0].students[0].progress, "正在核对数据")
        w._show_directions()
        self.edit(p, 0, " 小李 ")
        w.close()
        self.assertEqual(DirectionStore(w.db).directions[0].students[0].name, "小李")
        self.warning.assert_not_called()

    def test_rename_reorder_move_and_protect_nonempty_groups(self):
        p = self.show(DirectionsPage())
        self.add(p, "调度")
        self.add(p, "小林", student=True)
        first = p.store.directions[0].students[0]
        p.tree.currentItem().setText(1, "复现实验")
        p.tree.topLevelItem(0).setExpanded(False)
        self.add(p, "安全")
        self.assertFalse(p.tree.topLevelItem(0).isExpanded())
        self.get_text.return_value = "日志 & 告警", True
        p._menu().actions()[1].trigger()
        p._menu().actions()[2].trigger()
        self.assertEqual(p.tree.topLevelItem(0).text(0), "日志 & 告警（0 人）")
        self.add(p, "小林", student=True)
        self.assertEqual(p.summary.text(), "2 个方向 · 2 名学生")
        p.tree.setCurrentItem(p.tree.topLevelItem(1))
        self.assertFalse(p._menu().actions()[-1].isEnabled())
        p.tree.setCurrentItem(p.tree.topLevelItem(1).child(0))
        p._menu().actions()[0].menu().actions()[0].trigger()
        self.assertEqual(p.tree.currentItem().text(1), "复现实验")
        self.assertEqual(p.tree.currentItem().parent().text(0), "日志 & 告警（2 人）")
        self.assertEqual(DirectionStore().directions[0].students[1].id, first.id)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            p._menu().actions()[-1].trigger()
            self.assertEqual(len(DirectionStore().directions[0].students), 2)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            p._menu().actions()[-1].trigger()
            p.tree.setCurrentItem(p.tree.topLevelItem(1))
            p._menu().actions()[-1].trigger()
        self.assertEqual(p.summary.text(), "1 个方向 · 1 名学生")
        self.assertNotEqual(DirectionStore().directions[0].students[0].id, first.id)
        self.warning.assert_not_called()

    def test_failed_library_switch_clears_previous_students_and_never_falls_back_to_json(self):
        DirectionStore().add_direction("旧版配置")
        first = Database(str(self.root / "one.db"))
        second = Database(str(self.root / "two.db"))
        p = self.show(DirectionsPage(db=first))
        self.assertEqual(p.tree.topLevelItemCount(), 0)
        self.add(p, "方向一")
        self.add(p, "学生甲", student=True)
        p.db = second
        with patch("db.advanced.AdvancedStore.snapshot", side_effect=OSError("不可读")):
            p.reload()
        self.assertEqual(p.tree.topLevelItemCount(), 0)
        self.assertEqual(p.summary.text(), "")
        self.assertFalse(p.add_group.isEnabled())
        p.reload()
        self.assertEqual(p.tree.topLevelItemCount(), 0)
        self.assertTrue(p.add_group.isEnabled())
        self.assertEqual([d.name for d in DirectionStore().directions], ["旧版配置"])
        p.db = first
        p.reload()
        self.assertEqual(p.tree.topLevelItem(0).child(0).text(0), "学生甲")

    def test_degree_and_reorder_keep_selection_and_values_across_languages(self):
        self.addCleanup(set_language, language())
        set_language("en")
        p = self.show(DirectionsPage())
        p.resize(560, 360)
        self.add(p, "方向甲")
        self.add(p, "同名", student=True)
        self.assertFalse(p.up.isEnabled() or p.down.isEnabled())
        self.add(p, "同名", student=True)
        self.assertTrue(p.up.isEnabled())
        self.assertFalse(p.down.isEnabled())
        self.assertIn("Auto-saved", p.hint.text())
        self.assertLessEqual(p.minimumSizeHint().width(), 560)
        t = p.tree
        self.assertEqual(t.headerItem().text(p.DEGREE_COLUMN), "Degree")
        self.assertEqual(t.header().visualIndex(p.DEGREE_COLUMN), 1)
        student_id = t.currentItem().data(0, Qt.UserRole)
        pos = t.visualRect(t.indexFromItem(t.currentItem(), p.DEGREE_COLUMN)).center()
        QTest.mouseClick(t.viewport(), Qt.LeftButton, pos=pos)
        QTest.mouseDClick(t.viewport(), Qt.LeftButton, pos=pos)
        self.app.processEvents()
        combo = self.app.focusWidget()
        self.assertIsInstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "Unset")
        QTest.keyClick(combo, Qt.Key_Down)
        self.app.processEvents()
        self.assertEqual(DirectionStore().directions[0].students[1].degree, "master")
        p.up.click()
        self.assertFalse(p.up.isEnabled())
        self.assertTrue(p.down.isEnabled())
        self.assertEqual(t.currentItem().data(0, Qt.UserRole), student_id)
        self.assertEqual(DirectionStore().directions[0].students[0].id, student_id)
        p.down.click()
        self.assertEqual(DirectionStore().directions[0].students[1].id, student_id)
        set_language("zh")
        other = self.show(DirectionsPage())
        self.assertIn("自动保存", other.hint.text())
        self.assertEqual(other.tree.itemDelegateForColumn(p.DEGREE_COLUMN).displayText("master", None), "硕士")
        self.assertEqual(other.tree.topLevelItem(0).child(1).text(0), "同名")
        self.warning.assert_not_called()

    def test_edit_error_conflict_reload_and_damaged_file(self):
        p = self.show(DirectionsPage())
        self.add(p, "调度")
        self.add(p, "小林", student=True)
        row = p.tree.currentItem()
        row.setText(0, "  ")
        self.assertEqual(row.text(0), "小林")
        self.warning.assert_called_once()
        self.warning.reset_mock()
        other = DirectionStore()
        other.edit_student(other.directions[0].students[0].id, "progress", "完成了")
        row.setText(2, "第二份更改")
        self.assertEqual(row.text(2), "")
        self.warning.assert_called_once()
        p.reload()
        self.assertEqual(p.tree.currentItem().text(2), "完成了")
        source = self.root / "config" / "research_directions.json"
        data = source.read_bytes()
        source.write_bytes(b"{")
        p.reload()
        self.assertFalse(p.add_group.isEnabled())
        self.assertFalse(p.add_person.isEnabled())
        self.assertEqual(source.read_bytes(), b"{")
        source.write_bytes(data)
        p.reload()
        self.assertTrue(p.add_group.isEnabled())
        self.assertEqual(p.tree.topLevelItem(0).child(0).text(0), "小林")

    def test_graduate_restore_and_delete_target_visible_ids_only(self):
        db = Database(str(self.root / "roster.db"))
        store = DirectionStore(db)
        store.add_direction("没有学生")
        group = store.add_direction("软件")
        first = store.add_student(group.id, "同名", "undergrad")
        second = store.add_student(group.id, "同名", "phd")
        page = self.show(DirectionsPage(db=db))
        tree = page.tree
        tree.setCurrentItem(tree.topLevelItem(1).child(0))
        self.edit(page, 1, "毕业论文")
        page.archive.click()
        self.app.processEvents()
        self.assertIn("已毕业 1 人", tree.topLevelItem(1).text(0))
        self.assertEqual(page.summary.text(), "2 个方向 · 1 名学生")
        self.assertEqual(tree.topLevelItem(1).childCount(), 1)
        row = tree.topLevelItem(1).child(0)
        tree.setCurrentItem(row)
        self.assertEqual(row.data(0, Qt.UserRole), second.id)
        self.assertFalse(page.up.isEnabled() or page.down.isEnabled())
        row.setText(2, "在读进度")
        a, b = DirectionStore(db).directions[1].students
        self.assertEqual((a.id, a.archived, a.goal, a.progress), (first.id, True, "毕业论文", ""))
        self.assertEqual((b.id, b.archived, b.progress), (second.id, False, "在读进度"))
        page.archive_filter.setCurrentIndex(1)
        self.assertFalse(page.add_person.isEnabled() or page.add_group.isEnabled())
        self.assertEqual(page.summary.text(), "1 个方向 · 1 名学生")
        self.assertEqual(tree.topLevelItemCount(), 1)
        tree.setCurrentItem(tree.topLevelItem(0).child(0))
        self.assertFalse(tree.currentItem().flags() & Qt.ItemIsEditable)
        self.assertEqual(tree.currentItem().text(1), "毕业论文")
        self.assertEqual(tree.currentItem().text(page.DEGREE_COLUMN), "undergrad")
        self.assertEqual(page.archive.text(), "恢复在读")
        page.archive.click()
        self.assertEqual(tree.topLevelItemCount(), 0)
        self.assertFalse(page.archive.isEnabled() or page.more.isEnabled())
        page.archive_filter.setCurrentIndex(0)
        restored = tree.topLevelItem(1).child(0)
        self.assertEqual(restored.data(0, Qt.UserRole), first.id)
        self.assertEqual(restored.text(1), "毕业论文")
        tree.setCurrentItem(restored)
        page.archive.click()
        page.archive_filter.setCurrentIndex(1)
        tree.setCurrentItem(tree.topLevelItem(0).child(0))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as confirm:
            page._menu().actions()[-1].trigger()
            self.assertIn("永久删除", confirm.call_args.args[2])
            self.assertEqual(confirm.call_args.args[4], QMessageBox.No)
            self.assertEqual(len(DirectionStore(db).directions[1].students), 2)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page._menu().actions()[-1].trigger()
        self.assertEqual(DirectionStore(db).directions[1].students, (b,))
        self.warning.assert_not_called()

    def test_final_year_degree_and_group_with_graduates_only(self):
        page = self.show(DirectionsPage())
        self.add(page, "安全")
        self.add(page, "小林", student=True)
        column = page.DEGREE_COLUMN
        delegate = page.tree.itemDelegateForColumn(column)
        self.assertEqual(delegate.displayText("undergrad", None), "本科（大四）")
        page.tree.editItem(page.tree.currentItem(), column)
        self.app.processEvents()
        combo = self.app.focusWidget()
        self.assertIsInstance(combo, QComboBox)
        combo.setCurrentIndex(combo.findData("undergrad"))
        combo.activated.emit(combo.currentIndex())
        self.app.processEvents()
        self.assertEqual(DirectionStore().directions[0].students[0].degree, "undergrad")
        page.archive.click()
        self.assertEqual(page.summary.text(), "1 个方向 · 0 名学生")
        self.assertFalse(page._menu().actions()[-1].isEnabled())
        self.addCleanup(set_language, language())
        set_language("en")
        other = self.show(DirectionsPage())
        self.assertEqual(other.tree.topLevelItem(0).childCount(), 0)
        other.archive_filter.setCurrentIndex(1)
        self.assertIn("undergrad", other.tree.itemDelegateForColumn(column).displayText("undergrad", None))
        self.assertEqual(other.tree.topLevelItem(0).child(0).text(0), "小林")
        self.warning.assert_not_called()

    def test_failed_preference_write_leaves_tab_unchanged(self):
        w = self.window()
        with patch("ui.main_window.write_preferences", side_effect=OSError):
            w.directions_action.trigger()
            self.assertIsNone(w.directions_page)
            self.assertFalse(w.directions_action.isChecked())
        self.warning.assert_called_once()
