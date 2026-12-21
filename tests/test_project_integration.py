"""主窗口、项目页、成果列表和常用目录之间的真实操作。"""
import os
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from core.settings import read_preferences
from db.backup import restore_backup, save_backup
from db.batch_tags import apply_tags, prepare_tags
from db.database import Database
from db.projects import Project, ProjectStore, Task
from ui.achievement_report import AchievementReport
from ui.batch_tags import BatchTagsDialog
from ui.main_window import MainWindow
from ui.project_editors import ProjectEditor, TaskEditor


class ProjectIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.enterContext(patch("ui.project_page._day", return_value=date(2026, 12, 20)))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.scan = self.enterContext(patch.object(MainWindow, "_scan_directory"))
        self.db = Database(str(self.root / "study.db"))
        self.db.upsert_paper(title="第一篇")
        self.db.upsert_paper(title="第二篇")
        self.db.upsert_patent(title="专利")
        self.db.upsert_software(title="软著", software_name="测试系统")
        self.w = self.window()

    def window(self):
        w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        self.addCleanup(w.hide)
        w.show()
        w.activateWindow()
        self.app.processEvents()
        return w

    def sample(self):
        store = ProjectStore(self.db)
        project = store.save_project(Project(name="课题 & 验收", tag="项目 A"))
        for title, due in [("逾期材料", "2026-12-01"), ("确认预算", "2026-12-20"), ("结题", "2027-02-01")]:
            store.save_task(Task(project_id=project.id, title=title, due=due))
        return project

    def test_switch_order_reminder_shortcuts_and_no_accidental_import(self):
        w = self.w
        self.assertEqual(w.tab_widget.count(), 3)
        self.assertFalse(w.deadline_button.isVisible())
        self.sample()
        w.search_edit.setText("第一篇")
        w.paper_table_view.selectRow(0)
        w.detail_panel.title_edit.setText("未保存")
        w.projects_action.trigger()
        self.assertTrue(read_preferences()["show_projects"])
        self.assertEqual(w.project_page.table.rowCount(), 3)
        self.assertTrue(w.deadline_button.isVisible())
        for kind in ("files", "folders"):
            w.favorite_actions[kind].trigger()
        self.assertEqual([w.tab_widget.tabText(i) for i in range(3, 6)], ["常用文件夹", "常用文件", "项目台账"])
        w.deadline_button.click()
        page = w.project_page
        self.assertIs(w.tab_widget.currentWidget(), page)
        self.assertEqual([t.title for t in page.rows], ["逾期材料", "确认预算"])
        self.assertTrue(all(not a.isEnabled() for a in w.record_actions))
        QTest.keyClick(w, Qt.Key_F, Qt.ControlModifier)
        self.assertTrue(page.search.hasFocus())
        page.search.setText("确认")
        self.assertEqual(page.table.rowCount(), 1)
        QTest.keyClick(page.search, Qt.Key_Escape)
        self.assertFalse(page.search.text())
        QTest.keyClick(w, Qt.Key_R, Qt.ControlModifier | Qt.ShiftModifier)
        self.assertEqual(page.table.rowCount(), 3)
        w.refresh_action.trigger()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.root / "no.pdf"))])
        event = QDropEvent(QPointF(100, 100), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        w.dropEvent(event)
        self.assertFalse(event.isAccepted())
        self.scan.assert_not_called()
        w.tab_widget.setCurrentIndex(0)
        self.assertEqual(w.detail_panel.title_edit.text(), "未保存")
        self.assertEqual(w.search_edit.text(), "第一篇")
        QTest.keyClick(w, Qt.Key_6, Qt.ControlModifier)
        self.assertIs(w.tab_widget.currentWidget(), page)
        w.projects_action.trigger()
        self.assertFalse(w.deadline_button.isVisible())
        self.assertIsNone(w.project_page)
        self.assertEqual(len(ProjectStore(self.db).snapshot()[1]), 3)

    def test_switch_library_and_restart_do_not_reuse_previous_project(self):
        w = self.w
        self.sample()
        w.projects_action.trigger()
        page = w.project_page
        page.sidebar.setCurrentRow(1)
        page.table.selectRow(1)
        other = Database(str(self.root / "other.db"))
        w._switch_database(other.db_path)
        self.assertIs(page.db, w.db)
        self.assertEqual(page.tasks, [])
        self.assertFalse(w.deadline_button.isVisible())
        self.assertFalse(page.report.isEnabled())
        self.assertFalse(page.finish.isEnabled())
        self.assertFalse(page.sidebar.currentItem().data(Qt.UserRole))
        again = self.window()
        self.assertTrue(again.projects_action.isChecked())
        self.assertTrue(again.deadline_button.isVisible())
        self.assertEqual(again.tab_widget.currentIndex(), 0)
        again.deadline_button.click()
        self.assertEqual(len(again.project_page.rows), 2)

    def test_advanced_switch_write_failure_does_not_create_project_tables(self):
        with patch("ui.main_window.write_preferences", side_effect=OSError):
            self.w.projects_action.trigger()
        self.assertFalse(self.w.projects_action.isChecked())
        self.assertIsNone(self.w.project_page)
        self.warning.assert_called_once()
        self.w.projects_action.trigger()
        with self.db.connection() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_projects'").fetchone())

    def test_start_from_favorite_folder_then_add_task(self):
        w = self.w
        w.favorite_actions["folders"].trigger()
        folders = w._favorites()
        folders.add_paths([self.root])
        w.projects_action.trigger()
        w._focus_favorites("folders")
        self.app.processEvents()
        observed = []

        class Menu(QMenu):
            def exec(self, pos):
                next(a for a in self.actions() if a.text() == "从此目录新建项目…").trigger()

        def project_exec(dialog):
            observed.append((dialog.name.text(), dialog.folder.text()))
            dialog.name.setText("示例项目")
            dialog.use_name.click()
            dialog.save_button.click()
            return dialog.result()

        with patch("ui.favorites.QMenu", Menu), patch.object(ProjectEditor, "exec", project_exec):
            folders.context_menu(folders.table.visualItemRect(folders.table.item(0, 0)).center())
        self.assertEqual(observed, [(self.root.name, str(self.root))])
        page = w.project_page
        self.assertIs(page, w.tab_widget.currentWidget())
        self.assertEqual(page.project.name, "示例项目")
        self.assertEqual(page.project.tag, "示例项目")

        def task_exec(dialog):
            dialog.title.setText("录入年度报告")
            dialog.owner.setText("负责人")
            dialog.save_button.click()
            return dialog.result()

        with patch.object(TaskEditor, "exec", task_exec):
            page.add_task.click()
        self.assertEqual(page.rows[0].title, "录入年度报告")
        self.assertEqual(page.rows[0].project_id, page.project.id)
        self.assertTrue(page.finish.isEnabled())

    def test_project_shortcut_uses_current_category_and_labels_only_selected_rows(self):
        w = self.w
        project = self.sample()
        w.projects_action.trigger()
        seen = []

        class Menu(QMenu):
            def exec(self, pos):
                sub = next(a.menu() for a in self.actions() if a.text() == "关联项目成果")
                sub.actions()[0].trigger()

        def apply(dialog):
            seen.append((dialog.project, dialog._names(), dialog.new_tags.isReadOnly()))
            dialog.save.click()
            return dialog.result()

        for tab in range(3):
            w.tab_widget.setCurrentIndex(tab)
            self.app.processEvents()
            table = w.tables[tab]
            pos = table.visualRect(table.model().index(0, 1)).center()
            with patch("ui.main_window.QMenu", Menu), patch.object(BatchTagsDialog, "exec", apply):
                w._show_context_menu(pos, ("paper", "patent", "software")[tab])
        self.assertEqual(seen, [(project, {project.tag}, True)] * 3)
        w._show_projects()
        page = w.project_page
        page.sidebar.setCurrentRow(1)
        self.assertEqual(page.counts[project.tag], (1, 1, 1))
        outputs = []

        def check(dialog):
            outputs.append((dialog.total, dialog.scope.isEnabled(), dialog.tag.isEnabled()))
            return dialog.result()

        with patch.object(AchievementReport, "exec", check):
            page.report.click()
        self.assertEqual(outputs, [(3, False, False)])
        self.warning.assert_not_called()

    def test_stale_project_tag_is_not_added(self):
        project = self.sample()
        self.w.projects_action.trigger()
        self.w.tab_widget.setCurrentIndex(0)
        self.w.paper_table_view.selectRow(0)
        results = []

        def change(dialog):
            ProjectStore(self.db).save_project(replace(project, tag="另一标签"), project)
            dialog.save.click()
            results.append(dialog.status.text())
            return dialog.result()

        with patch.object(BatchTagsDialog, "exec", change):
            self.w._batch_tags(project=project)
        self.assertIn("已变更", results[0])
        self.assertFalse(self.db.tag_members("paper"))

    def test_restore_invalidates_previous_selection_even_if_record_was_not_modified(self):
        project = self.sample()
        backup = self.root / "first.db"
        save_backup(self.db, backup)
        self.db.upsert_paper(title="新增记录")
        selection = prepare_tags(self.db, 0, [r for r in self.db.get_all_papers() if r["id"] == 1])
        restore_backup(self.db, backup)
        with self.assertRaisesRegex(ValueError, "更新"):
            apply_tags(self.db, selection, {project.tag}, project=project)
        self.assertFalse(self.db.tag_members("paper"))

    def test_archived_project_never_falls_back_to_other_projects_in_calendar(self):
        project = self.sample()
        self.w.projects_action.trigger()
        page = self.w.project_page
        page.sidebar.setCurrentRow(1)
        other = ProjectStore(self.db)
        other.save_project(replace(project, archived=True), project)
        other.save_project(Project(name="不相关的课题"))
        with patch("ui.project_calendar.ProjectCalendar") as dialog:
            page.calendar.click()
            dialog.assert_not_called()
        self.warning.assert_called_once()

    def test_import_batch_from_project_page_and_keep_only_one_copy(self):
        from ui.task_batch import TaskBatch
        project = self.sample()
        self.w.projects_action.trigger()
        page = self.w.project_page

        def accept(dialog):
            dialog.text.setPlainText("任务\t负责人\t截止日期\n准备汇报\t示例\t2026/12/22\n确认预算\t\t2026-12-20")
            dialog.save_button.click()
            return dialog.result()

        with patch.object(TaskBatch, "exec", accept):
            page.batch.click()
            self.assertEqual(page.project, project)
            self.assertIn("跳过 1", page.notes.text())
            self.assertEqual(len(page.rows), 4)
            page.batch.click()
            self.assertIn("跳过 2", page.notes.text())
            self.assertEqual(len(page.rows), 4)
