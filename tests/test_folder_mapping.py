"""Switch real UI profiles against one library and isolated computer preferences."""
import os
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from core.directions import DirectionStore
from core.favorites import Favorites
from core.folder_mapping import (
    FolderMap,
    folder_map,
    read_mappings,
    save_mappings,
    select_profile,
)
from core.ideas import Idea, IdeaStore
from db.database import Database
from db.folder_profiles import delete_profile, profiles, save_profile
from db.projects import Project, ProjectStore
from ui.folder_mapping import FolderMappingDialog, configure_folders
from ui.main_window import MainWindow
from ui.project_editors import ProjectEditor


class FolderMappings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.device("A"))
        self.db = Database(str(self.root / "work.db"))
        self.source = self.root / "Project"
        self.local = self.root / "Working"
        self.other = self.root / "Elsewhere"
        for folder in (self.source, self.local, self.other):
            folder.mkdir()
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))

    def device(self, name):
        return patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / name))

    def widget(self, widget):
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        return widget

    def test_cross_drive_both_ways_specific_child_wins_and_unsafe_suffix_never_rebased(self):
        links = (("/Users/me/Research", "D:/Projects"),
                 ("/Users/me/Research/Docs", "E:/年度报告"),
                 ("/Users/me/Research/Code", "F:/Source"))
        mapper = FolderMap.build("D:/Library", links)
        for suffix, expected in (("Demo", r"D:\Projects\Demo"), ("Docs/报告", r"E:\年度报告\报告"),
                                 ("Code/demo", r"F:\Source\demo")):
            path = f"/Users/me/Research/{suffix}"
            self.assertEqual(mapper.local(path), expected)
            self.assertEqual(mapper.shared(expected), path)
        self.assertEqual(mapper.shared("d:/PROJECTS/new"), "/Users/me/Research/new")
        for path in ("/Users/me/Research2027", "/Users/me/Research/../unsafe", "/Users/me/Research/CON.txt",
                     "/Users/me/Research/%2e%2e/paper", "https://example.org/", "D:relative", r"\\server\share"):
            self.assertEqual(mapper.local(path), path)
        for pairs in ((("relative", "D:/Work"),), (("C:/work", "/local"), ("C:/WORK", "/other")),
                      (("C:/work", "/other"), ("D:/docs", "/other"))):
            with self.assertRaises(ValueError):
                FolderMap.build("/library", pairs)

    def test_two_computers_choose_independently_and_switching_never_writes_the_shared_library(self):
        path = str(self.source)
        first = save_profile(self.db, "办公室 Mac", [(path, str(self.local))])
        second = save_profile(self.db, "家里 Windows", [(path, str(self.other))])
        original = Path(self.db.db_path).read_bytes()
        select_profile(self.db, first.id)
        with self.device("B"):
            self.assertIsNone(folder_map(self.db).profile)
            select_profile(self.db, second.id)
            self.assertEqual(folder_map(self.db).local(path), str(self.other))
        self.assertEqual(folder_map(self.db).local(path), str(self.local))
        with self.device("B"):
            self.assertEqual(folder_map(self.db).profile, second)
        self.assertEqual(Path(self.db.db_path).read_bytes(), original)
        another = Database(str(self.root / "second.db"))
        self.assertIsNone(folder_map(another).profile)
        stale = read_mappings(self.db)
        select_profile(self.db, second.id)
        with self.assertRaises(ValueError):
            save_mappings(self.db, [], expected=stale)
        delete_profile(self.db, second)
        self.assertIsNone(folder_map(self.db).profile)
        self.assertEqual(profiles(self.db), (first,))

    def test_library_round_trip_preserves_each_choice_and_syncs_student_and_project_changes(self):
        office = save_profile(self.db, "Office", [("/work/alpha", str(self.source))])
        select_profile(self.db, office.id)
        original = ProjectStore(self.db).save_project(
            Project(name="Alpha", folder="/work/alpha", extra_folders=("/data/alpha",)))
        group = DirectionStore(self.db)
        student = group.add_student(group.add_direction("Research").id, "Alice", "undergrad")
        peer_db = self.root / "home" / "work.db"
        peer_db.parent.mkdir()
        shutil.copyfile(self.db.db_path, peer_db)
        with self.device("B"):
            peer = Database(str(peer_db))
            self.assertIsNone(folder_map(peer).profile)
            home = save_profile(peer, "Home", [])
            select_profile(peer, home.id)
            save_mappings(peer, [("/work/alpha", "D:/Labs"), ("/data/alpha", "F:/Reports")])
            store = ProjectStore(peer)
            project = store.snapshot()[0][0]
            self.assertEqual(project, original)
            changed = store.save_project(replace(project, notes="Revised at home"), project)
            DirectionStore(peer).edit_student(student.id, "archived", True)
        shutil.copyfile(peer_db, self.db.db_path)
        returned = Database(self.db.db_path)
        self.assertEqual(read_mappings(returned).profile, office)
        self.assertEqual(folder_map(returned).local(changed.folder), str(self.source))
        self.assertEqual(ProjectStore(returned).snapshot()[0], [changed])
        self.assertEqual(DirectionStore(returned).directions[0].students, (replace(student, archived=True),))
        with self.device("B"):
            mapper = read_mappings(Database(str(peer_db)))
            self.assertEqual(mapper.profile.id, home.id)
            self.assertEqual([mapper.local(link) for link in changed.folders], [r"D:\Labs", r"F:\Reports"])

    def test_create_rename_map_and_remove_in_settings(self):
        project = ProjectStore(self.db).save_project(Project(name="A", folder=str(self.source)))
        dialog = self.widget(FolderMappingDialog(None, self.db, read_mappings(self.db)))
        self.assertFalse(dialog.choose.isEnabled())
        with patch.object(QInputDialog, "getText", return_value=("Desk", True)):
            dialog.create.click()
        self.assertEqual(dialog.selector.currentText(), "Desk")
        dialog.source.setCurrentText(project.folder)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.local)):
            dialog.choose.click()
        mapping = folder_map(self.db)
        self.assertEqual(mapping.local(project.folder), str(self.local))
        with patch.object(QInputDialog, "getText", return_value=("Office", True)):
            dialog.rename.click()
        self.assertEqual(folder_map(self.db).profile.id, mapping.profile.id)
        self.assertEqual(dialog.selector.currentText(), "Office")
        dialog.selector.setCurrentIndex(0)
        self.assertEqual(folder_map(self.db).local(project.folder), project.folder)
        dialog.selector.setCurrentIndex(1)
        dialog.table.selectRow(0)
        dialog.remove.click()
        self.assertFalse(folder_map(self.db).pairs)
        with patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]):
            dialog.delete.click()
            self.assertEqual(len(profiles(self.db)), 1)
            dialog.delete.click()
        self.assertFalse(profiles(self.db))
        self.assertEqual(ProjectStore(self.db).snapshot()[0], [project])
        self.assertTrue(self.source.exists() and self.local.exists())
        self.warning.assert_not_called()

    def test_quick_switch_refreshes_project_favorites_and_ideas_and_preserves_original_on_edit(self):
        shortcut = Favorites("folders", self.db).add(self.source)[0][0]
        idea = Idea(title="Research", sources=(str(self.source),))
        IdeaStore(self.db).save(idea)
        profile = save_profile(self.db, "B", [(shortcut.path, str(self.local))])
        w = self.widget(MainWindow(self.db, self.db.db_path))
        w.favorite_actions["folders"].trigger()
        folders = w._favorite_pages["folders"]
        w.projects_action.trigger()
        w.ideas_action.trigger()
        menu = w.folder_profiles_menu
        menu.aboutToShow.emit()
        next(action for action in menu.actions() if action.text() == "B").trigger()
        self.assertEqual(folder_map(self.db).profile, profile)
        self.assertEqual(folders.table.item(0, 2).text(), str(self.local))
        self.assertEqual(w.ideas_page.materials.item(0).text(), str(self.local))
        folders.table.selectRow(0)
        with patch.object(QApplication, "clipboard") as clipboard:
            folders.copy_paths()
            clipboard.return_value.setText.assert_called_once_with(str(self.local))
        self.assertEqual(folders.store.add(self.local)[1], 1)
        self.assertEqual(folders.store.matching_ids([self.local]), {shortcut.id})

        def save(dialog):
            self.assertEqual(dialog.folder.text(), str(self.local))
            dialog.save_button.click()

        with patch.object(ProjectEditor, "exec", save):
            w._project_from_folder(shortcut)
        self.assertEqual(w.project_page.project.folder, shortcut.path)
        w.ideas_page.search.setText(self.local.name)
        self.assertEqual(w.ideas_page.list.count(), 1)
        menu.aboutToShow.emit()
        menu.actions()[0].trigger()
        self.assertEqual(w.ideas_page.list.count(), 0)
        w.ideas_page.search.clear()
        self.assertEqual(folders.table.item(0, 2).text(), shortcut.path)
        self.assertEqual(w.ideas_page.materials.item(0).text(), shortcut.path)
        self.assertEqual(w.project_page.mapper.local(shortcut.path), shortcut.path)
        self.assertEqual(Favorites("folders", self.db).entries[0], shortcut)
        self.assertEqual(IdeaStore(self.db).entries[idea.id], idea)
        self.warning.assert_not_called()

    def test_one_folder_can_stay_at_original_location_after_mapping_parent(self):
        child = self.source / "Docs"
        child.mkdir()
        save_mappings(self.db, [(str(self.source), str(self.local))])
        dialog = self.widget(FolderMappingDialog(None, self.db, read_mappings(self.db)))
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(child)):
            self.assertTrue(configure_folders(dialog, self.db, str(child)))
        self.assertEqual(folder_map(self.db).local(str(child)), str(child))
        self.assertEqual(folder_map(self.db).local(str(self.source / "Code")), str(self.local / "Code"))

    def test_new_links_never_silently_open_the_other_copy_after_mapping_a_parent(self):
        child = self.source / "Docs"
        child.mkdir()
        (self.local / "Docs").mkdir()
        save_mappings(self.db, [(str(self.source), str(self.local))])
        with self.assertRaises(ValueError):
            Favorites("folders", self.db).add(child)
        with self.assertRaises(ValueError):
            IdeaStore(self.db).save(Idea(title="Test", sources=(str(child),)))
        editor = self.widget(ProjectEditor(None, ProjectStore(self.db), []))
        editor.name.setText("Demo")
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(child)):
            editor.add_folder.click()
        self.assertEqual(editor.extra_folders.count(), 0)
        self.assertTrue(editor.error.isVisible())
        editor.folder.setText(str(child))
        editor.save_button.click()
        self.assertIsNone(editor.saved)
        self.assertFalse(ProjectStore(self.db).snapshot()[0])
        self.assertFalse(Favorites("folders", self.db).entries)
        self.assertFalse(IdeaStore(self.db).entries)
        save_mappings(self.db, [(str(self.source), str(self.local)), (str(child), str(child))])
        added = Favorites("folders", self.db).add(child)[0][0]
        self.assertEqual(folder_map(self.db).local(added.path), str(child))

    def test_new_local_shortcuts_and_editing_names_preserve_other_computers_paths(self):
        key = r"G:\Lab" if os.name != "nt" else "/Users/lab"
        sub = self.local / "Archive"
        sub.mkdir()
        save_mappings(self.db, [(key, str(self.local))])
        entries = Favorites("folders", self.db)
        shortcut = entries.add(sub)[0][0]
        expected = key + (r"\Archive" if os.name != "nt" else "/Archive")
        self.assertEqual(shortcut.path, expected)
        entries.edit(shortcut.id, name="History", path=str(sub), group="Lab")
        with self.device("other"):
            self.assertEqual(Favorites("folders", self.db).entries,
                             [replace(shortcut, name="History", group="Lab")])
