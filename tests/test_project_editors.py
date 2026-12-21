"""以临时文献库核对项目、待办的编辑行为和快捷键。"""
import os
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QDate, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QPushButton, QWidget

from db.database import Database
from db.projects import Project, ProjectStore, Task
from ui.project_editors import ProjectEditor, TaskEditor
from ui.theme import get_theme


class ProjectEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "library.db"))
        self.store = ProjectStore(self.db)
        self.project = self.store.save_project(Project(name="项目甲", number="001", tag="原有标签"))

    def show(self, dialog):
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.activateWindow()
        self.app.processEvents()
        return dialog

    def test_project_creation_does_not_change_tags_and_return_does_not_save(self):
        paper = self.db.upsert_paper(title="论文")
        self.db.set_paper_tags(paper, ["已用标签"])
        before = self.db.tag_members("paper")
        editor = self.show(ProjectEditor(None, self.store, list(before)))
        self.assertEqual(editor.tag.currentText(), "")
        editor.name.setText("项目乙")
        editor.short_name.setText("  乙  ")
        editor.number.setText("002")
        editor.tag.setCurrentIndex(editor.tag.findText("已用标签"))
        editor.notes.setPlainText("材料核对\n<内部备注>")
        QTest.keyClick(editor.name, Qt.Key_Return)
        QTest.keyClick(editor.tag.lineEdit(), Qt.Key_Return)
        self.assertIsNone(editor.saved)
        self.assertEqual(self.store.snapshot(), ([self.project], []))
        with patch.object(QFileDialog, "getExistingDirectory", side_effect=[str(self.root), ""]):
            editor.browse_button.click()
            editor.browse_button.click()
        self.assertEqual(editor.folder.text(), str(self.root))
        editor.save_button.click()
        self.assertEqual(editor.result(), QDialog.Accepted)
        self.assertEqual(editor.saved, Project(id=editor.saved.id, name="项目乙", short_name="乙", number="002", tag="已用标签",
                                               folder=str(self.root), notes="材料核对\n<内部备注>"))
        reopen = self.show(ProjectEditor(None, self.store, [], editor.saved))
        self.assertEqual(reopen.short_name.text(), "乙")
        reopen.short_name.clear()
        reopen.save_button.click()
        self.assertEqual(reopen.saved.display_name, "项目乙")
        self.assertEqual(self.db.tag_members("paper"), before)

    def test_validation_and_failed_write_keep_draft_then_retry(self):
        editor = self.show(ProjectEditor(None, self.store, [], self.project))
        self.assertEqual(editor.tag.currentText(), "原有标签")
        editor.tag.setEditText("新标签")
        editor.folder.setText("relative")
        editor.save_button.click()
        self.assertIsNone(editor.saved)
        self.assertTrue(editor.error.isVisible())
        editor.folder.setText(str(self.root / "外接盘"))
        with patch.object(self.store, "save_project", side_effect=sqlite3.OperationalError("locked")):
            editor.save_button.click()
        self.assertTrue(editor.isVisible())
        self.assertEqual(editor.tag.currentText(), "新标签")
        self.assertEqual(self.store.snapshot(), ([self.project], []))
        QTest.keyClick(editor.name, Qt.Key_S, Qt.ControlModifier)
        self.assertEqual(editor.saved, replace(self.project, tag="新标签", folder=str(self.root / "外接盘")))

    def test_extra_folder_add_duplicate_cancel_and_unlink_leave_files_alone(self):
        main = self.root / "主目录"
        extra = self.root / "其他资料"
        extra.mkdir()
        proof = extra / "report.txt"
        proof.write_text("unchanged")
        editor = self.show(ProjectEditor(None, self.store, [], self.project))
        editor.folder.setText(str(main))
        self.assertFalse(editor.unlink_folder.isEnabled())
        with patch.object(QFileDialog, "getExistingDirectory", side_effect=[str(main), str(extra), "", str(extra)]):
            editor.add_folder.click()
            self.assertTrue(editor.error.isVisible())
            editor.add_folder.click()
            self.assertTrue(editor.unlink_folder.isEnabled())
            editor.add_folder.click()
            editor.add_folder.click()
        self.assertEqual(editor.extra_folders.count(), 1)
        editor.save_button.click()
        linked = replace(self.project, folder=str(main), extra_folders=(str(extra),))
        self.assertEqual(editor.saved, linked)
        for save in (False, True):
            edit = self.show(ProjectEditor(None, self.store, [], linked))
            edit.extra_folders.setCurrentRow(0)
            edit.unlink_folder.click()
            self.assertEqual(edit.extra_folders.count(), 0)
            (edit.save_button if save else edit.cancel_button).click()
            self.assertEqual(self.store.snapshot()[0], [replace(linked, extra_folders=()) if save else linked])
            self.assertEqual(proof.read_text(), "unchanged")

    def test_stale_project_is_not_overwritten_and_cancel_does_not_save(self):
        editor = self.show(ProjectEditor(None, self.store, [], self.project))
        editor.name.setText("未提交")
        fresh = self.store.save_project(replace(self.project, number="003"), self.project)
        editor.save_button.click()
        self.assertTrue(editor.error.isVisible())
        self.assertEqual(editor.name.text(), "未提交")
        editor.cancel_button.click()
        self.assertIsNone(editor.saved)
        self.assertEqual(self.store.snapshot(), ([fresh], []))

    def test_exact_tag_and_rebound_page_do_not_write_to_wrong_library(self):
        page = QWidget()
        self.addCleanup(page.deleteLater)
        page.db = self.db
        editor = self.show(ProjectEditor(page, self.store, ["abc"]))
        editor.name.setText("新项目")
        editor.tag.setEditText("AbC")
        QTest.keyClick(editor.tag.lineEdit(), Qt.Key_Return)
        self.assertEqual(editor.tag.currentText(), "AbC")
        page.db = Database(str(self.root / "other.db"))
        editor.save_button.click()
        self.assertTrue(editor.error.isVisible())
        self.assertIsNone(editor.saved)
        self.assertEqual(self.store.snapshot(), ([self.project], []))
        self.assertEqual(ProjectStore(page.db).snapshot(), ([], []))

    def test_date_shortcuts_unset_and_preservation_of_completion(self):
        editor = self.show(TaskEditor(None, self.store, self.project))
        self.assertFalse(editor.has_due.isChecked())
        editor.title.setText("核对材料")
        editor.owner.setText("张三")
        editor.notes.setPlainText("核对图表")
        QTest.keyClick(editor.title, Qt.Key_Return)
        self.assertIsNone(editor.saved)
        for label, days in (("今天", 0), ("明天", 1), ("一周后", 7)):
            next(button for button in editor.findChildren(QPushButton) if button.text() == label).click()
            self.assertTrue(editor.due.isVisible())
            self.assertEqual(editor.due.date(), QDate.currentDate().addDays(days))
        editor.due.setDate(QDate(2028, 2, 29))
        editor.save_button.click()
        self.assertEqual(editor.saved, Task(id=editor.saved.id, project_id=self.project.id, title="核对材料",
                                             owner="张三", due="2028-02-29", notes="核对图表"))
        done = self.store.save_task(replace(editor.saved, completed="2028-02-21"), editor.saved)
        edit = self.show(TaskEditor(None, self.store, self.project, done))
        self.assertTrue(edit.due.isVisible())
        self.assertEqual(edit.due.date(), QDate(2028, 2, 29))
        edit.has_due.click()
        edit.save_button.click()
        self.assertEqual(edit.saved, replace(done, due=""))

    def test_task_validation_and_cancel_leave_committed_tasks_unchanged(self):
        editor = self.show(TaskEditor(None, self.store, self.project))
        editor.save_button.click()
        self.assertTrue(editor.error.isVisible())
        editor.title.setText("未提交")
        QTest.keyClick(editor.title, Qt.Key_Escape)
        self.assertIsNone(editor.saved)
        self.assertEqual(self.store.snapshot()[1], [])

    def test_narrow_window_date_contrast_and_visible_save_controls(self):
        for dark in (True, False):
            self.app.setStyleSheet(get_theme(dark))
            project = replace(self.project, name="项目" * 200)
            for dialog in (ProjectEditor(None, self.store, ["很长" * 200], project),
                           TaskEditor(None, self.store, project, Task(due="2028-01-01"))):
                dialog.resize(440, 280)
                self.show(dialog)
                self.assertLessEqual(dialog.width(), 440)
                self.assertTrue(dialog.rect().contains(dialog.save_button.geometry()))
                if isinstance(dialog, TaskEditor):
                    self.assertEqual(dialog.due.palette().base().color(), dialog.title.palette().base().color())
                dialog.reject()
