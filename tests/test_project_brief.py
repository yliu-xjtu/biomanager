"""只用临时库与测试替身验证周报、日历的预览和保存。"""
import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget

from core.project_agenda import weekly_report
from db.database import Database
from db.projects import Project, Task
from ui.project_brief import ProjectBrief


class ProjectBriefTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.window = QWidget()
        self.addCleanup(self.window.deleteLater)
        self.db = self.window.db = Database(str(self.root / "library.ics"))
        self.today = date(2026, 4, 3)
        self.projects = [
            Project("a", "示例 A", "项目编号", "项目标签", "/private", "私密备注"),
            Project("b", "示例 B"),
            Project("c", "已归档", archived=True),
        ]
        self.tasks = [
            Task("1", "a", "项目验收", "2026-06-01", "张三", "私密备注"),
            Task("2", "b", "填写周报", "2026-04-03", "李四"),
            Task("3", "a", "修订论文", "2026-04-01", completed="2026-04-02"),
            Task("4", "b", "补充资料", "2026-03-30"),
            Task("5", "a", "待定任务"),
            Task("6", "c", "归档任务", "2026-04-04"),
            Task("7", "d", "跨项目任务", "2026-04-04"),
        ]
        self.picker = self.enterContext(patch.object(QFileDialog, "getSaveFileName"))
        self.clipboard = self.enterContext(patch.object(QApplication, "clipboard")).return_value

    def dialog(self):
        dialog = ProjectBrief(self.window, self.db, self.projects, self.tasks, self.today)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_copy_matches_report_preview_not_calendar_or_unrelated_projects(self):
        self.projects = self.projects[:1]
        dlg = self.dialog()
        self.assertTrue(dlg.copy_button.isVisible())
        self.assertTrue(dlg.report.isReadOnly())
        self.assertFalse(dlg.export_button.isVisible())
        self.clipboard.setText.assert_not_called()
        preview = dlg.report.toPlainText()
        self.assertEqual(preview, weekly_report(self.projects, self.tasks, self.today))
        self.assertIn("修订论文", preview)
        for hidden in ("填写周报", "项目验收", "归档任务", "跨项目任务", "私密备注", "/private", "项目标签"):
            self.assertNotIn(hidden, preview)
        dlg.copy_button.click()
        self.clipboard.setText.assert_called_once_with(preview)
        self.picker.assert_not_called()
        dlg.pages.setCurrentIndex(1)
        self.assertEqual(dlg.table.rowCount(), 1)
        self.assertEqual(dlg.table.item(0, 2).text(), "项目验收")

    def test_calendar_preview_and_saved_bytes_agree_including_overdue_and_later_deadlines(self):
        dlg = self.dialog()
        dlg.pages.setCurrentIndex(1)
        self.assertIn("重复", dlg.hint.text())
        self.assertFalse(dlg.copy_button.isVisible())
        self.assertTrue(dlg.export_button.isVisible())
        self.assertEqual(dlg.table.rowCount(), 3)
        self.assertEqual([dlg.table.item(i, 2).text() for i in range(3)], ["补充资料", "填写周报", "项目验收"])
        self.assertEqual(dlg.table.item(1, 3).text(), "李四")
        self.tasks.clear()
        self.picker.return_value = (str(self.root / "截止日期"), "")
        dlg.export_button.click()
        self.assertEqual(dlg.output, self.root / "截止日期.ics")
        raw = dlg.output.read_bytes()
        self.assertTrue(raw.startswith(b"BEGIN:VCALENDAR\r\n"))
        self.assertFalse(b"\n" in raw.replace(b"\r\n", b""))
        events = raw.decode("utf-8").split("BEGIN:VEVENT")[1:]
        self.assertEqual(len(events), dlg.table.rowCount())
        for row, event in enumerate(events):
            day, name, title, owner = (dlg.table.item(row, i).text() for i in range(4))
            self.assertIn("DTSTART;VALUE=DATE:" + day.replace("-", ""), event)
            self.assertIn(f"【{name}】{title}", event)
            if owner != "—":
                self.assertIn(owner, event)
        for hidden in ("项目编号", "项目标签", "/private", "私密备注", "修订论文", "待定任务", "归档任务", "跨项目任务"):
            self.assertNotIn(hidden.encode(), raw)
        self.clipboard.setText.assert_not_called()

    def test_no_deadlines_no_picker(self):
        self.tasks = self.tasks[4:]
        dlg = self.dialog()
        dlg.pages.setCurrentIndex(1)
        self.assertEqual(dlg.table.rowCount(), 0)
        self.assertFalse(dlg.export_button.isEnabled())
        dlg.export_button.click()
        self.picker.assert_not_called()

    def test_cancel_switch_and_protected_file_leave_data_unchanged(self):
        self.db.upsert_pdf_file("附件.ics", "synthetic", 1, 1)
        dlg = self.dialog()
        dlg.pages.setCurrentIndex(1)
        target = self.root / "目标.ics"
        db = Path(self.db.db_path)
        before = db.read_bytes()
        for path in ("", str(db), str(self.root / "附件.ics")):
            self.picker.return_value = (path, "")
            dlg.export_button.click()
            self.assertIsNone(dlg.output)
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse((self.root / "附件.ics").exists())
        self.picker.return_value = (str(target), "")
        self.window.db = Database(str(self.root / "other.db"))
        dlg.export_button.click()
        self.assertFalse(target.exists())
        self.assertIn("切换", dlg.status.text())

    def test_link_and_failed_replace_keep_existing_file(self):
        target = self.root / "旧日历.ics"
        target.write_bytes(b"original")
        dlg = self.dialog()
        dlg.pages.setCurrentIndex(1)
        self.picker.return_value = (str(target), "")
        with patch.object(Path, "replace", side_effect=PermissionError("private")):
            dlg.export_button.click()
        self.assertIsNone(dlg.output)
        self.assertEqual(target.read_bytes(), b"original")
        self.assertNotIn("private", dlg.status.text())
        link = self.root / "链接.ics"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("不能创建符号链接")
        self.picker.return_value = (str(link), "")
        dlg.export_button.click()
        self.assertIsNone(dlg.output)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"original")
