"""离屏测试项目页的选区、跨项目提醒和写入边界。"""
import os
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from db.backup import save_backup
from db.database import Database
from db.projects import Project, ProjectStore, Task
from ui.project_page import ProjectPage


class ProjectPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "配置")))
        self.day = self.enterContext(patch("ui.project_page._day", return_value=date(2026, 12, 31)))
        self.confirm = self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.No))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.db = Database(str(self.root / "课题库.db"))
        self.store = ProjectStore(self.db)
        self.a = self.store.save_project(Project(name="A 课题", tag="项目甲", folder=str(self.root),
                                                 number="P-001", notes="项目说明"))
        self.b = self.store.save_project(Project(name="B 课题"))
        self.db.set_paper_tags(self.db.upsert_paper(title="项目论文"), [self.a.tag])
        save = self.store.save_task
        self.late = save(Task(project_id=self.a.id, title="更新数据", due="2026-12-29"))
        self.due = save(Task(project_id=self.a.id, title="提交报告", due="2026-12-31",
                             owner="李老师", notes="附件核对\n盖章"))
        self.done = save(Task(project_id=self.a.id, title="提交摘要", due="2026-12-25", completed="2026-12-28"))
        self.open = save(Task(project_id=self.a.id, title="筹备会议"))
        self.soon = save(Task(project_id=self.b.id, title="安排汇报", due="2027-01-06"))
        self.later = save(Task(project_id=self.b.id, title="准备验收", due="2027-01-07"))
        self.page = page = ProjectPage()
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.close)
        self.reminders = []
        page.deadlines.connect(lambda late, soon: self.reminders.append((late, soon)))
        page.bind(self.db)
        page.resize(1000, 520)
        page.show()
        self.app.processEvents()

    def select_project(self, target):
        p = self.page
        row = next(i for i in range(p.sidebar.count()) if p.sidebar.item(i).data(Qt.UserRole) == target.id)
        p.sidebar.setCurrentRow(row)
        self.assertEqual(p.project.id, target.id)

    def status(self, name):
        p = self.page
        p.state.setCurrentIndex(next(i for i in range(p.state.count()) if p.state.itemText(i).startswith(name)))

    def test_scopes_due_boundaries_and_search_across_fields(self):
        p = self.page
        self.assertEqual(self.reminders, [(1, 2)])
        self.assertEqual(p.rows, [self.late, self.due, self.soon, self.later, self.open])
        self.assertEqual(p.table.item(0, 4).text(), "逾期 2 天")
        self.assertEqual(p.table.item(1, 4).text(), "今天到期")
        self.status("7 日内到期")
        self.assertEqual(p.rows, [self.due, self.soon])
        p.search.setText("p-001 李 盖章")
        self.assertEqual(p.rows, [self.due])
        p.table.selectRow(0)
        self.assertIn("附件核对", p.notes.text())
        p.search.setText("不存在")
        self.assertFalse(p.remove.isEnabled())
        self.assertTrue(p.empty.isVisible())
        self.select_project(self.a)
        self.assertEqual(p.rows, [self.late, self.due, self.open])
        self.assertTrue(p.table.isColumnHidden(1))
        self.assertIn(self.a.notes, p.notes.text())
        self.status("未设日期")
        self.assertEqual(p.rows, [self.open])
        self.status("已逾期")
        self.assertEqual(p.rows, [self.late])
        p.show_deadlines()
        self.assertEqual(p.rows, [self.late, self.due, self.soon])
        self.assertFalse(p.table.isColumnHidden(1))
        self.assertEqual(self.reminders[-1], (1, 2))

    def test_project_actions_and_calendar_ignore_list_filters(self):
        p = self.page
        self.select_project(self.a)
        opened = []
        p.report_requested.connect(opened.append)
        p.report.click()
        self.assertEqual(opened, [self.a])
        self.assertIn("论文 1", p.summary.text())
        with patch("ui.project_page.QDesktopServices.openUrl", return_value=True) as launch:
            p.folder.click()
            self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), self.root)
        with patch.object(QApplication, "clipboard") as clipboard:
            p.copy_folder.trigger()
            clipboard.return_value.setText.assert_called_once_with(str(self.root))
        p.search.setText("没有匹配")
        with patch("ui.project_calendar.ProjectCalendar") as dialog:
            p.calendar.click()
            args = dialog.call_args.args
            self.assertEqual(args[2], [self.a])
            self.assertCountEqual(args[3], [self.late, self.due, self.open, self.done])
        self.select_project(self.b)
        self.assertFalse(p.report.isEnabled())
        self.assertFalse(p.folder.isVisible())

    def test_folder_menus_switch_back_to_direct_actions_when_only_one_folder_is_linked(self):
        p = self.page
        extra = self.root / "Ref & data"
        extra.mkdir()
        linked = self.store.save_project(replace(self.a, extra_folders=(str(extra),)), self.a)
        separate = self.store.save_project(Project(name="C", extra_folders=(str(extra),)))
        p.reload()
        self.select_project(linked)
        self.assertEqual([a.data() for a in p.folder.menu().actions()], list(linked.folders))
        self.assertIn("主目录", p.folder.menu().actions()[0].text())
        self.assertIn("&&", p.folder.menu().actions()[1].text())
        self.select_project(self.b)
        self.assertFalse(p.folder.isVisible())
        self.assertFalse(p.locate_folder.isEnabled())
        self.select_project(separate)
        self.assertTrue(p.folder.isVisible())
        self.assertIsNone(p.folder.menu())
        self.assertIsNone(p.copy_folder.menu())
        with patch("ui.project_page.QDesktopServices.openUrl", return_value=True) as launch:
            p.folder.click()
            self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), extra)
        self.select_project(linked)
        with patch.object(QApplication, "clipboard") as clipboard:
            p.copy_folder.menu().actions()[1].trigger()
            clipboard.return_value.setText.assert_called_once_with(str(extra))

    def test_missing_or_moved_folder_offers_only_device_local_relocation(self):
        p = self.page
        extra = str(self.root / "资料")
        linked = self.store.save_project(replace(self.a, extra_folders=(extra,)), self.a)
        p.reload()
        self.select_project(linked)
        with patch("ui.folder_mapping.configure_folders") as locate:
            self.warning.return_value = QMessageBox.No
            p.folder.menu().actions()[1].trigger()
            locate.assert_not_called()
            self.warning.return_value = QMessageBox.Yes
            p.folder.menu().actions()[1].trigger()
            locate.assert_called_once_with(p, self.db, extra)
            locate.reset_mock()
            p.locate_folder.menu().actions()[0].trigger()
            locate.assert_called_once_with(p, self.db, linked.folder)
        self.assertEqual(self.store.snapshot()[0][0], linked)

    def test_short_name_search_matches_even_projects_without_tasks_or_tags(self):
        p = self.page
        project = self.store.save_project(Project(name="新方向长期计划", short_name="Grid AI", number="AB-003"))
        p.reload()
        requested = []
        p.funding_requested.connect(requested.append)
        for query in ("grid", "长期", "ab-003", "AI 新方"):
            p.project_search.setText(query)
            self.assertEqual(p.project, project)
            self.assertEqual(p.sidebar.currentItem().text(), project.short_name)
            self.assertIn(project.name, p.sidebar.currentItem().toolTip())
            self.assertEqual(p.heading.text(), project.short_name)
            self.assertIn(project.number, p.heading.toolTip())
            self.assertFalse(p.report.isEnabled())
            self.assertTrue(p.funding.isVisible() and p.funding.isEnabled())
            self.assertEqual(p.rows, [])
        p.funding.click()
        self.assertEqual(requested, [project.number])
        p.project_search.setText("缺失")
        self.assertFalse(p.add_task.isEnabled())
        self.assertFalse(p.calendar.isEnabled())
        self.assertIn("没有匹配的项目", p.empty.text())
        p.reset()
        self.assertEqual(p.sidebar.count(), 4)
        self.select_project(self.b)
        self.assertFalse(p.funding.isEnabled())
        p.funding.click()
        self.assertEqual(requested, [project.number])

    def test_duplicate_short_names_remain_distinct_and_searchable_in_task_overview(self):
        p = self.page
        for project in (self.a, self.b):
            self.store.save_project(replace(project, short_name="CPS"), project)
        p.reload()
        p.project_search.setText("cps")
        self.assertIsNone(p.project)
        self.assertIn(self.a.name, p.sidebar.item(1).text())
        self.assertIn(self.b.name, p.sidebar.item(2).text())
        p.search.setText("Cps 李老师")
        self.assertEqual(p.rows, [self.due])
        self.assertEqual(p.table.item(0, 1).text(), "CPS")
        self.assertIn(self.a.name, p.table.item(0, 1).toolTip())
        p.project_search.setText("p-001")
        self.assertEqual(p.project.id, self.a.id)
        p.show_deadlines()
        self.assertFalse(p.project_search.text())
        self.assertEqual(p.rows, [self.late, self.due, self.soon])

    def test_complete_reopen_cancel_and_confirm_removal(self):
        p = self.page
        p.table.selectRow(p.rows.index(self.due))
        p.finish.click()
        self.assertEqual(self.reminders[-1], (1, 1))
        self.assertFalse(p.finish.isEnabled())
        self.status("已完成")
        self.assertEqual(p.rows, [replace(self.due, completed="2026-12-31"), self.done])
        p.table.selectRow(0)
        self.assertEqual(p.finish.text(), "重新打开")
        p.finish.click()
        self.assertEqual(p.rows, [self.done])
        self.assertEqual(self.reminders[-1], (1, 2))
        p.reset()
        p.table.selectRow(p.rows.index(self.due))
        p.remove.click()
        self.assertIn(self.due.title, self.confirm.call_args.args[2])
        self.assertEqual(p._selected(), self.due)
        self.assertIn(self.due, self.store.snapshot()[1])
        self.confirm.return_value = QMessageBox.Yes
        p.remove.click()
        self.assertNotIn(self.due, self.store.snapshot()[1])
        self.assertIsNone(p._selected())
        self.assertFalse(p.remove.isEnabled())
        self.assertEqual(self.reminders[-1], (1, 1))

    def test_archive_restore_changes_global_reminders_without_deleting_tasks(self):
        p = self.page
        self.select_project(self.a)
        p.archive.trigger()
        self.assertFalse(p.archived)
        self.assertEqual(self.reminders[-1], (1, 2))
        self.confirm.return_value = QMessageBox.Yes
        p.archive.trigger()
        self.assertTrue(p.project.archived)
        self.assertEqual(self.reminders[-1], (0, 1))
        p.table.selectRow(0)
        for button in (p.calendar, p.finish, p.add_task, p.edit_task, p.remove):
            self.assertFalse(button.isEnabled())
        p.show_deadlines()
        self.assertEqual(p.rows, [self.soon])
        p.search.setText(self.soon.title)
        p.archive_filter.setCurrentIndex(1)
        self.assertFalse(p.search.text())
        self.assertEqual(p.rows, [self.late, self.due, self.open])
        self.select_project(self.a)
        p.archive.trigger()
        self.assertFalse(p.archived)
        self.assertEqual(self.reminders[-1], (1, 2))
        self.assertEqual(p.rows, [self.late, self.due, self.open])
        self.assertIn(self.done, self.store.snapshot()[1])

    def test_midnight_and_stale_task_refresh_keep_the_right_selection(self):
        p = self.page
        self.status("7 日内到期")
        p.table.selectRow(0)
        self.day.return_value = date(2027, 1, 1)
        p.clock.timeout.emit()
        self.assertEqual(self.reminders[-1], (2, 2))
        self.assertEqual(p.rows, [self.soon, self.later])
        self.assertIsNone(p._selected())
        p.table.selectRow(0)
        updated = self.store.save_task(replace(self.soon, title="其他窗口已改名"), self.soon)
        p.finish.click()
        self.warning.assert_called_once()
        self.assertEqual(p._selected(), updated)
        self.assertIn(updated, self.store.snapshot()[1])

    def test_switch_to_a_copy_never_selects_a_matching_id_in_the_new_library(self):
        p = self.page
        self.select_project(self.a)
        p.search.setText(self.late.title)
        p.table.selectRow(0)
        path = self.root / "副本.db"
        save_backup(self.db, path)
        other = Database(str(path))
        changed = ProjectStore(other).save_task(replace(self.late, title="副本里的任务"), self.late)
        p.bind(other)
        self.assertIsNone(p.project)
        self.assertFalse(p.search.text())
        self.assertIn(changed, p.rows)
        self.assertIsNone(p._selected())
        self.assertFalse(p.remove.isEnabled())
        self.assertIn(self.late, self.store.snapshot()[1])
