"""使用隔离的 SQLite 库核对三类批量打标、撤销和对话框。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from db.batch_tags import apply_tags, prepare_tags
from db.database import Database
from ui.batch_tags import BatchTagsDialog

KINDS = ("paper", "patent", "software")


class TagBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "test.db"))
        for kind in KINDS:
            for i in range(1, 4):
                rid = getattr(self.db, "upsert_" + kind)(title=f"{kind} {i}")
                getattr(self.db, f"set_{kind}_tags")(rid, ["保留", "现有"] if i != 2 else ["保留"])

    def read(self, tab=0):
        return getattr(self.db, f"get_all_{KINDS[tab]}s")()

    def selection(self, tab=0, size=2):
        return prepare_tags(self.db, tab, sorted(self.read(tab), key=lambda r: r["id"])[:size])

    def dialog(self, tab=0):
        dialog = BatchTagsDialog(None, self.db, tab, sorted(self.read(tab), key=lambda r: r["id"])[:2])
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        return dialog

    def test_add_and_remove_only_the_chosen_links_across_all_categories(self):
        for tab, kind in enumerate(KINDS):
            with self.subTest(kind=kind):
                before = self.read(tab)
                selection = self.selection(tab)
                names = ["现有", "新增", "新增"]
                self.assertEqual(selection.affected(names, remove=False), {1, 2})
                changed, backup = apply_tags(self.db, selection, names)
                self.assertEqual(changed, {1, 2})
                self.assertTrue(backup.exists())
                self.assertEqual(Database(str(backup)).tag_members(kind), {"保留": {1, 2, 3}, "现有": {1, 3}})
                self.assertEqual(self.db.tag_members(kind), {"保留": {1, 2, 3}, "现有": {1, 2, 3}, "新增": {1, 2}})
                changed, second = apply_tags(self.db, self.selection(tab), ["新增", "现有"], remove=True)
                self.assertNotEqual(second, backup)
                self.assertEqual(changed, {1, 2})
                self.assertEqual(self.db.tag_members(kind), {"保留": {1, 2, 3}, "现有": {3}})
                self.assertEqual(self.read(tab), before)
        self.assertEqual({t["name"] for t in self.db.get_all_tags()}, {"保留", "现有", "新增"})

    def test_single_real_change_and_noop_skip_backup(self):
        with patch("db.batch_tags.safety_backup", side_effect=AssertionError):
            self.assertEqual(apply_tags(self.db, self.selection(), ["现有"]), ({2}, None))
            with patch("db.batch_tags.maintenance_transaction", side_effect=AssertionError):
                self.assertEqual(apply_tags(self.db, self.selection(), ["现有"]), (set(), None))
                self.assertEqual(apply_tags(self.db, self.selection(), ["缺省"], remove=True), (set(), None))

    def test_stale_row_or_tags_or_library_rejected_before_writing(self):
        rows = self.read()
        first = self.selection()
        self.db.update_paper(1, title="其他窗口修改")
        with self.assertRaises(ValueError):
            prepare_tags(self.db, 0, rows)
        with self.assertRaises(ValueError):
            apply_tags(self.db, first, ["新标签"])
        second = self.selection()
        self.db.set_paper_tags(1, ["其他手动标签"])
        with self.assertRaises(ValueError):
            apply_tags(self.db, second, ["新标签"])
        with self.assertRaises(ValueError):
            apply_tags(Database(str(self.root / "other.db")), self.selection(), ["新标签"])
        self.assertFalse(list(self.root.glob("*_before_*.db")))
        self.assertNotIn("新标签", self.db.tag_members("paper"))
        self.assertEqual(self.db.tag_members("paper")["其他手动标签"], {1})

    def test_backup_error_and_mid_write_failure_leave_no_partial_changes(self):
        original = self.db.tag_members("paper")
        selection = self.selection()
        with patch("db.batch_tags.safety_backup", side_effect=OSError("无法备份")), self.assertRaises(OSError):
            apply_tags(self.db, selection, ["新标签"])
        original_connection = self.db.get_connection

        def fail_during_write():
            conn = original_connection()
            conn.execute("""CREATE TEMP TRIGGER reject_second BEFORE INSERT ON main.paper_tags
                            WHEN NEW.paper_id=2 BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
            return conn

        with patch.object(self.db, "get_connection", fail_during_write), self.assertRaises(sqlite3.IntegrityError):
            apply_tags(self.db, selection, ["新标签"])
        self.assertEqual(self.db.tag_members("paper"), original)
        self.assertNotIn("新标签", {tag["name"] for tag in self.db.get_all_tags()})

    def test_bad_selection_and_invalid_tag_rejected(self):
        for rows in ([], [self.read()[0]] * 2):
            with self.assertRaises(ValueError):
                prepare_tags(self.db, 0, rows)
        for name in ("", " ", "a;b", "a\0b"):
            with self.assertRaises(ValueError):
                apply_tags(self.db, self.selection(), [name])

    def test_dialog_preview_adds_new_and_existing_tags_and_accepts_once(self):
        dialog = self.dialog(1)
        self.assertFalse(dialog.save.isEnabled())
        dialog.tags.findItems("现有", Qt.MatchStartsWith)[0].setCheckState(Qt.Checked)
        self.assertIn("patent 2", dialog.preview.toPlainText())
        self.assertNotIn("patent 1", dialog.preview.toPlainText())
        dialog.new_tags.setText("新建； 现有; 新建 ")
        self.assertIn("patent 1", dialog.preview.toPlainText())
        self.assertNotIn("patent 3", dialog.preview.toPlainText())
        self.assertIn("备份", dialog.status.text())
        dialog.save.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.changed_ids, {1, 2})
        self.assertTrue(dialog.backup.exists())
        self.assertEqual(self.db.tag_members("patent")["新建"], {1, 2})

    def test_switching_mode_does_not_carry_additions_into_removal(self):
        dialog = self.dialog(2)
        dialog.new_tags.setText("新增")
        dialog.tags.item(0).setCheckState(Qt.Checked)
        dialog.remove.click()
        self.assertFalse(dialog.save.isEnabled())
        dialog.tags.findItems("现有", Qt.MatchStartsWith)[0].setCheckState(Qt.Checked)
        dialog.save.click()
        self.assertEqual(dialog.changed_ids, {1})
        self.assertEqual(self.db.tag_members("software"), {"保留": {1, 2, 3}, "现有": {3}})
        self.assertNotIn("新增", self.db.tag_members("software"))

    def test_enter_from_new_tag_field_saves_instead_of_cancelling(self):
        dialog = self.dialog()
        dialog.show()
        self.app.processEvents()
        dialog.new_tags.setText("待归档")
        QTest.keyClick(dialog.new_tags, Qt.Key_Return)
        self.assertEqual(dialog.changed_ids, {1, 2})
        self.assertEqual(self.db.tag_members("paper")["待归档"], {1, 2})

    def test_save_failure_keeps_dialog_and_cancel_never_writes(self):
        dialog = self.dialog()
        dialog.new_tags.setText("新增")
        with patch("db.batch_tags.safety_backup", side_effect=OSError("无法备份")):
            dialog.save.click()
        self.assertIn("无法备份", dialog.status.text())
        self.assertFalse(dialog.changed_ids)
        dialog.reject()
        self.assertNotIn("新增", self.db.tag_members("paper"))
