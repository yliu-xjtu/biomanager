"""Verify portable path handling and isolation of shortcuts and ideas in separate libraries."""
import os
import unittest
from dataclasses import asdict, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.favorites import Entry, Favorites, local_path, parse_favorites, stored_path
from core.ideas import Idea, IdeaStore
from db.advanced import AdvancedStore
from db.backup import save_backup
from db.database import Database
from ui.favorites import FavoritesPage, _launch
from ui.idea_excerpt import can_excerpt
from ui.ideas import IdeasPage

FOREIGN = "/Users/me/paper.pdf" if os.name == "nt" else r"D:\work\paper.pdf"


class WorkflowStorageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "settings"
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.config)))
        self.db = Database(str(self.root / "library.db"))
        self.paper = self.root / "原件.pdf"
        self.paper.write_bytes(b"original")

    def page(self, widget):
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.close)
        return widget

    def seed(self, name, data):
        backend = AdvancedStore(self.db)
        backend.save(name, data, expected=backend.snapshot()[name])

    def test_only_drive_absolute_and_posix_paths_are_portable(self):
        self.assertIsInstance(stored_path(r"D:\work\paper.pdf"), PureWindowsPath)
        self.assertIsInstance(stored_path("D:/work/paper.pdf"), PureWindowsPath)
        self.assertIsInstance(stored_path("/Users/me/paper.pdf"), PurePosixPath)
        self.assertFalse(local_path(FOREIGN))
        self.assertFalse(can_excerpt(FOREIGN))
        self.assertTrue(local_path(str(self.paper)))
        self.assertEqual(Idea(sources=(FOREIGN,)).label(), "paper.pdf")
        invalid = ("//server/share", r"\\server\share", r"\\?\C:\data", r"/\server\share", "C:paper.pdf",
                   r"\rooted", "paper.pdf", "file://server/path", "\0")
        for path in invalid:
            with self.subTest(path=path):
                self.assertIsNone(stored_path(path))
                self.assertFalse(local_path(path))
                with self.assertRaises(ValueError):
                    Idea(sources=(path,))
                with self.assertRaises(ValueError):
                    parse_favorites({"files": [asdict(Entry("id", "name", path, ""))]}, "files")
        files = Favorites("files", self.db)
        with patch.object(files, "_check", side_effect=AssertionError):
            self.assertEqual(files.add([FOREIGN, *invalid]), ([], 0, len(invalid) + 1))
        with self.assertRaises(ValueError):
            IdeaStore(self.db).save(Idea(sources=(FOREIGN,)))

    def test_database_pages_preserve_siblings_and_never_write_legacy_files(self):
        pages = [self.page(FavoritesPage(kind, db=self.db)) for kind in ("files", "folders")]
        pages[0].add_paths([str(self.paper)])
        pages[1].add_paths([str(self.root)])
        ideas = self.page(IdeasPage(db=self.db))
        ideas.title.setText("共同讨论")
        ideas.note.setPlainText("有待验证")
        ideas._add_sources([str(self.paper)])
        self.assertTrue(ideas.finish_edit())
        self.assertEqual(Favorites("files", self.db).entries[0].path, str(self.paper))
        self.assertEqual(Favorites("folders", self.db).entries[0].path, str(self.root))
        saved, = IdeaStore(self.db).entries.values()
        self.assertEqual((saved.note, saved.sources), ("有待验证", (str(self.paper),)))
        other = Database(str(self.root / "other.db"))
        self.assertFalse(IdeaStore(other).entries)
        self.assertFalse(Favorites("files", other).entries)
        for name in ("favorites.json", "research_ideas.json"):
            self.assertFalse((self.config / name).exists())

    def test_stale_writers_and_failed_commits_leave_saved_and_visible_data_alone(self):
        stale_files = Favorites("files", self.db)
        files = Favorites("files", self.db)
        files.add(self.paper)
        with self.assertRaises(ValueError):
            stale_files.add(self.paper)
        self.assertFalse(stale_files.entries)
        stale_ideas = IdeaStore(self.db)
        ideas = IdeaStore(self.db)
        original = Idea(title="Original")
        ideas.save(original)
        with self.assertRaises(ValueError):
            stale_ideas.save(Idea(title="Conflict"))
        with patch.object(AdvancedStore, "save", side_effect=OSError):
            with self.assertRaises(OSError):
                files.remove([files.entries[0].id])
            with self.assertRaises(OSError):
                ideas.save(replace(original, note="Edit"))
        self.assertEqual(files.entries, Favorites("files", self.db).entries)
        self.assertEqual(ideas.entries, IdeaStore(self.db).entries)
        self.assertEqual(ideas.entries[original.id], original)

    def test_switch_reuses_pages_without_old_filters_selection_or_pending_writes(self):
        favorites = self.page(FavoritesPage("files", db=self.db))
        favorites.add_paths([str(self.paper)])
        favorites.search.setText("原件")
        favorites.table.selectRow(0)
        ideas = self.page(IdeasPage(db=self.db))
        ideas.title.setText("old")
        ideas._add_sources([str(self.paper)])
        ideas.search.setText("old")
        ideas.note.setPlainText("pending")
        self.assertTrue(ideas.finish_edit())
        destination = self.root / "second device"
        destination.mkdir()
        save_backup(self.db, destination / "library.db")
        other = Database(str(destination / "library.db"))
        other_ideas = IdeaStore(other)
        old, = other_ideas.entries.values()
        other_ideas.save(replace(old, title="new", note="different"))
        favorites.db = ideas.db = other
        with patch.object(AdvancedStore, "save", side_effect=AssertionError):
            favorites.reload()
            self.assertTrue(ideas.reload())
            self.assertTrue(ideas.finish_edit())
        self.assertEqual(favorites.search.text(), "")
        self.assertFalse(favorites.selected())
        self.assertEqual(ideas.search.text(), "")
        self.assertEqual((ideas.title.text(), ideas.note.toPlainText()), ("new", "different"))
        self.assertFalse(ideas._timer.isActive())
        moved = str(destination / self.paper.name)
        self.assertEqual((favorites.rows[0].path, ideas.materials.item(0).text()), (moved, moved))
        self.assertFalse(Path(moved).exists())
        ideas.note.setPlainText("new edit")
        self.assertTrue(ideas.finish_edit())
        self.assertEqual(IdeaStore(self.db).entries[old.id].note, "pending")
        self.assertEqual(IdeaStore(other).entries[old.id].note, "new edit")

    def test_switch_to_unreadable_library_never_displays_previous_records(self):
        ideas = self.page(IdeasPage(db=self.db))
        ideas.title.setText("Private")
        ideas._add_sources([str(self.paper)])
        ideas.db = Database(str(self.root / "other.db"))
        with patch.object(AdvancedStore, "snapshot", side_effect=OSError):
            self.assertFalse(ideas.reload())
        self.assertFalse(ideas.editor.isEnabled())
        self.assertFalse(ideas.title.text())
        self.assertFalse(ideas.list.count())
        self.assertFalse(ideas.materials.count())
        self.assertFalse(IdeaStore(ideas.db).entries)

    def test_foreign_shortcut_is_never_probed_and_local_link_preserves_shared_path(self):
        shortcut = Entry("id", "My paper", FOREIGN, "Lab")
        self.seed("favorites.json", {"files": [asdict(shortcut)]})
        page = self.page(FavoritesPage("files", db=self.db))
        page.store.edit(shortcut.id, name="Alias", group="Lab", path=FOREIGN)
        page.reload()
        with patch("ui.favorites.os.path.isfile", side_effect=AssertionError), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
                patch("ui.favorites.QDesktopServices.openUrl") as launch:
            self.assertFalse(_launch(FOREIGN, False))
            page.open_entry(page.rows[0])
            launch.assert_not_called()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.paper), "")):
            page.open_entry(page.rows[0])
        saved, = Favorites("files", self.db).entries
        self.assertEqual(saved, replace(shortcut, name="Alias"))
        self.assertEqual(page.table.item(0, 2).text(), str(self.paper))
        with patch("ui.favorites.QDesktopServices.openUrl", return_value=True) as launch:
            page.open_entry(page.rows[0])
            self.assertEqual(launch.call_args.args[0].toLocalFile(), str(self.paper))
        # Deliberate shared edits are separate from locating a file on one computer.
        new = self.root / "other.pdf"
        new.touch()
        page.store.edit(shortcut.id, name="Alias", group="Lab", path=str(new))
        self.assertEqual(Favorites("files", self.db).entries, [replace(saved, path=str(new))])

    def test_foreign_source_survives_note_edits_and_relink_preserves_other_sources(self):
        link = "https://example.org"
        idea = Idea(sources=(link, FOREIGN))
        self.seed("research_ideas.json", {"ideas": [{**asdict(idea), "sources": list(idea.sources)}]})
        page = self.page(IdeasPage(db=self.db))
        page.materials.setCurrentRow(1)
        self.assertFalse(page.excerpt.isEnabled())
        self.assertFalse(page.reveal.isEnabled())
        self.assertTrue(page.relink_file.isVisible())
        with patch("ui.ideas.os.path.exists", side_effect=AssertionError), patch.object(QMessageBox, "warning") as warning:
            page._open()
            warning.assert_called_once()
        page.note.setPlainText("Keep")
        self.assertTrue(page.finish_edit())
        self.assertEqual(IdeaStore(self.db).entries[idea.id].sources, idea.sources)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.paper), "")):
            page.relink_file.trigger()
        saved = IdeaStore(self.db).entries[idea.id]
        self.assertEqual((saved.note, saved.sources), ("Keep", (link, str(self.paper))))
        self.assertEqual(self.paper.read_bytes(), b"original")
