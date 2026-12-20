"""Check the advanced tabs after importing in one language and opening in another."""
import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QLocale
from PySide6.QtWidgets import QApplication

from core.favorites import Favorites
from core.i18n import language, set_language
from core.ideas import STAGES, IdeaStore
from db.database import Database
from db.projects import Project, ProjectStore
from ui.achievement_report import AchievementReport
from ui.favorites import LABELS, FavoritesPage
from ui.idea_analysis import IdeaAnalysisDialog
from ui.idea_excerpt import _Excerpt
from ui.ideas import IdeasPage
from ui.project_calendar import ProjectCalendar
from ui.project_editors import ProjectEditor, TaskEditor
from ui.project_page import ProjectPage
from ui.task_batch import TaskBatch


class WorkflowLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "settings")))
        self.addCleanup(set_language, language())
        set_language("en")

    def widget(self, widget):
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.close)
        return widget

    def test_shortcut_labels_follow_locale_but_paths_and_groups_do_not(self):
        folder = self.root / "研究资料"
        folder.mkdir()
        page = self.widget(FavoritesPage("folders"))
        self.assertEqual(LABELS["folders"], "Favorite Folders")
        self.assertEqual(page.add_button.text(), "Add folder…")
        self.assertEqual(page.table.horizontalHeaderItem(2).text(), "Path")
        page.add_paths([str(folder)])
        self.assertIn("Saved locally", page.hint.text())
        entry, = page.selected()
        page.store.regroup([entry.id], "未分组")
        page.reload()
        page.group.setCurrentIndex(page.group.findData("未分组"))
        self.assertEqual(page.rows[0].name, "研究资料")
        set_language("zh")
        self.assertEqual(LABELS["folders"], "常用文件夹")
        saved, = Favorites("folders").entries
        self.assertEqual((saved.group, saved.path), ("未分组", str(folder)))

    def test_idea_stages_search_and_round_trip(self):
        page = self.widget(IdeasPage())
        page.title.setText("未命名想法")
        page.note.setPlainText("进行中")
        page.stage.setCurrentIndex(1)
        self.assertEqual(page.stage.currentText(), "In progress")
        self.assertTrue(page.finish_edit())
        self.assertIn("未命名想法\nIn progress", page.list.item(0).text())
        page.search.setText("想法 In progress")
        self.assertEqual(page.list.count(), 1)
        page.search.clear()
        page.close()
        saved, = IdeaStore().entries.values()
        self.assertEqual((saved.stage, saved.note, saved.title), (STAGES[1], "进行中", "未命名想法"))
        set_language("zh")
        copy = self.widget(IdeasPage())
        self.assertEqual(copy.stage.currentText(), "进行中")
        self.assertEqual(copy.title.text(), saved.title)

    def test_source_and_analysis_text_stays_verbatim(self):
        dialog = self.widget(IdeaAnalysisDialog(None, "论文", "草稿", "此前分析"))
        self.assertEqual(dialog.windowTitle(), "Research idea · Analysis")
        self.assertEqual(dialog.preview.toPlainText(), "论文\n\n草稿")
        self.assertEqual(dialog.result_edit.toPlainText(), "此前分析")
        excerpt = self.widget(_Excerpt(None, "研究.txt", text="研究正文"))
        self.assertEqual(excerpt.windowTitle(), "Excerpt · 研究.txt")
        self.assertEqual(excerpt.view.toPlainText(), "研究正文")

    def test_projects_edit_validation_and_task_status(self):
        db = Database(str(self.root / "projects.db"))
        store = ProjectStore(db)
        editor = self.widget(ProjectEditor(None, store, []))
        editor.accept()
        self.assertEqual(editor.error.text(), "Enter a project name.")
        project = store.save_project(Project(name="任务"))
        dialog = self.widget(TaskEditor(None, store, project))
        self.assertEqual(dialog.due.locale().language(), QLocale.English)
        batch = self.widget(TaskBatch(None, store, project))
        batch.text.setPlainText("任务\t负责人\t截止日期\n已完成\t张三\t2026-02-30")
        batch.accept()
        self.assertIn("Line 2", batch.status.text())
        batch.text.setPlainText("任务\t负责人\t截止日期\n已完成\t张三\t2026-02-28")
        batch.accept()
        task, = batch.saved
        self.assertEqual((task.title, task.owner, task.due), ("已完成", "张三", "2026-02-28"))
        page = self.widget(ProjectPage())
        with patch("ui.project_page._day", return_value=date(2026, 3, 1)):
            page.bind(db)
        self.assertEqual(page.state.itemText(1), "Overdue (1)")
        self.assertEqual(page.table.item(0, 4).text(), "1 day overdue")
        self.assertEqual(page.table.item(0, 0).text(), task.title)
        calendar = self.widget(ProjectCalendar(None, db, [project], [task], page.today))
        self.assertEqual(calendar.table.horizontalHeaderItem(0).text(), "Due date")
        self.assertEqual(calendar.table.item(0, 1).text(), project.name)

    def test_annual_report_translates_headers_and_keeps_values(self):
        db = Database(str(self.root / "report.db"))
        paper_id = db.upsert_paper(title="已完成", authors="作者", year=2024)
        report = self.widget(AchievementReport(None, db, 0, [{"id": paper_id}], []))
        self.assertEqual(report.summary.labels, ["Year", "Papers", "Total"])
        self.assertEqual(report.detail.rows[0], ("Papers", 2024, "已完成", "作者"))
        self.assertEqual(report.groups[0][0]["title"], "已完成")
