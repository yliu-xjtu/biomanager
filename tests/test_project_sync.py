"""Project links follow the library folder without modifying external file paths."""
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.sync_paths import PREFIX
from db.advanced import AdvancedStore
from db.backup import restore_backup, save_backup
from db.database import Database
from db.projects import Project, ProjectStore, Task
from ui.project_editors import ProjectEditor
from ui.project_page import ProjectPage


class ProjectSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "library one"
        self.home.mkdir()
        self.db = Database(str(self.home / "研究.db"))
        self.store = ProjectStore(self.db)

    def test_move_library_and_edit_archive_and_concurrent_task_checks(self):
        work = self.home / "项目 #一" / "材料"
        work.mkdir(parents=True)
        original = self.store.save_project(Project(name="计划", short_name="XJ", folder=str(work), notes=str(work)))
        external = self.store.save_project(Project(name="其他", folder=str(self.root / "library one-more")))
        with self.db.connection() as conn:
            saved = dict(conn.execute("SELECT name,folder FROM research_projects"))
        self.assertEqual(saved, {original.name: PREFIX + "项目 #一/材料", external.name: external.folder})

        moved = self.home.rename(self.root / "第二台电脑")
        db = Database(str(moved / "研究.db"))
        store = ProjectStore(db)
        peer = ProjectStore(db)
        current = replace(original, folder=str(moved / "项目 #一" / "材料"))
        self.assertEqual(store.snapshot(), ([current, external], []))
        tasks = store.add_tasks(current, [Task(project_id=current.id, title="核对")])
        edited = peer.save_project(replace(current, folder=str(moved)), current)
        with self.assertRaisesRegex(ValueError, "刷新"):
            store.save_project(replace(current, notes="stale"), current)
        with self.assertRaisesRegex(ValueError, "刷新"):
            store.add_tasks(current, [Task(project_id=current.id, title="stale")])
        archived = store.save_project(replace(edited, archived=True), edited)
        self.assertEqual(peer.snapshot(), ([archived, external], tasks))
        self.assertEqual(store.save_project(edited, archived), edited)

    def test_legacy_absolute_folder_is_read_only_until_saved_and_invalid_markers_fail_closed(self):
        original = self.store.save_project(Project(name="legacy", folder=str(self.home / "sub")))
        with self.db.connection() as conn:
            conn.execute("UPDATE research_projects SET folder=?", (original.folder,))
        self.assertEqual(self.store.snapshot()[0], [original])
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT folder FROM research_projects").fetchone()[0], original.folder)
        self.store.save_project(replace(original, number="new"), original)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT folder FROM research_projects").fetchone()[0], PREFIX + "sub")
            conn.execute("UPDATE research_projects SET folder=?", (PREFIX + "../unsafe",))
        with self.assertRaises(ValueError):
            self.store.snapshot()

    def test_first_use_of_advanced_features_does_not_hide_a_restore(self):
        project = self.store.save_project(Project(name="Project"))
        prepared = self.root / "prepared.db"
        save_backup(self.db, prepared)
        upgraded = Database(str(prepared))
        advanced = AdvancedStore(upgraded)
        advanced.save("favorites.json", {"files": []}, expected={})
        restore_backup(self.db, prepared)
        with self.assertRaisesRegex(ValueError, "刷新"):
            self.store.save_project(replace(project, archived=True), project)
        self.assertEqual(ProjectStore(self.db).snapshot(), ([project], []))

    def test_first_use_of_advanced_features_keeps_open_project_editor_valid(self):
        project = self.store.save_project(Project(name="Project"))
        advanced = AdvancedStore(self.db)
        advanced.save("favorites.json", {"folders": []}, expected={})
        edited = self.store.save_project(replace(project, number="2", short_name="P"), project)
        self.assertEqual(self.store.snapshot(), ([edited], []))
        self.assertEqual(advanced.snapshot()["favorites.json"], {"folders": []})

    def test_foreign_folder_is_preserved_without_probing_it_or_starting_a_picker_there(self):
        other_path = "/Users/other/Projects" if os.name == "nt" else r"D:\研究\项目"
        original = self.store.save_project(Project(name="Foreign", folder=other_path))
        page = ProjectPage()
        self.addCleanup(page.deleteLater)
        page.bind(self.db)
        page.sidebar.setCurrentRow(1)
        self.assertEqual(page.project, original)
        with patch("ui.project_page.os.path.isdir") as probe, patch.object(QMessageBox, "warning") as warn:
            page.open_folder()
        probe.assert_not_called()
        warn.assert_called_once()
        editor = ProjectEditor(page, self.store, [], original)
        with patch.object(QFileDialog, "getExistingDirectory", return_value="") as browser:
            editor.browse_button.click()
        self.assertEqual(browser.call_args.args[2], "")
        self.assertEqual(editor.folder.text(), other_path)
