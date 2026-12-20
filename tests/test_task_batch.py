"""项目批量待办的录入、校验、跳过重复项和失败保护。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QMimeData, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QWidget

from db.database import Database
from db.projects import Project, ProjectStore, Task
from ui.task_batch import TaskBatch


class TaskBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.page = QWidget()
        self.addCleanup(self.page.deleteLater)
        self.page.db = Database(str(self.root / "test.db"))
        self.store = ProjectStore(self.page.db)
        self.project = self.store.save_project(Project(name="阶段检查"))

    def batch(self):
        dialog = TaskBatch(self.page, self.store, self.project)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_excel_paste_header_dates_empty_fields_and_pending_duplicates(self):
        self.store.save_task(Task(project_id=self.project.id, title="复核经费", owner="甲", due="2027-03-09"))
        self.store.save_task(Task(project_id=self.project.id, title="修改说明", completed="2026-10-01"))
        dialog = self.batch()
        mime = QMimeData()
        mime.setText("\ufeff任务\t负责人\t截止日期\r\n复核经费\t 甲 \t2027/3/9\r\n修改说明\t\t\r\n"
                     "复核经费\t乙\t2027-03-09\r\n核对图表\t\t2028/2/29\r\n"
                     "核对图表\t\t2028-02-29\r\n\r\n准备附件\t丙")
        dialog.text.insertFromMimeData(mime)
        dialog.save_button.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.skipped, 2)
        self.assertEqual([(r.title, r.owner, r.due) for r in dialog.saved],
                         [("修改说明", "", ""), ("复核经费", "乙", "2027-03-09"),
                          ("核对图表", "", "2028-02-29"), ("准备附件", "丙", "")])
        self.assertEqual(self.store.snapshot()[1][2:], dialog.saved)
        duplicate = self.batch()
        duplicate.text.setPlainText("修改说明\n修改说明")
        duplicate.save_button.click()
        self.assertEqual(duplicate.result(), QDialog.Accepted)
        self.assertEqual((duplicate.saved, duplicate.skipped), ([], 2))
        self.assertEqual(len(self.store.snapshot()[1]), 6)

    def test_bad_physical_line_is_selected_and_no_partial_writes(self):
        dialog = self.batch()
        for row in ("任务二\t甲\t2027-02-29", "任务二\t\t2028年4月", "任务二\t\t9999-12-31",
                    "\t负责人甲", "任务二\t甲\t\t额外列", '"任务二\n换行"\t甲'):
            with self.subTest(row=row):
                text = "\n任务\t负责人\t截止日\n任务一\n\n" + row
                dialog.text.setPlainText(text)
                dialog.save_button.click()
                self.assertTrue(dialog.isVisible())
                self.assertEqual(dialog.text.toPlainText(), text)
                self.assertIn("第 5 行", dialog.status.text())
                self.assertEqual(dialog.text.textCursor().blockNumber(), 4)
                self.assertFalse(self.store.snapshot()[1])
        dialog.text.setPlainText("任务一\n任务二\t甲\t2028-02-29")
        dialog.save_button.click()
        self.assertEqual(len(dialog.saved), 2)

    def test_templates_append_after_selection_without_owners_or_dates(self):
        dialog = self.batch()
        dialog.text.setPlainText("组会分工")
        for label in ("项目申报", "阶段检查", "论文返修"):
            dialog.text.selectAll()
            original = dialog.text.toPlainText()
            next(b for b in dialog.findChildren(QPushButton) if b.text() == label).click()
            self.assertTrue(dialog.text.toPlainText().startswith(original + "\n"))
            self.assertFalse(self.store.snapshot()[1])
        QTest.keyClick(dialog.text, Qt.Key_Return)
        self.assertTrue(dialog.isVisible())
        QTest.keyClick(dialog.text, Qt.Key_S, Qt.ControlModifier)
        self.assertGreater(len(dialog.saved), 9)
        self.assertTrue(all(not row.owner and not row.due for row in dialog.saved))

    def test_error_keeps_input_and_cancel_rejects_without_creating_any_tasks(self):
        dialog = self.batch()
        dialog.text.setPlainText("任务名称\t负责人\t截止日期\n\n")
        dialog.save_button.click()
        self.assertTrue(dialog.status.isVisible())
        dialog.text.setPlainText("工作一\n工作二")
        with patch.object(self.store, "add_tasks", side_effect=sqlite3.OperationalError("busy")):
            dialog.save_button.click()
        self.assertEqual(dialog.text.toPlainText(), "工作一\n工作二")
        self.assertTrue(dialog.status.isVisible())
        self.page.db = Database(str(self.root / "other.db"))
        dialog.save_button.click()
        self.assertIn("切换", dialog.status.text())
        dialog.cancel_button.click()
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertFalse(self.store.snapshot()[1])
        self.assertFalse(ProjectStore(self.page.db).snapshot()[1])
