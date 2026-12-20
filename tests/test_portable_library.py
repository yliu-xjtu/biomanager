"""Move one closed library between computers with separate, unrelated preferences."""
import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.directions import DirectionStore
from core.favorites import Favorites
from core.ideas import Idea, IdeaStore
from core.settings import read_preferences, write_preferences
from db.advanced import AdvancedStore
from db.database import Database
from db.projects import Project, ProjectStore, Task
from ui.main_window import MainWindow


class PortableLibraryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "profile-a")))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.enterContext(patch.object(QMessageBox, "information"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.critical = self.enterContext(patch.object(QMessageBox, "critical"))
        self.options = dict.fromkeys(("show_folders", "show_files", "show_ideas", "show_projects", "show_directions"), True)
        self.first = self.root / "work" / "成果.db"
        self.first.parent.mkdir()

    def window(self, path):
        db = Database(str(path))
        win = MainWindow(db, db.db_path)
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.close)
        win.show()
        self.app.processEvents()
        return win

    def test_one_time_migration_and_closed_file_round_trip(self):
        write_preferences({**self.options, "api_key": "local-preference-only"})
        folder = self.first.parent / "素材"
        folder.mkdir()
        source = folder / "note.md"
        source.write_text("original file content", encoding="utf-8")
        Favorites("folders").add(folder)
        Favorites("files").add(source)
        roster = DirectionStore()
        group = roster.add_direction("方向一")
        roster.add_student(group.id, "学生甲", "master")
        student = roster.add_student(group.id, "学生乙", "phd")
        roster.reorder_student(student.id, -1)
        IdeaStore().save(Idea(title="记录", sources=(str(source),)))
        a = self.window(self.first)
        self.assertTrue(a.legacy_notice.isVisible())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            a.import_legacy_button.click()
        self.assertFalse(AdvancedStore(a.db).initialized())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            a.import_legacy_button.click()
        self.assertFalse(a.legacy_notice.isVisible())
        self.assertEqual(a.ideas_page.title.text(), "记录")
        self.assertEqual(a.directions_page.tree.topLevelItemCount(), 1)
        projects = ProjectStore(a.db)
        project = projects.save_project(Project(name="课题", folder=str(folder)))
        projects.save_task(Task(project_id=project.id, title="校核"))
        a.ideas_page.note.setPlainText("关闭前输入")
        self.assertTrue(a.close())
        self.assertNotIn(b"local-preference-only", self.first.read_bytes())
        self.assertNotIn(b"original file content", self.first.read_bytes())
        self.assertEqual(next(iter(IdeaStore().entries.values())).note, "")

        second = self.root / "another computer" / "成果.db"
        second.parent.mkdir()
        shutil.copyfile(self.first, second)
        with patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "profile-b")):
            self.assertNotIn("api_key", read_preferences())
            write_preferences(self.options)
            b = self.window(second)
            self.assertFalse(b.legacy_notice.isVisible())
            self.assertEqual(b.ideas_page.note.toPlainText(), "关闭前输入")
            moved = second.parent / "素材"
            self.assertFalse(moved.exists())
            self.assertEqual(b._favorite_pages["folders"].store.entries[0].path, str(moved))
            self.assertEqual(b._favorite_pages["files"].store.entries[0].path, str(moved / "note.md"))
            self.assertEqual(b.ideas_page.materials.item(0).text(), str(moved / "note.md"))
            students = DirectionStore(b.db).directions[0].students
            self.assertEqual([(s.name, s.degree) for s in students], [("学生乙", "phd"), ("学生甲", "master")])
            projects, tasks = ProjectStore(b.db).snapshot()
            self.assertEqual((projects[0].folder, tasks[0].title), (str(moved), "校核"))
            b.ideas_page.note.setPlainText("另一台设备")
            self.assertTrue(b.close())

        shutil.copyfile(second, self.first)
        again = self.window(self.first)
        self.assertFalse(again.legacy_notice.isVisible())
        self.assertEqual(again.ideas_page.note.toPlainText(), "另一台设备")
        self.assertEqual(again._favorite_pages["files"].store.entries[0].path, str(source))
        self.warning.assert_not_called()
        self.critical.assert_not_called()

    def test_pending_idea_is_saved_before_backup_and_switch_or_blocks_on_failure(self):
        write_preferences(self.options)
        win = self.window(self.first)
        other = self.root / "second.db"
        Database(str(other))
        backup = self.root / "copy.db"
        win.ideas_page.note.setPlainText("草稿")
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(backup), "")):
            win._backup_database()
        self.assertEqual(next(iter(IdeaStore(db=Database(str(backup))).entries.values())).note, "草稿")
        win.ideas_page.note.setPlainText("草稿改动")
        with patch.object(win.ideas_page.store, "save", side_effect=OSError):
            win._switch_database(str(other))
            self.assertEqual(win.db_path, str(self.first))
            self.assertEqual(win.ideas_page.note.toPlainText(), "草稿改动")
        win._switch_database(str(other))
        self.assertEqual(win.ideas_page.note.toPlainText(), "")
        self.assertFalse(AdvancedStore(win.db).initialized())
        win._switch_database(str(self.first))
        self.assertEqual(win.ideas_page.note.toPlainText(), "草稿改动")
        self.critical.assert_not_called()
