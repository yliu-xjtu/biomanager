"""Only synthetic data in isolated settings folders."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QWidget

from core import settings
from core.advanced_backup import export_backup, read_backup, restore_backup, snapshot
from core.directions import DirectionStore
from core.favorites import Favorites
from core.i18n import language, set_language
from core.ideas import Idea, IdeaStore
from db.advanced import AdvancedStore
from db.database import Database
from ui.advanced_backup import AdvancedBackupDialog, import_legacy, show_advanced_backup
from ui.directions import DirectionsPage
from ui.favorites import FavoritesPage
from ui.ideas import IdeasPage


class AdvancedBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "local"
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.config)))
        self.export = self.root / "advanced.json"
        self.original = self.root / "example.pdf"
        self.original.write_bytes(b"attachment body")
        self.empty = snapshot()

    def fill(self):
        Favorites("files").add(self.original, "论文")
        Favorites("folders").add(self.root)
        store = DirectionStore()
        group = store.add_direction("系统")
        store.add_student(group.id, "甲")
        student = store.add_student(group.id, "乙", "phd")
        store.reorder_student(student.id, -1)
        IdeaStore().save(Idea(title="Idea", note="note", analysis="analysis",
                              sources=(str(self.original), "https://example.org")))

    def test_migrate_and_undo_without_preferences_originals_or_library(self):
        self.fill()
        secret = self.config / "preferences.json"
        secret.write_text('{"token":"keep-private"}')
        db = self.config / "projects.db"
        db.write_bytes(b"project records")
        data = export_backup(self.export)
        self.assertEqual(read_backup(self.export), data)
        for private in (b"keep-private", db.read_bytes(), self.original.read_bytes()):
            self.assertNotIn(private, self.export.read_bytes())
        with patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "other")):
            self.assertEqual(snapshot(), self.empty)
            undo = restore_backup(data, expected=self.empty)
            self.assertEqual(Favorites("folders").entries[0].path, str(self.root))
            self.assertEqual(Favorites("files").entries[0].group, "论文")
            self.assertEqual([(s.name, s.degree) for s in DirectionStore().directions[0].students],
                             [("乙", "phd"), ("甲", "")])
            self.assertEqual(next(iter(IdeaStore().entries.values())).analysis, "analysis")
            self.assertEqual(read_backup(undo), self.empty)
            restore_backup(read_backup(undo), expected=data)
            self.assertEqual(snapshot(), self.empty)
        self.assertEqual(snapshot(), data)
        self.assertEqual(secret.read_text(), '{"token":"keep-private"}')
        self.assertEqual(db.read_bytes(), b"project records")
        self.assertEqual(self.original.read_bytes(), b"attachment body")

    def test_reject_invalid_backups_before_touching_local_data(self):
        self.fill()
        good = snapshot()
        invalid = [
            {**good, "../other.json": {}}, {**good, "format": "future"},
            {**good, "favorites.json": {"token": "unexpected"}},
            {**good, "favorites.json": {"folders": [{"path": 12}]}},
            {**good, "research_directions.json": {"directions": [{}]}},
            {**good, "research_ideas.json": {"ideas": [{"sources": ["file:///bad"]}]}},
        ]
        for item in invalid:
            with self.assertRaises(ValueError):
                restore_backup(item, expected=good)
        self.export.write_text('{"format":"wrong",' + json.dumps(good)[1:])
        with self.assertRaises(ValueError):
            read_backup(self.export)
        self.assertFalse((self.config / "backups").exists())
        self.assertEqual(snapshot(), good)

    def test_refuse_overwrite_symlinks_and_unexpected_local_fields(self):
        self.export.write_bytes(b"unrelated")
        with self.assertRaises(ValueError):
            export_backup(self.export)
        self.assertEqual(self.export.read_bytes(), b"unrelated")
        with self.assertRaises(ValueError):
            export_backup(self.config / "preferences.json")
        current = self.config / "favorites.json"
        current.write_text('{"token":"unrelated"}')
        with self.assertRaises(ValueError):
            snapshot()
        current.unlink()
        try:
            current.symlink_to(self.original)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ValueError):
            snapshot()

    def test_locked_changed_or_unwritable_data_cannot_be_replaced(self):
        self.fill()
        before = snapshot()
        lock = QLockFile(str(self.config / "research_ideas.json") + ".lock")
        self.assertTrue(lock.tryLock(0))
        try:
            with self.assertRaises(ValueError):
                restore_backup(self.empty, expected=before)
        finally:
            lock.unlock()
        with self.assertRaises(ValueError):
            restore_backup(self.empty, expected=self.empty)
        with patch.object(settings, "_write_file", side_effect=OSError("disk full")), self.assertRaises(OSError):
            restore_backup(self.empty, expected=before)
        self.assertEqual(snapshot(), before)

    def test_rollback_for_install_failure_with_or_without_previous_files(self):
        self.fill()
        before = snapshot()
        original_replace = Path.replace

        def fail_last(path, dest):
            if path.name == "research_ideas.json":
                raise OSError("failure")
            return original_replace(path, dest)

        with patch.object(Path, "replace", fail_last):
            with self.assertRaises(OSError):
                restore_backup(self.empty, expected=before)
            self.assertEqual(snapshot(), before)
            with patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "other")):
                with self.assertRaises(OSError):
                    restore_backup(before, expected=self.empty)
                self.assertEqual(snapshot(), self.empty)
                self.assertFalse((settings.config_dir() / "favorites.json").exists())

    def test_dialog_flushes_staged_edits_then_reloads_visible_pages_only_on_confirmation(self):
        export_backup(self.export)
        self.fill()
        window = QWidget()
        self.addCleanup(window.deleteLater)
        window._favorite_pages = {"files": FavoritesPage("files", window)}
        window.directions_page = DirectionsPage(window)
        window.ideas_page = IdeasPage(window)
        window.ideas_page.note.setPlainText("pending edit")
        self.assertTrue(window.ideas_page._timer.isActive())
        self.enterContext(patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.export), "")))
        self.enterContext(patch.object(QFileDialog, "getSaveFileName", return_value=(str(self.root / "backup"), "")))
        self.enterContext(patch.object(QMessageBox, "information"))
        question = self.enterContext(patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]))
        warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.addCleanup(set_language, language())
        set_language("en")

        def interact(dialog):
            self.assertIn("Saving", dialog.windowTitle())
            self.assertIn("Students 2", dialog.counts.text())
            dialog._export()
            saved = read_backup(self.root / "backup.json")
            self.assertEqual(saved["research_ideas.json"]["ideas"][0]["note"], "pending edit")
            dialog._restore()
            self.assertEqual(snapshot(), saved)
            self.assertEqual(question.call_args.args[-1], QMessageBox.No)
            dialog._restore()
            self.assertEqual(window.ideas_page.list.count(), 0)
            self.assertEqual(window._favorite_pages["files"].store.entries, [])
            self.assertEqual(window.directions_page.tree.topLevelItemCount(), 0)
            self.assertEqual(snapshot(), self.empty)
            self.assertIn("Students 0", dialog.counts.text())

        with patch.object(AdvancedBackupDialog, "exec", interact):
            show_advanced_backup(window)
        warning.assert_not_called()
        with patch.object(window.ideas_page, "finish_edit", return_value=False), patch.object(AdvancedBackupDialog, "exec") as show:
            show_advanced_backup(window)
            show.assert_not_called()
        warning.assert_called_once()

    def library_window(self):
        window = QWidget()
        self.addCleanup(window.deleteLater)
        window.db = Database(str(self.root / "current.db"))
        window._favorite_pages = {"files": FavoritesPage("files", window, db=window.db)}
        window.directions_page = DirectionsPage(window, db=window.db)
        window.ideas_page = IdeasPage(window, db=window.db)
        window._refresh_legacy_notice = Mock()
        self.question = self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.Yes))
        self.info = self.enterContext(patch.object(QMessageBox, "information"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        return window

    def test_legacy_import_is_explicit_preserves_old_data_and_refreshes_library_pages(self):
        self.fill()
        previous = snapshot()
        originals = {p: p.read_bytes() for p in self.config.glob("*.json")}
        window = self.library_window()
        store = AdvancedStore(window.db)
        dialog = AdvancedBackupDialog(window)
        self.assertEqual(dialog.location.text(), window.db.db_path)
        self.assertFalse(store.initialized())
        self.question.return_value = QMessageBox.No
        self.assertFalse(import_legacy(window))
        self.assertEqual(self.question.call_args.args[-1], QMessageBox.No)
        self.assertIn(window.db.db_path, self.question.call_args.args[2])
        self.assertFalse(store.initialized())
        self.question.return_value = QMessageBox.Yes
        dialog.legacy_button.click()
        self.warning.assert_not_called()
        self.assertEqual(store.snapshot(), previous)
        window._refresh_legacy_notice.assert_called_once()
        self.assertEqual(window.directions_page.tree.topLevelItemCount(), 1)
        self.assertEqual(window.directions_page.tree.topLevelItem(0).childCount(), 2)
        self.assertEqual(window.ideas_page.list.count(), 1)
        self.assertEqual(window._favorite_pages["files"].store.entries[0].path, str(self.original))
        self.assertEqual({p: p.read_bytes() for p in self.config.glob("*.json")}, originals)
        backups = list(self.root.glob("current_before_advanced_*.db"))
        self.assertEqual(len(backups), 1)
        self.assertFalse(AdvancedStore(Database(str(backups[0]))).initialized())
        # The old data remains available but cannot overwrite current records.
        IdeaStore().save(Idea(title="Legacy change"))
        self.assertFalse(import_legacy(window))
        self.assertEqual(self.question.call_count, 2)
        self.assertEqual(store.snapshot(), previous)

    def test_no_legacy_source_or_changed_preview_cannot_replace_library(self):
        window = self.library_window()
        self.assertFalse(import_legacy(window))
        self.question.assert_not_called()
        DirectionStore().add_direction("No students")
        store = AdvancedStore(window.db)

        def changed_local(*args):
            IdeaStore().save(Idea(title="From another window"))
            return QMessageBox.Yes

        self.question.side_effect = changed_local
        self.assertFalse(import_legacy(window))
        self.assertFalse(store.initialized())
        self.warning.assert_called_once()

        def changed_destination(*args):
            IdeaStore(window.db).save(Idea(title="Started here"))
            return QMessageBox.Yes

        self.question.side_effect = changed_destination
        self.assertFalse(import_legacy(window))
        self.assertEqual(next(iter(IdeaStore(window.db).entries.values())).title, "Started here")
        self.assertFalse(list(self.root.glob("current_before_advanced_*.db")))

    def test_json_export_and_restore_use_open_database_even_with_broken_local_files(self):
        self.fill()
        old_json = export_backup(self.export)
        (self.config / "favorites.json").write_text("broken")
        window = self.library_window()
        window.ideas_page.new_button.click()
        window.ideas_page.note.setPlainText("library only")
        target = self.root / "library-export.json"
        self.enterContext(patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")))
        self.enterContext(patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.export), "")))

        def interact(dialog):
            dialog._export()
            data = read_backup(target)
            self.assertEqual(data, AdvancedStore(window.db).snapshot())
            self.assertEqual(data["research_ideas.json"]["ideas"][0]["note"], "library only")
            self.assertEqual(data["favorites.json"], {})
            dialog._restore()
            self.assertEqual(AdvancedStore(window.db).snapshot(), old_json)
            self.assertEqual(window.ideas_page.note.toPlainText(), "note")
            self.assertEqual((self.config / "favorites.json").read_text(), "broken")
            undo = next(self.root.glob("current_before_advanced_*.db"))
            self.assertEqual(AdvancedStore(Database(str(undo))).snapshot(), data)
            self.assertIn(str(undo), self.info.call_args.args[2])

        with patch.object(AdvancedBackupDialog, "exec", interact):
            show_advanced_backup(window)
        self.warning.assert_not_called()
        window._refresh_legacy_notice.assert_called_once()

    def test_empty_json_and_window_switch_cannot_clear_or_redirect_current_data(self):
        export_backup(self.export)
        window = self.library_window()
        store = AdvancedStore(window.db)
        DirectionStore(window.db).add_direction("Existing")
        current = store.snapshot()
        dialog = AdvancedBackupDialog(window)
        self.enterContext(patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.export), "")))
        dialog._restore()
        self.question.assert_not_called()
        self.assertEqual(store.snapshot(), current)
        self.export.unlink()
        self.fill()
        export_backup(self.export)

        def switch(*args):
            window.db = Database(str(self.root / "other.db"))
            return QMessageBox.Yes

        self.question.side_effect = switch
        dialog._restore()
        self.assertEqual(self.warning.call_count, 2)
        self.assertEqual(store.snapshot(), current)
        self.assertFalse(AdvancedStore(window.db).initialized())
