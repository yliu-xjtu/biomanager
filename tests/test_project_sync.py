"""Project links follow the library folder without modifying external file paths."""
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.folder_mapping import save_mappings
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
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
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

    def test_additional_links_move_with_library_and_do_not_invalidate_advanced_editor(self):
        store = AdvancedStore(self.db)
        shared = self.home / "资料 & 记录"
        external = str(self.root / "其他资料")
        current = self.store.save_project(Project(name="X", extra_folders=(external, str(shared))))
        with self.db.connection() as conn:
            raw = conn.execute("SELECT folders FROM project_extra_folders").fetchone()[0]
        self.assertIn(PREFIX + "资料 & 记录", raw)
        store.save("favorites.json", {"folders": []}, expected={})
        self.assertEqual(store.snapshot()["favorites.json"], {"folders": []})
        moved = self.home.rename(self.root / "relocated")
        snapshot = ProjectStore(Database(str(moved / "研究.db"))).snapshot()
        self.assertEqual(snapshot, ([replace(current, extra_folders=(external, str(moved / shared.name)))], []))

    def test_mapped_main_and_extra_paths_display_copy_and_open_locally_without_rewriting_links(self):
        remote = "/Users/other/Projects" if os.name == "nt" else r"D:\研究\项目"
        sep = "/" if os.name == "nt" else "\\"
        local = self.root / "mapped"
        local.mkdir()
        for folder in ("Reports", "Code", "Data"):
            (local / folder).mkdir()
        save_mappings(self.db, [(remote, str(local))])
        main, code, data = [remote + sep + name for name in ("Reports", "Code", "Data")]
        original = self.store.save_project(Project(name="Alpha", folder=main, extra_folders=(code,)))
        page = ProjectPage()
        self.addCleanup(page.deleteLater)
        page.bind(self.db)
        page.sidebar.setCurrentRow(1)
        self.assertIn(str(local / "Reports"), page.notes.text())
        actions = page.folder.menu().actions()
        self.assertEqual([a.data() for a in actions], [main, code])
        with patch("ui.project_page.QDesktopServices.openUrl", return_value=True) as launch:
            actions[1].trigger()
            self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), local / "Code")
        with patch.object(QApplication, "clipboard") as clipboard:
            page.copy_folder.menu().actions()[0].trigger()
            clipboard.return_value.setText.assert_called_once_with(str(local / "Reports"))
        editor = ProjectEditor(page, self.store, [], original)
        self.assertEqual(editor.folder.text(), str(local / "Reports"))
        self.assertEqual(editor.extra_folders.item(0).text(), str(local / "Code"))
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(local / "Data")) as browser:
            editor.add_folder.click()
            self.assertEqual(browser.call_args.args[2], str(local / "Reports"))
        editor.notes.setPlainText("no path rewrite")
        editor.save_button.click()
        changed = replace(original, extra_folders=(code, data), notes="no path rewrite")
        self.assertEqual(self.store.snapshot()[0], [changed])
        page.reload()
        self.assertEqual(page.project, changed)
        self.assertEqual(len(page.copy_folder.menu().actions()), 3)

    def test_locate_three_folders_from_separate_drives_and_keep_originals_on_other_devices(self):
        sources = (r"D:\Work", r"G:\Data", r"L:\Notes")
        project = self.store.save_project(Project(name="Project", folder=sources[0], extra_folders=sources[1:]))
        page = ProjectPage()
        self.addCleanup(page.deleteLater)
        page.bind(self.db)
        page.sidebar.setCurrentRow(1)
        targets = [self.root / "Documents", self.root / "Volume 2" / "Results", self.root / "Cloud" / "Ideas"]
        for index, target in enumerate(targets):
            target.mkdir(parents=True)
            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(target)):
                page.locate_folder.menu().actions()[index].trigger()
        for index, target in enumerate(targets):
            with patch.object(QApplication, "clipboard") as clipboard:
                page.copy_folder.menu().actions()[index].trigger()
                clipboard.return_value.setText.assert_called_once_with(str(target))
        self.assertEqual(self.store.snapshot()[0], [project])
        with patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "other-device")):
            page.reload()
            self.assertEqual([a.text().split(" · ")[-1] for a in page.folder.menu().actions()], list(sources))

    def test_legacy_absolute_folder_survives_metadata_edits_and_invalid_markers_fail_closed(self):
        original = self.store.save_project(Project(name="legacy", folder=str(self.home / "sub")))
        with self.db.connection() as conn:
            conn.execute("UPDATE research_projects SET folder=?", (original.folder,))
        self.assertEqual(self.store.snapshot()[0], [original])
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT folder FROM research_projects").fetchone()[0], original.folder)
        edited = self.store.save_project(replace(original, number="new"), original)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT folder FROM research_projects").fetchone()[0], original.folder)
        self.store.save_project(replace(edited, folder=str(self.home / "other")), edited)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT folder FROM research_projects").fetchone()[0], PREFIX + "other")
            conn.execute("UPDATE research_projects SET folder=?", (PREFIX + "../unsafe",))
        with self.assertRaises(ValueError):
            self.store.snapshot()

    def test_external_folders_stay_absolute_if_database_visits_their_parent(self):
        other = self.root / "other"
        other.mkdir()
        main, keep, remove = (str(other / name) for name in ("main", "keep", "remove"))
        local = str(self.home / "portable")
        self.store.save_project(Project(name="A", folder=main, extra_folders=(keep, local, remove)))
        save_backup(self.db, other / "copy.db")
        db = Database(str(other / "copy.db"))
        store = ProjectStore(db)
        project, = store.snapshot()[0]
        self.assertEqual(project.extra_folders, (keep, str(other / "portable"), remove))
        edited = store.save_project(replace(project, notes="new", short_name="B"), project)
        reordered = (str(other / "portable"), str(other / "new"), keep)
        changed = store.save_project(replace(edited, extra_folders=reordered), edited)
        self.assertEqual(store.snapshot()[0], [changed])
        save_backup(db, self.home / "returned.db")
        back = ProjectStore(Database(str(self.home / "returned.db")))
        returned, = back.snapshot()[0]
        self.assertEqual(returned.folder, main)
        self.assertEqual(returned.extra_folders, (local, str(self.home / "new"), keep))

    def test_first_folder_profile_does_not_invalidate_an_open_project_editor(self):
        project = self.store.save_project(Project(name="P"))
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE folder_profiles (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        edited = self.store.save_project(replace(project, notes="updated"), project)
        self.assertEqual(self.store.snapshot()[0], [edited])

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
